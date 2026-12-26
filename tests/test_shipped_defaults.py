"""What Workbench ships decides nothing for the person who runs it: the example config and the code's defaults accept
no EULA, trust no project, hold no key and run no schedule. Each machine's own config turns those on."""

import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

from wb_core import settings  # noqa: E402

EXAMPLE = harness.REPO / "config.example"


def read(name: str) -> dict:
    return tomllib.loads((EXAMPLE / name).read_text(encoding="utf-8"))


class ShippedDefaults(unittest.TestCase):
    def test_the_example_accepts_no_eula_and_trusts_no_project(self):
        lab = read("workbench.toml")["lab"]
        self.assertIs(lab["eula"], False)
        self.assertEqual(lab["trusted"], [])

    def test_the_code_defaults_to_the_same(self):
        self.assertIs(settings.LAB["eula"]["default"], False)
        self.assertEqual(settings.LAB["trusted"]["default"], [])

    def test_the_example_names_no_share_key_and_runs_no_schedule(self):
        self.assertEqual({"share_key_id", "share_secret"} & set(read("secrets.toml")), set())
        self.assertEqual({"key_id_secret", "secret"} & set(read("modules/share.toml")), set())
        for name, schedule in read("schedules.toml").items():
            self.assertIs(schedule.get("enabled"), False, name)

    def test_no_mirror_is_listed(self):
        self.assertEqual(settings.WORKSPACE["mirrors"]["default"], [])  # wb mirror carries nothing anywhere
        self.assertNotIn("mirrors", read("workbench.toml").get("workspace") or {})  # the example only comments it

    def test_no_mirror_follows_landings(self):
        self.assertEqual(settings.WORKSPACE["mirror"]["default"], {})  # no landing pushes to any mirror
        self.assertIs(settings.WORKSPACE["mirror"]["entries"]["fields"]["follow"]["default"], False)
        self.assertIs(settings.WORKSPACE["mirror"]["entries"]["fields"]["history"]["default"], True)
        self.assertEqual(settings.WORKSPACE["mirror"]["entries"]["fields"]["url"]["default"], "")
        self.assertNotIn("mirror", read("workbench.toml").get("workspace") or {})  # the example only comments it

    def test_no_secret_value_is_tracked(self):
        for name, secret in read("secrets.toml").items():
            self.assertEqual(set(secret), {"host"}, name)  # a path on the machine, never a value


if __name__ == "__main__":
    unittest.main()
