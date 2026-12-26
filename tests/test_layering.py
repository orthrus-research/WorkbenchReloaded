"""Layering: the Python client (wb, wb.client, wb.types, wb.config and wb.deployment, which config reads) uses the
standard library only and imports nothing of the daemon, the host runner, the modules or the tools engine, so a
program can talk to Workbench with the sdk/python folder alone. The CLI's host verbs use the tree; the client never
does. Every SDK but Python's is a client and nothing else."""

import ast
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

REPO = harness.REPO
PACKAGE = REPO / "sdk" / "python" / "wb"
CLIENT = ["__init__", "client", "types", "config", "deployment"]


def imports(path: Path) -> set[str]:
    """Every module ``path`` imports, at the top or inside a function: absolute names, and ``.x`` for relative ones."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                found |= {"." + (node.module or alias.name) for alias in node.names} if not node.module \
                    else {"." + node.module}
            else:
                found.add(node.module)
    return found


class Client(unittest.TestCase):
    def test_the_client_imports_the_standard_library_and_itself_only(self):
        for name in CLIENT:
            for module in imports(PACKAGE / f"{name}.py"):
                if module.startswith("."):
                    self.assertIn(module[1:].split(".")[0], CLIENT, f"wb.{name} imports wb{module}")
                else:
                    top = module.split(".")[0]
                    self.assertIn(top, sys.stdlib_module_names, f"wb.{name} imports {module}")

    def test_the_client_works_with_the_sdk_folder_alone(self):
        script = textwrap.dedent("""
            import importlib.abc, sys
            class Refuse(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name.split(".")[0] in ("wb_core", "wb_host", "orthrus_tools") or name.startswith("wb_"):
                        raise ImportError(f"the client imported {name}")
            sys.meta_path.insert(0, Refuse())
            import wb, wb.types
            from wb.client import Client, WbError, _cli_commit
            client = Client("http://127.0.0.1:9", "token")
            try:
                client.health()
            except WbError:
                pass
            assert _cli_commit() is None, "a program names no commit"
            print("ok")
        """)
        done = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path[:0] = [{str(REPO / 'sdk' / 'python')!r}]"
                               + "\n" + script], capture_output=True, text=True, timeout=60, cwd=str(REPO / "sdk"))
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "ok"), done.stderr)

    def test_the_cli_names_its_checkouts_commit(self):
        from wb import cli, client
        from wb_core.identity import source_commit
        saved = list(client._COMMIT_SOURCE)
        try:
            client.identify_as(cli._checkout_commit)
            self.assertEqual(client._cli_commit(), source_commit(REPO))
        finally:
            client._COMMIT_SOURCE[:] = saved
            client._COMMIT.clear()


class OtherSdks(unittest.TestCase):
    def test_the_other_sdks_say_they_are_clients(self):
        text = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())
        self.assertTrue("Java and PowerShell SDKs are clients only" in text, "the README names the client-only SDKs")


if __name__ == "__main__":
    unittest.main()
