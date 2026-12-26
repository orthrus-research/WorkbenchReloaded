"""config.example is what a machine's config is copied from, so every key it documents, set or commented out, must
pass the checks the daemon and the client make of a config folder. A key documented there that no schema declares
would stop the daemon (and every client verb that reads the config) with "unknown key"."""

import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

from wb import config as wbconfig  # noqa: E402
from wb_core import daemon  # noqa: E402
from wb_core.settings import SettingsError, resolve  # noqa: E402

EXAMPLE = harness.REPO / "config.example"
# A commented-out key (`# name = value`) or table header (`# [name]`), as the example documents them. Prose comments
# never start with a bare name and an equals sign, nor with a bracketed name alone on its line.
COMMENTED = re.compile(r"^#\s*((?:[A-Za-z_][A-Za-z0-9_-]*\s*=.*)|(?:\[[A-Za-z0-9_.-]+\]\s*(?:#.*)?))$")


def uncomment(text: str) -> str:
    """The file with every documented key and table in it set: each commented-out one uncommented."""
    out = []
    for line in text.splitlines():
        match = COMMENTED.match(line)
        out.append(match.group(1) if match else line)
    return "\n".join(out) + "\n"


class ConfigExample(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="wb-example-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        (self.folder / "team-config").mkdir()  # the shared layer the example's commented [core.config] names

    def copy(self, every_key: bool) -> Path:
        target = self.folder / ("every" if every_key else "as-shipped")
        shutil.copytree(EXAMPLE, target)
        if every_key:
            for path in target.rglob("*.toml"):
                path.write_text(uncomment(path.read_text(encoding="utf-8")), encoding="utf-8")
        return target

    def check(self, folder: Path) -> None:
        resolve(wbconfig.load(folder, required=True))  # as the client's verbs read it: core tables, no modules
        daemon.load(str(folder))                        # as the daemon reads it: every module's schema too

    def test_the_example_as_shipped_is_accepted(self):
        self.check(self.copy(every_key=False))

    def test_every_documented_key_is_declared(self):
        folder = self.copy(every_key=True)
        try:
            self.check(folder)
        except (SettingsError, wbconfig.ConfigError) as error:
            self.fail(f"config.example documents a key no schema declares: {error}")

    def test_the_uncommenting_reaches_the_documented_keys(self):
        # The test above is only as good as what it uncomments: the keys this fix declared must be among them.
        values = wbconfig.load(self.copy(every_key=True), required=True).values
        self.assertEqual(values["mcp"]["session_env"], "SOME_CLIENT_SESSION")
        self.assertEqual(values["workspace"]["external"], ["~/workspaces"])
        self.assertEqual(values["workspace"]["mirror"], {"github": {"follow": False, "history": True, "url": ""}})  # the defaults
        ci = values["modules"]["ci"]
        self.assertEqual(set(ci) & {"landers", "lander_command", "landing_user", "landing_token_file"},
                         {"landers", "lander_command", "landing_user", "landing_token_file"})

    def test_an_undeclared_key_is_still_refused(self):
        folder = self.copy(every_key=False)
        with (folder / "modules" / "ci.toml").open("a", encoding="utf-8") as file:
            file.write("\nnot_a_key = 1\n")
        with self.assertRaises(SettingsError) as raised:
            daemon.load(str(folder))
        self.assertIn("modules.ci.not_a_key", str(raised.exception))
        (folder / "workbench.toml").write_text("[not_a_table]\nx = 1\n", encoding="utf-8")
        with self.assertRaises(SettingsError):
            resolve(wbconfig.load(folder, required=True))


if __name__ == "__main__":
    unittest.main()
