"""The command tables in README.md and docs/commands.md match the module manifests, and the start skill's list of the
verbs the MCP cli tool runs matches wb.mcp.CLI_VERBS: a hand edit inside a generated section, or a command added to a
manifest without regenerating, fails."""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import command_tables  # noqa: E402


class CommandTables(unittest.TestCase):
    def copy(self) -> Path:
        root = Path(tempfile.mkdtemp(prefix="wb-tables-"))
        self.addCleanup(shutil.rmtree, root, True)
        for file in command_tables.SECTIONS:
            (root / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / file, root / file)
        for manifest in REPO.glob("modules/*/wb_*/module.toml"):
            target = root / manifest.relative_to(REPO)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(manifest, target)
        return root

    def test_the_tables_match_the_manifests(self):
        self.assertEqual(command_tables.stale(), [], "run python tools/command_tables.py")

    def test_a_hand_edit_in_a_table_fails(self):
        root = self.copy()
        readme = root / "README.md"
        text = readme.read_text(encoding="utf-8")
        readme.write_text(text.replace("`receipt`, `archive`", "`receipt`, `archive`, `stage`", 1), encoding="utf-8")
        self.assertEqual(command_tables.stale(root), ["README.md"])

    def test_the_start_skill_names_the_verbs_cli_runs_from_the_one_list(self):
        sys.path.insert(0, str(REPO / "sdk" / "python"))
        from wb import mcp
        skill = "sdk/python/wb/skills/start/SKILL.md"
        self.assertIn(", ".join(f"`{verb}`" for verb in mcp.CLI_VERBS), command_tables.expected()[skill])
        root = self.copy()
        text = (root / skill).read_text(encoding="utf-8")
        (root / skill).write_text(text.replace("`check`, `work`", "`check`, `work`, `deploy`", 1), encoding="utf-8")
        self.assertEqual(command_tables.stale(root), [skill])

    def test_a_new_command_without_regenerating_fails(self):
        root = self.copy()
        manifest = root / "modules" / "build" / "wb_build" / "module.toml"
        manifest.write_text(manifest.read_text(encoding="utf-8") + '\n[[command]]\nname = "stage"\nsummary = "x"\n'
                            'handler = "wb_build.files:stage"\n', encoding="utf-8")
        self.assertEqual(command_tables.stale(root), ["README.md", "docs/commands.md"])
        self.assertIn("`build.stage`", command_tables.expected(root)["docs/commands.md"])

    def test_an_unlisted_command_is_only_in_the_plumbing_table(self):
        expected = command_tables.expected()
        readme, commands = expected["README.md"], expected["docs/commands.md"]
        listed, plumbing = commands.split("<!-- begin generated plumbing", 1)
        self.assertIn("| `ci.gate` |", plumbing)
        self.assertIn("| `selftest.echo` |", plumbing)
        self.assertNotIn("| `ci.gate` |", listed)
        self.assertNotIn("| `selftest.echo` |", listed)
        self.assertNotIn("`gate`", readme)
        self.assertIn("| `selftest` |", readme)  # the module stays, its commands named as plumbing
        root = self.copy()
        manifest = root / "modules" / "build" / "wb_build" / "module.toml"
        text = manifest.read_text(encoding="utf-8").replace('name = "archive"\n', 'name = "archive"\nlisted = false\n', 1)
        manifest.write_text(text, encoding="utf-8")
        self.assertEqual(command_tables.stale(root), ["README.md", "docs/commands.md"])
        moved = command_tables.expected(root)["docs/commands.md"].split("<!-- begin generated plumbing", 1)[1]
        self.assertIn("| `build.archive` |", moved)

    def test_primary_names_are_listed_under_their_prefix_naming_the_owning_module(self):
        expected = command_tables.expected()
        readme, commands = expected["README.md"], expected["docs/commands.md"]
        listed, plumbing = commands.split("<!-- begin generated plumbing", 1)
        store = listed.split("### `store`", 1)[1].split("### ", 1)[0]
        self.assertIn("Each is a command of `ci`, filed under `store.`.", store)
        self.assertIn("| `store.verify` | container |", store)
        self.assertIn("a finding. A command of `ci`. |", store)
        self.assertNotIn("ci.store-verify", commands)  # the old name was cut after 0.1.0: neither a row nor an alias
        self.assertIn("### `set`", listed)
        self.assertIn("| `set.land` |", plumbing)
        self.assertIn("A command of `ci`. Plumbing of `wb land`", plumbing)
        self.assertNotIn("ci.land", commands)
        self.assertIn("| `store` | The Store's commands", readme)
        self.assertNotIn("`store-verify`", readme)
        self.assertNotIn("### `tools`", commands)  # a module with no commands of its own has no section
        self.assertNotIn("No commands of its own", commands)
        self.assertNotIn("| `tools` |", readme)
        self.assertNotIn("tools.jar-audit", listed)

    def test_a_former_name_a_manifest_keeps_is_shown_beside_the_command(self):
        root = self.copy()
        manifest = root / "modules" / "jar" / "wb_jar" / "module.toml"
        text = manifest.read_text(encoding="utf-8").replace('name = "audit"\n',
                                                            'name = "audit"\naliases = ["jar.check"]\n', 1)
        manifest.write_text(text, encoding="utf-8")
        self.assertIn("Also as `jar.check`, a former name. |", command_tables.expected(root)["docs/commands.md"])

    def test_text_outside_the_sections_is_kept(self):
        root = self.copy()
        before = (root / "README.md").read_text(encoding="utf-8")
        after = command_tables.expected(root)["README.md"]
        self.assertEqual(before, after)
        self.assertIn("## CI", after)


if __name__ == "__main__":
    unittest.main()
