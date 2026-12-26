"""The forge side of a landing, with every Forgejo call mocked: a pull request whose head was rebased before it landed
is marked merged as the landed commit; one whose head the branch now holds is left to autodetect; a branch with no
open pull request, or with several, is warned about and nothing is marked; a refused or failing call is a warning
that names the pull request and never raises; and a remote that is not over http(s) is never asked."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401

from wb import forge  # noqa: E402

API = "http://forge.invalid:3000/api/v1"
PULLS = f"{API}/repos/org/proj/pulls"


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str) -> str:
    (repo / f"{name}.txt").write_text(name, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


class Forge:
    """A mocked Forgejo: answers each call from ``routes`` (method, url without query) and records it."""

    def __init__(self, open_pulls=(), closed_pulls=(), merge=None, pull=None):
        self.calls, self.open, self.closed, self.merge, self.pull = [], list(open_pulls), list(closed_pulls), merge, pull

    def __call__(self, method, url, auth, body=None):
        self.calls.append((method, url.split("?")[0], body))
        if url == f"{API}/version":
            return {"version": "17.0.2+gitea-1.22.0"}
        if method == "GET" and url.startswith(PULLS + "?"):
            return self.closed if "state=closed" in url else self.open
        if method == "POST" and url.endswith("/merge"):
            if isinstance(self.merge, Exception):
                raise self.merge
            return self.merge
        if method == "GET" and url.startswith(PULLS + "/"):
            if isinstance(self.pull, Exception):
                raise self.pull
            return self.pull
        raise AssertionError(f"unexpected call {method} {url}")

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


def pull(number, ref, sha, base="main"):
    return {"number": number, "head": {"ref": ref, "sha": sha}, "base": {"ref": base}, "merged": False}


class MarkLanded(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.repo = Path(self.folder.name) / "proj"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "remote", "add", "forgejo", "http://forge.invalid:3000/org/proj.git")
        self.base = commit(self.repo, "base")
        git(self.repo, "checkout", "-q", "-b", "fix/thing")
        self.head = commit(self.repo, "thing")  # the pull request's head, as the forge holds it
        git(self.repo, "checkout", "-q", "main")
        self.moved = commit(self.repo, "other")  # main moved on, so the branch is rebased before it lands
        git(self.repo, "checkout", "-q", "fix/thing")
        git(self.repo, "rebase", "-q", "main")
        self.landed = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--ff-only", "fix/thing")
        self.said = []
        patcher = mock.patch.object(forge, "credential", return_value="Basic secret")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.folder.cleanup)

    def mark(self, fake, commit=None):
        with mock.patch.object(forge, "request", fake):
            return forge.mark_landed(self.repo, "forgejo", "main", commit or self.landed, self.said.append)

    def test_a_rebased_head_is_marked_merged_as_the_landed_commit(self):
        fake = Forge([pull(1, "fix/thing", self.head), pull(2, "feat/else", "0" * 40)])
        self.assertEqual(self.mark(fake), {"state": "marked", "pull": 1})
        self.assertEqual(fake.posts(), [("POST", f"{PULLS}/1/merge",
                                         {"Do": "manually-merged", "MergeCommitID": self.landed})])
        self.assertIn("org/proj#1 marked merged", self.said[-1])
        self.assertNotIn("secret", " ".join(self.said))

    def test_an_unchanged_head_is_left_to_autodetect(self):
        fake = Forge([pull(1, "fix/thing", self.landed)])
        self.assertEqual(self.mark(fake), {"state": "autodetect", "pull": 1})
        self.assertEqual(fake.posts(), [])
        self.assertIn("Autodetect manual merge", self.said[-1])

    def test_a_pull_request_autodetect_marked_first_is_said_merged(self):
        merged = {**pull(1, "fix/thing", self.landed), "merged": True}
        fake = Forge([], closed_pulls=[merged])
        self.assertEqual(self.mark(fake), {"state": "autodetect", "pull": 1})
        self.assertEqual(fake.posts(), [])

    def test_no_pull_request_is_a_warning_and_nothing_is_marked(self):
        fake = Forge([pull(2, "feat/else", "0" * 40)])
        self.assertEqual(self.mark(fake), {"state": "none", "pull": None})
        self.assertEqual(fake.posts(), [])
        self.assertTrue(self.said[-1].startswith("warning: no open pull request into main on org/proj from fix/thing"),
                        self.said)

    def test_several_pull_requests_are_a_warning_and_nothing_is_marked(self):
        git(self.repo, "branch", "fix/thing-too", self.landed)
        fake = Forge([pull(1, "fix/thing", self.head), pull(3, "fix/thing-too", self.head)])
        self.assertEqual(self.mark(fake), {"state": "several", "pull": None})
        self.assertEqual(fake.posts(), [])
        self.assertIn("#1, #3", self.said[-1])

    def test_a_refused_merge_call_is_a_warning_naming_the_pull_request(self):
        fake = Forge([pull(1, "fix/thing", self.head)], merge=forge.ForgeError("HTTP 405: not allowed"),
                     pull=pull(1, "fix/thing", self.head))
        self.assertEqual(self.mark(fake), {"state": "failed", "pull": 1})
        self.assertTrue(self.said[-1].startswith("warning: pull request org/proj#1 could not be marked merged"),
                        self.said)
        self.assertIn("Allow manual merge", self.said[-1])

    def test_a_merge_call_that_lost_a_race_to_autodetect_is_merged(self):
        fake = Forge([pull(1, "fix/thing", self.head)], merge=forge.ForgeError("HTTP 405: already merged"),
                     pull={**pull(1, "fix/thing", self.head), "merged": True})
        self.assertEqual(self.mark(fake), {"state": "marked", "pull": 1})
        self.assertNotIn("warning", self.said[-1])

    def test_an_unreachable_forge_is_a_warning_and_never_raises(self):
        def down(method, url, auth, body=None):
            if url.endswith("/version"):
                return {"version": "17"}
            raise RuntimeError("connection reset")
        with mock.patch.object(forge, "request", down):
            result = forge.mark_landed(self.repo, "forgejo", "main", self.landed, self.said.append)
        self.assertEqual(result["state"], "failed")
        self.assertTrue(self.said[-1].startswith("warning:"), self.said)

    def test_a_forge_that_is_not_forgejo_is_left_alone(self):
        def github(method, url, auth, body=None):
            raise forge.ForgeError("HTTP 404")
        with mock.patch.object(forge, "request", github):
            self.assertEqual(forge.mark_landed(self.repo, "forgejo", "main", self.landed, self.said.append),
                             {"state": "skipped", "pull": None})
        self.assertEqual(self.said, [])

    def test_a_remote_not_over_http_is_never_asked(self):
        git(self.repo, "remote", "set-url", "forgejo", str(Path(self.folder.name) / "bare.git"))
        fake = Forge()
        self.assertEqual(self.mark(fake), {"state": "skipped", "pull": None})
        self.assertEqual((fake.calls, self.said), ([], []))

    def test_a_landing_from_the_set_named_branch_itself_asks_nothing(self):
        git(self.repo, "branch", "-D", "fix/thing")
        fake = Forge()
        self.assertEqual(self.mark(fake), {"state": "skipped", "pull": None})
        self.assertEqual(fake.calls, [])


    def test_a_landing_credential_is_used_in_place_of_the_one_git_pushes_with(self):
        seen = []
        fake = Forge([pull(1, "fix/thing", self.head)], merge=None)
        def recording(method, url, auth, body=None):
            seen.append(auth)
            return fake(method, url, auth, body)
        with mock.patch.object(forge, "request", recording):
            forge.mark_landed(self.repo, "forgejo", "main", self.landed, self.said.append, auth="Basic landing")
        self.assertEqual(set(seen), {"Basic landing"})


class CanPush(unittest.TestCase):
    """Whether the forge's branch protection lets a credential push a branch: Forgejo's user_can_push."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.repo = Path(self.folder.name)
        git(self.repo, "init", "-q")
        git(self.repo, "remote", "add", "forgejo", "http://forge.invalid:3000/org/proj.git")
        patcher = mock.patch.object(forge, "credential", return_value="Basic mine")
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, answer, branch="feat/a b", auth=None):
        calls = []
        def fake(method, url, used, body=None):
            calls.append((url, used))
            if url == f"{API}/version":
                return {"version": "17.0.2+gitea-1.22.0"}
            if isinstance(answer, Exception):
                raise answer
            return answer
        with mock.patch.object(forge, "request", fake):
            return forge.can_push(self.repo, "forgejo", branch, auth), calls

    def test_the_forge_answers_for_the_branch(self):
        allowed, calls = self.ask({"name": "feat/a b", "protected": True, "user_can_push": False})
        self.assertIs(allowed, False)
        self.assertEqual(calls[-1], (f"{API}/repos/org/proj/branches/feat%2Fa%20b", "Basic mine"))
        self.assertIs(self.ask({"user_can_push": True})[0], True)

    def test_the_landing_credential_is_the_one_asked_about(self):
        _, calls = self.ask({"user_can_push": True}, auth="Basic landing")
        self.assertEqual({used for _, used in calls}, {"Basic landing"})

    def test_a_branch_the_forge_lacks_or_a_forge_that_fails_cannot_say(self):
        self.assertIsNone(self.ask(forge.ForgeError("404 not found"))[0])
        self.assertIsNone(self.ask(OSError("down"))[0])
        self.assertIsNone(self.ask({"name": "main"})[0])

    def test_a_remote_not_over_http_is_never_asked(self):
        git(self.repo, "remote", "set-url", "forgejo", "/srv/git/proj.git")
        allowed, calls = self.ask({"user_can_push": False})
        self.assertEqual((allowed, calls), (None, []))


class Locate(unittest.TestCase):
    def test_the_api_root_and_repository_come_from_the_remote_url(self):
        with tempfile.TemporaryDirectory() as folder:
            git(folder, "init", "-q")
            git(folder, "remote", "add", "f", "https://user:pw@git.example.invalid/sub/org/Repo.git")
            found = forge.locate(Path(folder), "f")
        self.assertEqual((found["api"], found["owner"], found["repo"], found["host"], found["path"]),
                         ("https://git.example.invalid/sub/api/v1", "org", "Repo", "git.example.invalid",
                          "sub/org/Repo.git"))

    def test_the_credential_is_the_one_git_pushes_with(self):
        with tempfile.TemporaryDirectory() as folder:
            git(folder, "init", "-q")
            git(folder, "remote", "add", "f", "http://git.example.invalid/org/Repo.git")
            git(folder, "config", "credential.helper", "!f() { echo username=u; echo password=p; }; f")
            found = forge.credential(Path(folder), forge.locate(Path(folder), "f"))
            git(folder, "config", "credential.helper", "!f() { :; }; f")
            none = forge.credential(Path(folder), forge.locate(Path(folder), "f"))
        self.assertEqual((found, none), ("Basic dTpw", None))  # base64 of u:p


if __name__ == "__main__":
    unittest.main()
