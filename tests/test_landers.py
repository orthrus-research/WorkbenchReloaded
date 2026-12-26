"""Who may land, and the credential a landing pushes with: with [modules.ci] landers empty anyone lands; with it set,
only a caller lander_command names as one of them, and a command that is missing, fails, prints nothing or hangs
refuses (it fails closed). A landing token file puts an Authorization header and no credential helper into git's
environment, so a refused token never falls back to the caller's own credential, and a named file that is missing
or empty refuses the landing."""

import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401

from wb import landers  # noqa: E402
from wb.workspace import WorkspaceError  # noqa: E402


def printing(text: str, code: int = 0) -> list[str]:
    return [sys.executable, "-c", f"import sys; print({text!r}); sys.exit({code})"]


class Who(unittest.TestCase):
    def test_no_landers_means_anyone_lands_and_nothing_is_asked(self):
        asked = []
        gate = landers.Gate({}, run=lambda *a, **k: asked.append(a))
        self.assertIsNone(gate.check())
        self.assertTrue(gate.allows())
        self.assertEqual(asked, [])

    def test_a_named_lander_lands(self):
        gate = landers.Gate({"landers": ["kim", "lee"], "lander_command": printing("lee\nignored")})
        self.assertEqual(gate.check(), "lee")

    def test_anyone_else_is_refused_with_what_to_do(self):
        gate = landers.Gate({"landers": ["kim"], "lander_command": printing("lee")})
        with self.assertRaises(WorkspaceError) as caught:
            gate.check()
        said = str(caught.exception)
        self.assertIn("only kim may land", said)
        self.assertIn("this caller is lee", said)
        self.assertIn("hand the landing to kim", said)
        self.assertIn("wb land --dry, which anyone may run", said)
        self.assertFalse(gate.allows())

    def test_an_unknown_caller_is_refused(self):
        cases = {"no command": {},
                 "a failing command": {"lander_command": printing("kim", 1)},
                 "an empty answer": {"lander_command": printing("")},
                 "a missing program": {"lander_command": ["/nonexistent/who-am-i"]}}
        for case, extra in cases.items():
            with self.subTest(case):
                with self.assertRaises(WorkspaceError) as caught:
                    landers.Gate({"landers": ["kim"], **extra}).check()
                self.assertIn("the caller is not known", str(caught.exception))

    def test_a_command_that_hangs_is_refused(self):
        def hangs(*args, **kwargs):
            raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 0))
        with self.assertRaises(WorkspaceError):
            landers.Gate({"landers": ["kim"], "lander_command": ["x"]}, run=hangs).check()

    def test_the_command_is_a_list_with_its_program_expanded(self):
        seen = []
        def run(command, **kwargs):
            seen.append(command)
            return subprocess.CompletedProcess(command, 0, "kim\n", "")
        landers.Gate({"landers": ["kim"], "lander_command": ["~/who", "--plain"]}, run=run).check()
        self.assertEqual(seen, [[os.path.expanduser("~/who"), "--plain"]])
        self.assertEqual(landers.Gate({"lander_command": "~/who"}).command, [os.path.expanduser("~/who")])

    def test_landers_must_be_a_list_of_names(self):
        for value in ("kim", ["kim", ""], [3]):
            with self.subTest(value=value), self.assertRaises(WorkspaceError):
                landers.Gate({"landers": value})


class Credential(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.token = self.folder / "landing"
        self.token.write_text("s3cret\n", encoding="utf-8")

    def test_none_configured_adds_nothing(self):
        gate = landers.Gate({})
        self.assertEqual((gate.token(), gate.auth(), gate.git_env()), (None, None, {}))

    def test_the_header_carries_the_landing_account_and_its_token(self):
        gate = landers.Gate({"landing_user": "landing-account", "landing_token_file": str(self.token)})
        self.assertEqual(gate.auth(), "Basic " + base64.b64encode(b"landing-account:s3cret").decode())

    def test_git_takes_the_header_and_no_credential_helper(self):
        gate = landers.Gate({"landing_token_file": str(self.token)})
        env = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.abbrev",
               "GIT_CONFIG_VALUE_0": "9"}
        env.update(gate.git_env(env))
        subprocess.run(["git", "init", "-q", str(self.folder / "r")], check=True)
        repo = self.folder / "r"
        subprocess.run(["git", "config", "credential.helper", "store"], cwd=repo, check=True)
        def read(*key):
            return subprocess.run(["git", "config", "--get-all", *key], cwd=repo, env=env, capture_output=True,
                                  text=True).stdout.splitlines()
        self.assertEqual(read("http.extraHeader"), [f"Authorization: {gate.auth()}"])
        self.assertEqual(read("credential.helper")[-1], "")  # the last word clears every helper before it
        self.assertEqual(read("core.abbrev"), ["9"])  # an entry already in the environment is kept
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("s3cret", " ".join(env.get(f"GIT_CONFIG_KEY_{i}", "") for i in range(3)))

    def test_a_named_file_that_is_missing_or_empty_refuses(self):
        empty = self.folder / "empty"
        empty.write_text("\n", encoding="utf-8")
        for path in (self.folder / "missing", empty):
            with self.subTest(path=path.name), self.assertRaises(WorkspaceError) as caught:
                landers.Gate({"landing_token_file": str(path)}).git_env()
            self.assertNotIn("s3cret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
