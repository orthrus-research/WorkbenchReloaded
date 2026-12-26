"""Module dependencies: every import of another module's package (wb_<module>) in a module's code is declared in its
manifest, as requires.module (the other module must be active: on the module or on a command) or as [module] uses
(its code is imported as a library and decides no activation); every declared one is used; and each names a module
that exists. Tests are not module code and may import any module."""

import ast
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

from wb_core.manifest import ManifestError, discover, parse  # noqa: E402

REPO = harness.REPO


def imported_packages(folder: Path) -> dict[str, set[str]]:
    """Every wb_* package the module code under ``folder`` imports (top level or inside a function), with the files."""
    found: dict[str, set[str]] = {}
    for path in folder.rglob("*.py"):
        if "tests" in path.relative_to(folder).parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and not node.level and node.module else []
            for name in names:
                top = name.split(".")[0]
                if top.startswith("wb_"):
                    found.setdefault(top, set()).add(path.relative_to(REPO).as_posix())
    return found


class Dependencies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.modules = {m.name: m for m in discover([REPO / "modules"])}
        cls.by_package = {m.package: m.name for m in cls.modules.values()}

    def declared(self, module) -> tuple[set[str], set[str]]:
        required = set(module.requires.get("module") or [])
        for command in module.commands:
            required |= set(command.requires.get("module") or [])
        return required, set(module.uses)

    def test_every_cross_module_import_is_declared(self):
        missing = []
        for name, module in sorted(self.modules.items()):
            required, uses = self.declared(module)
            for package, files in sorted(imported_packages(module.directory).items()):
                other = self.by_package.get(package)
                if other is None or other == name:
                    continue  # the core, the host runner or itself
                if other not in required | uses:
                    missing.append(f"{name} imports {package} ({', '.join(sorted(files))}) but declares neither "
                                   f"requires.module nor [module] uses = [\"{other}\"]")
        self.assertEqual(missing, [])

    def test_every_declared_use_is_an_import_and_every_name_a_module(self):
        for name, module in sorted(self.modules.items()):
            required, uses = self.declared(module)
            self.assertLessEqual(required | uses, set(self.modules), name)
            imported = {self.by_package.get(p) for p in imported_packages(module.directory)}
            self.assertLessEqual(uses, imported, f"{name} declares uses it does not import")

    def test_uses_is_a_list_of_other_modules(self):
        folder = Path(harness.tempfile.mkdtemp()) / "wb_x"
        folder.mkdir()
        manifest = folder / "module.toml"
        for bad in ('"build"', '["x"]', "[1]"):
            manifest.write_text(f'[module]\nname = "x"\nversion = "1"\nuses = {bad}\n', encoding="utf-8")
            with self.assertRaises(ManifestError):
                parse(manifest, "wb_x")
        manifest.write_text('[module]\nname = "x"\nversion = "1"\nuses = ["build"]\n', encoding="utf-8")
        self.assertEqual(parse(manifest, "wb_x").uses, ["build"])

    def test_uses_decides_no_activation(self):
        # render uses the lab's code; with the lab parked no render command is held back for the lab.
        d = harness.Daemon('[core.modules]\npark = ["lab"]\n')
        try:
            for name, entry in d.workbench.registry.items():
                if name.startswith("render."):
                    self.assertFalse([r for r in entry.activation.reasons if r.kind == "module"], name)
        finally:
            d.stop()


if __name__ == "__main__":
    unittest.main()
