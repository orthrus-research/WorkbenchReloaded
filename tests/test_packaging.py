"""Packaging: every Python package of the tree is declared in the root pyproject.toml (the vendored tools engine,
orthrus_tools, among them) and reached through the import roots every launcher shares (wb.platform.CODE_ROOTS, which
bin/wb and image/code.sh repeat in shell); no runtime module puts a folder of the tree on sys.path itself."""

import re
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

from wb.platform import CODE_ROOTS  # noqa: E402

REPO = harness.REPO
# Scripts that start in a process of their own: a worker's or a test's, given its roots by whoever starts it.
# compare_instances reads the old route's own tools folder, which is outside this tree.
LAUNCHERS = {"core/wb_core/worker.py", "core/wb_core/manifest.py", "modules/lab/tools/compare_instances.py"}


class Packaging(unittest.TestCase):
    def setUp(self):
        self.project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
        self.setuptools = self.project["tool"]["setuptools"]

    def test_the_tools_engine_is_a_declared_package(self):
        self.assertEqual(self.setuptools["package-dir"]["orthrus_tools"], "modules/tools/src/orthrus_tools")
        self.assertIn("profiles/*.json", self.setuptools["package-data"]["orthrus_tools"])

    def test_every_package_and_subpackage_is_listed(self):
        listed = set(self.setuptools["packages"])
        for name, folder in self.setuptools["package-dir"].items():
            root = REPO / folder
            self.assertTrue((root / "__init__.py").is_file(), name)
            for init in root.rglob("__init__.py"):
                if "tests" in init.relative_to(root).parts or "__pycache__" in init.parts:
                    continue
                package = ".".join([name, *init.parent.relative_to(root).parts])
                self.assertIn(package, listed)

    def test_the_vendored_pyproject_declares_no_console_scripts(self):
        vendored = tomllib.loads((REPO / "modules" / "tools" / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertNotIn("scripts", vendored.get("project", {}))

    def test_the_shell_launchers_name_the_same_roots(self):
        for script, variable in (("bin/wb", "$WB_REPO"), ("image/code.sh", "$WB_CODE")):
            text = (REPO / script).read_text(encoding="utf-8")
            line = next(l for l in text.splitlines() if "PYTHONPATH=" in l and variable in l)
            roots = re.findall(re.escape(variable) + r"/([\w/]+)", line)
            self.assertEqual(tuple(roots), CODE_ROOTS, script)

    def test_no_runtime_module_edits_sys_path_for_the_tree(self):
        offenders = []
        for top in ("core", "host", "sdk/python", "modules"):
            for path in (REPO / top).rglob("*.py"):
                relative = path.relative_to(REPO).as_posix()
                if "/tests/" in f"/{relative}" or relative in LAUNCHERS:
                    continue
                text = path.read_text(encoding="utf-8")
                for match in re.finditer(r"sys\.path\.(insert|append)\(.*", text):
                    if re.search(r"tools|src|parents\[", match.group(0) + text[match.start() - 300:match.start()]):
                        offenders.append(f"{relative}: {match.group(0)}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
