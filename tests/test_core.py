"""Core tests: config merge, types, paths, and the whole job lifecycle against a live in-process daemon."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Daemon  # noqa: E402

from wb import ApprovalRequired, WbError  # noqa: E402
from wb import config as wbconfig  # noqa: E402
from wb_core import logs, scheduler, service, types  # noqa: E402
from wb_core.db import Database  # noqa: E402
from wb_core.paths import PathError, PathMap  # noqa: E402
from wb_core.settings import Root, SettingsError, resolve  # noqa: E402


class ConfigMerge(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def write(self, name, text):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_deeper_file_wins_and_path_is_namespace(self):
        self.write("workbench.toml", "[modules.vast]\ncap = 90\nmin_cores = 8\n[modules.vast.rent]\ndisk = 32\n")
        self.write("modules/vast.toml", "cap = 60\n")
        self.write("modules/vast/rent.toml", "disk = 48\n")
        config = wbconfig.load(self.folder)
        self.assertEqual(config.get("modules.vast.cap"), 60)
        self.assertEqual(config.get("modules.vast.min_cores"), 8)
        self.assertEqual(config.get("modules.vast.rent.disk"), 48)
        self.assertEqual(config.origin("modules.vast.cap"), "modules/vast.toml:1")
        self.assertEqual(config.origin("modules.vast.min_cores"), "workbench.toml:3")
        self.assertEqual(config.origin("modules.vast.rent.disk"), "modules/vast/rent.toml:1")

    def test_unknown_key_names_file_and_line(self):
        self.write("workbench.toml", "[core.api]\nport = 7377\nprot = 1\n")
        with self.assertRaises(SettingsError) as raised:
            resolve(wbconfig.load(self.folder))
        self.assertIn("workbench.toml:3", str(raised.exception))
        self.assertIn("prot", str(raised.exception))

    def test_root_mount_matches_compose_in_the_container(self):
        import os
        from wb import compose, deployment
        self.write("paths.toml", "[roots.out]\nhost = '%s'\nmode = 'rw'\n" % self.folder.as_posix())
        config = wbconfig.load(self.folder)
        os.environ["WB_IN_CONTAINER"] = "1"
        try:
            root = resolve(config).roots[0]
        finally:
            os.environ.pop("WB_IN_CONTAINER")
        run = self.folder / "run"
        run.mkdir()
        (run / "token").write_text("t", encoding="ascii")
        mounts = compose.generate(config, run, deployment.Deployment(engine=deployment.Engine("docker-desktop")))["services"]["wb"]["volumes"]
        self.assertEqual(root.container, "/mnt/out")
        self.assertIn(f"{self.folder.as_posix()}:/mnt/out:rw", mounts)
        self.assertEqual(resolve(config).roots[0].container, self.folder.as_posix())  # natively: the host path

    def test_a_folder_may_keep_other_tools_files_beside_its_config(self):
        self.write("workbench.toml", "[core.config]\nignore = [\"scrub-rules.toml\", \"tools/*.toml\"]\n")
        self.write("scrub-rules.toml", "attribution-names = ['someone']\n")  # another tool's machine file
        self.write("tools/other.toml", "x = 1\n")
        self.write("modules/selftest.toml", "greeting = 'kept'\n")
        config = wbconfig.load(self.folder)
        self.assertNotIn("scrub-rules", config.values)  # never read as a config table
        self.assertNotIn("tools", config.values)
        self.assertEqual(config.values["modules"]["selftest"]["greeting"], "kept")
        resolve(config)  # and the settings accept the key
        self.write("workbench.toml", "")
        with self.assertRaises(SettingsError):  # without the declaration, an unknown table is refused as before
            resolve(wbconfig.load(self.folder))

    def test_layers_merge_under_the_machine_folder(self):
        import os
        shared = Path(tempfile.mkdtemp(prefix="wb-layer-"))
        (shared / "modules").mkdir()
        (shared / "modules" / "vast.toml").write_text("cap = 30\nmin_cores = 4\n", encoding="utf-8")
        (shared / "workbench.toml").write_text("[core.retention]\ndays = 9\n", encoding="utf-8")
        self.write("workbench.toml", f"[core.config]\nlayers = ['{shared.as_posix()}']\n[modules.vast]\ncap = 60\n")
        config = wbconfig.load(self.folder)
        self.assertEqual(config.layers, [shared.resolve()])
        self.assertEqual(config.get("modules.vast.cap"), 60)        # the machine folder wins
        self.assertEqual(config.get("modules.vast.min_cores"), 4)   # the layer fills what the machine leaves
        self.assertEqual(config.get("core.retention.days"), 9)
        self.assertEqual(config.origin("modules.vast.min_cores"), f"{shared.name}/modules/vast.toml:2")
        resolve(config)                                              # core.config.layers is a known key
        os.environ["WB_CONFIG_LAYERS"] = ""                         # the container names its mounts instead
        try:
            self.assertEqual(wbconfig.load(self.folder).layers, [])
        finally:
            os.environ.pop("WB_CONFIG_LAYERS")
        from wb import compose, deployment
        run = self.folder / "run"
        run.mkdir(exist_ok=True)
        (run / "token").write_text("t", encoding="ascii")
        service = compose.generate(config, run, deployment.Deployment(engine=deployment.Engine("docker-desktop")))["services"]["wb"]
        self.assertIn(f"{shared.resolve()}:/run/wb/layers/0:ro", service["volumes"])
        self.assertEqual(service["environment"]["WB_CONFIG_LAYERS"], "/run/wb/layers/0")
        (shared / "workbench.toml").write_text("[core.config]\nlayers = ['elsewhere']\n", encoding="utf-8")
        with self.assertRaises(wbconfig.ConfigError):
            wbconfig.load(self.folder)

    def test_lab_table_names_its_keys_and_env_values(self):
        self.write("workbench.toml", "[lab]\nhome = 'L'\ntrusted = ['riven']\neula = true\n"
                                     "[lab.env]\nCUBIC_LAB_TURN_LEASE = 'token'\n")
        lab = resolve(wbconfig.load(self.folder)).lab
        self.assertEqual((lab["home"], lab["trusted"], lab["eula"]), ("L", ["riven"], True))
        self.assertEqual(lab["env"], {"CUBIC_LAB_TURN_LEASE": "token"})
        self.write("workbench.toml", "[lab.env]\nX = 'password'\n")
        with self.assertRaises(SettingsError) as raised:
            resolve(wbconfig.load(self.folder))
        self.assertIn("lab.env.X", str(raised.exception))
        self.write("workbench.toml", "")
        self.assertEqual(resolve(wbconfig.load(self.folder)).lab["trusted"], [])

    def test_workspace_root_is_a_typed_key_that_relative_repos_resolve_from(self):
        from wb.workspace import Workspace
        schemas = {"ci": {"projects_root": {"type": "string", "default": ""}}}
        self.write("workbench.toml", "[workspace]\nroot = 'homes'\nwork = 'homes/work'\n")
        config = wbconfig.load(self.folder)
        settings = resolve(config, schemas)
        self.assertEqual(settings.workspace["root"], "homes")
        self.assertEqual(settings.modules["ci"]["projects_root"], "homes")  # the daemon's ci reads it there
        self.assertEqual(Workspace(config).projects_root(), "homes")  # and the host reads the same
        self.write("modules/ci.toml", "projects_root = 'older-homes'\n")
        config = wbconfig.load(self.folder)
        self.assertEqual(resolve(config, schemas).modules["ci"]["projects_root"], "older-homes")  # set explicitly: kept
        self.assertEqual(Workspace(config).projects_root(), "homes")
        self.write("workbench.toml", "[workspace]\n")
        self.assertEqual(Workspace(wbconfig.load(self.folder)).projects_root(), "older-homes")  # the older key alone
        self.write("workbench.toml", "[workspace]\nroot = 3\n")
        with self.assertRaises(SettingsError) as raised:
            resolve(wbconfig.load(self.folder), schemas)
        self.assertIn("workspace.root", str(raised.exception))

    # [paths]: each folder named once, in host form; the container's spelling derived.
    FOLDER_SCHEMAS = {"ci": {key: {"type": "string", "default": ""} for key in ("store", "records", "pin_cache")},
                      "toolchain": {"pin_cache": {"type": "string", "default": ""}},
                      "release": {"store": {"type": "string", "default": ""}}}

    def test_paths_out_names_the_out_root_and_the_folders_in_it_once(self):
        import os
        from unittest import mock
        from wb import compose, deployment
        from wb.workspace import Workspace
        out, projects = Path(tempfile.mkdtemp(prefix="wb-out-")), Path(tempfile.mkdtemp(prefix="wb-projects-"))
        self.write("paths.toml", f"out = '{out.as_posix()}'\n[roots.projects]\nhost = '{projects.as_posix()}'\n")
        config = wbconfig.load(self.folder)
        settings = resolve(config, self.FOLDER_SCHEMAS)
        self.assertEqual(settings.warnings, [])
        roots = {root.name: root for root in settings.roots}
        self.assertEqual((roots["out"].host, roots["out"].mode), (out.as_posix(), "rw"))
        ci = settings.modules["ci"]
        self.assertEqual(Path(ci["store"]), out / "store")  # natively: the host's own path
        self.assertEqual(Path(ci["records"]), out / "ci" / "records")
        self.assertEqual(Path(ci["pin_cache"]), out / "cache" / "pins")
        self.assertEqual(settings.modules["toolchain"]["pin_cache"], ci["pin_cache"])  # one pin cache
        self.assertEqual(settings.modules["release"]["store"], ci["store"])  # one Store, read by release too
        with mock.patch.dict(os.environ, {"WB_IN_CONTAINER": "1"}):
            inside = resolve(config, self.FOLDER_SCHEMAS)
        self.assertEqual(inside.modules["ci"]["store"], "/mnt/out/store")
        self.assertEqual(inside.modules["ci"]["pin_cache"], "/mnt/out/cache/pins")
        self.assertEqual(inside.modules["release"]["store"], "/mnt/out/store")
        self.assertEqual({r.name: r.container for r in inside.roots}, {"out": "/mnt/out", "projects": "/mnt/projects"})
        workspace = Workspace(config)  # the host reads the same folders, in its own spelling
        self.assertEqual(workspace.store_root(), Path(out.as_posix()) / "store")
        self.assertEqual(workspace.folder("pin_cache"), Path(out.as_posix()) / "cache" / "pins")
        self.assertEqual(workspace.records("demo"), Path(out.as_posix()) / "ci" / "records" / "demo")
        self.assertEqual(workspace.host_path("/mnt/out/store/x"), Path(out.as_posix()) / "store" / "x")
        run = Path(tempfile.mkdtemp(prefix="wb-run-"))
        (run / "token").write_text("t", encoding="ascii")
        service = compose.generate(config, run, deployment.Deployment(engine=deployment.Engine("docker-desktop")))["services"]["wb"]
        self.assertIn(f"{out.as_posix()}:/mnt/out:rw", service["volumes"])
        self.assertIn(f"{projects.as_posix()}:/mnt/projects:ro", service["volumes"])
        self.assertEqual(service["environment"]["WB_OWNED_DIRS"],
                         "/mnt/out/cache/pins:/mnt/out/ci/records:/mnt/out/store")

    def test_the_old_out_root_spelling_is_read_with_a_warning(self):
        from wb.workspace import Workspace
        out = Path(tempfile.mkdtemp(prefix="wb-out-"))
        self.write("paths.toml", f"[roots.out]\nhost = '{out.as_posix()}'\ncontainer = '/mnt/out'\nmode = 'rw'\n")
        config = wbconfig.load(self.folder)
        settings = resolve(config, self.FOLDER_SCHEMAS)
        warnings = "\n".join(settings.warnings)
        self.assertEqual(len(settings.warnings), 2, warnings)
        self.assertIn(f"paths.toml:2: [paths.roots.out] is the old spelling of the out root: write [paths] out = "
                      f"'{out.as_posix()}'", warnings)
        self.assertIn("paths.toml:3: paths.roots.out.container: container paths are derived", warnings)
        self.assertNotIn("removed after", warnings)
        self.assertEqual(settings.modules["ci"]["records"], "")  # the old spelling derives no folder
        self.assertIsNone(Workspace(config).folder("records"))
        self.assertEqual(wbconfig.deprecations(config), settings.warnings)

    def test_a_retired_key_is_a_load_error_naming_its_file_line_and_replacement(self):
        out = Path(tempfile.mkdtemp(prefix="wb-out-"))
        self.write("paths.toml", f"out = '{out.as_posix()}'\n")
        self.write("modules/ci.toml", "records = '/x/records'\n")
        with self.assertRaises(wbconfig.ConfigError) as raised:
            wbconfig.load(self.folder)
        self.assertEqual(str(raised.exception), "retired config key: modules/ci.toml:1: modules.ci.records: this "
                                                "folder is <out>/ci/records, named once by [paths] out; remove the key")
        config = wbconfig.load(self.folder, retired_ok=True)  # what wb config show --local reads, to list them
        with self.assertRaises(SettingsError) as raised:  # and the daemon's own resolve refuses it the same way
            resolve(config, self.FOLDER_SCHEMAS)
        self.assertIn("modules/ci.toml:1: modules.ci.records", str(raised.exception))
        for file, text, line, key in (
                ("modules/ci.toml", "store = 'x'\n", 1, "modules.ci.store"),
                ("modules/ci.toml", "x = 1\npin_cache = 'x'\n", 2, "modules.ci.pin_cache"),
                ("modules/toolchain.toml", "pin_cache = 'x'\n", 1, "modules.toolchain.pin_cache"),
                ("modules/lab.toml", "launcher = 'old.bat'\n", 1, "modules.lab.launcher"),
                ("modules/lab.toml", "keep_worlds = []\n", 1, "modules.lab.keep_worlds"),  # set, though empty
                ("modules/vast.toml", "root = '/x'\n", 1, "modules.vast.root"),
                ("modules/vast.toml", "templates = []\n", 1, "modules.vast.templates"),
                ("modules/ci.toml", "[projects.demo]\nrepo = 'demo'\nworkflow = 'ci'\n", 3,
                 "modules.ci.projects.demo.workflow")):
            with self.subTest(key=key):
                for old in ("ci", "toolchain", "lab", "vast"):
                    (self.folder / "modules" / f"{old}.toml").unlink(missing_ok=True)
                self.write(file, text)
                with self.assertRaises(wbconfig.ConfigError) as raised:
                    wbconfig.load(self.folder)
                self.assertIn(f"{file}:{line}: {key}: ", str(raised.exception))
                self.assertTrue(str(raised.exception).endswith("; remove the key"), str(raised.exception))
        self.write("modules/lab.toml", "launcher = 'a'\nprofile = 'b'\n")
        with self.assertRaises(wbconfig.ConfigError) as raised:
            wbconfig.load(self.folder)
        self.assertTrue(str(raised.exception).startswith("retired config keys: "), str(raised.exception))
        self.assertIn("modules.lab.launcher", str(raised.exception))
        self.assertIn("modules.lab.profile", str(raised.exception))

    def test_the_out_root_named_twice_and_unknown_paths_keys_are_refused(self):
        out = Path(tempfile.mkdtemp(prefix="wb-out-"))
        self.write("paths.toml", f"out = '{out.as_posix()}'\n[roots.out]\nhost = '{out.as_posix()}'\nmode = 'rw'\n")
        with self.assertRaises(SettingsError) as raised:
            resolve(wbconfig.load(self.folder))
        self.assertIn("both name the out root", str(raised.exception))
        self.write("paths.toml", "out = 3\n")
        with self.assertRaises(SettingsError) as raised:
            resolve(wbconfig.load(self.folder))
        self.assertIn("paths.toml:1", str(raised.exception))
        self.write("paths.toml", "store = 'x'\n")
        with self.assertRaises(SettingsError) as raised:
            resolve(wbconfig.load(self.folder))
        self.assertIn("unknown key paths.store (known: backup, out, releases, roots)", str(raised.exception))

    def test_releases_and_backup_are_read_from_paths(self):
        import os
        from unittest import mock
        from wb import backup, releases
        target, kept = Path(tempfile.mkdtemp(prefix="wb-releases-")), Path(tempfile.mkdtemp(prefix="wb-backup-"))
        self.write("paths.toml", f"releases = '{target.as_posix()}'\nbackup = '{kept.as_posix()}'\n")
        config = wbconfig.load(self.folder)
        resolve(config)
        environ = {k: v for k, v in os.environ.items() if k != "WB_RELEASES"}
        with mock.patch.dict(os.environ, environ, clear=True):
            self.assertEqual(releases.root(config), Path(target.as_posix()))
        other = Path(tempfile.mkdtemp(prefix="wb-releases-env-"))
        with mock.patch.dict(os.environ, {"WB_RELEASES": str(other)}):
            self.assertEqual(releases.root(config), other)  # the variable still wins
        self.assertEqual(backup._target(config, None), Path(kept.as_posix()))

    def test_wrong_type(self):
        self.write("core/api.toml", "port = 'seven'\n")
        with self.assertRaises(SettingsError) as raised:
            resolve(wbconfig.load(self.folder))
        self.assertIn("core/api.toml:1", str(raised.exception))


class Types(unittest.TestCase):
    def test_coercion(self):
        spec = {"type": "duration"}
        self.assertEqual(types.coerce("d", spec, "90m"), 5400)
        self.assertEqual(types.coerce("b", {"type": "bool"}, "yes"), True)
        self.assertEqual(types.coerce("l", {"type": "list", "items": "int"}, "1,2,3"), [1, 2, 3])
        with self.assertRaises(types.ValueError_):
            types.coerce("m", {"type": "money", "max": 1}, 2)
        with self.assertRaises(types.ValueError_):
            types.validate({"a": {"type": "int"}}, {"b": 1})

    def test_a_digest_is_how_a_path_input_is_recorded(self):
        self.assertEqual(types.normalise_spec("p", {"type": "path.in", "digest": "git"})["digest"], "git")
        self.assertEqual(types.normalise_spec("p", {"type": "path.in", "digest": "none"})["digest"], "none")
        for bad in ({"type": "string", "digest": "git"}, {"type": "path.in", "digest": "mtime"}):
            with self.assertRaises(types.ValueError_):
                types.normalise_spec("p", bad)
        from wb_core.manifest import ManifestError, parse
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "module.toml"
            path.write_text('[module]\nname = "m"\nversion = "1"\n\n[[command]]\nname = "c"\nhandler = "m:c"\n'
                            'deterministic = true\nparams.repo = { type = "path.in", digest = "git" }\n',
                            encoding="utf-8")
            with self.assertRaises(ManifestError):  # a cached command is cached by its inputs' content
                parse(path, "m")
            path.write_text(path.read_text(encoding="utf-8").replace('"git"', '"none"'), encoding="utf-8")
            with self.assertRaises(ManifestError):
                parse(path, "m")

    def test_a_sized_command_names_a_file_of_its_own_package_and_a_fallback(self):
        from wb_core.manifest import ManifestError, parse
        head = '[module]\nname = "m"\nversion = "1"\n\n[[command]]\nname = "c"\nhandler = "wb_m.x:c"\n'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "module.toml"
            for resources in ('{ mem_gb = 8, mem_from = "wb_other.x:size" }', '{ mem_from = "wb_m.x:size" }',
                              '{ mem_gb = 8, mem_from = "wb_m.x" }'):
                path.write_text(head + f"resources = {resources}\n", encoding="utf-8")
                with self.assertRaises(ManifestError, msg=resources):
                    parse(path, "wb_m")
            path.write_text(head + 'resources = { mem_gb = 8, mem_from = "wb_m.size:mem_gb" }\n', encoding="utf-8")
            self.assertEqual(parse(path, "wb_m").commands[0].resources["mem_from"], "wb_m.size:mem_gb")


    def test_a_plan_quote_is_declared_beside_a_quote_handler(self):
        from wb_core.manifest import ManifestError, parse
        head = '[module]\nname = "m"\nversion = "1"\n\n[[command]]\nname = "c"\nhandler = "wb_m.x:c"\n'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "module.toml"
            for extra in ('quote_kind = "plan"\n', 'quote = "wb_m.x:q"\nspends = true\nquote_kind = "free"\n'):
                path.write_text(head + extra, encoding="utf-8")
                with self.assertRaises(ManifestError, msg=extra):
                    parse(path, "wb_m")
            path.write_text(head + 'quote = "wb_m.x:q"\nspends = true\n', encoding="utf-8")
            self.assertEqual(parse(path, "wb_m").commands[0].quote_kind, "price")
            path.write_text(head + 'quote = "wb_m.x:q"\nspends = true\nquote_kind = "plan"\n', encoding="utf-8")
            self.assertEqual(parse(path, "wb_m").commands[0].quote_kind, "plan")
        root = Path(__file__).resolve().parents[1] / "modules"
        kinds = {f"{m}.{c.name}": c.quote_kind for m, package in (("release", "wb_release"), ("vast", "wb_vast"))
                 for c in parse(root / m / package / "module.toml", package).commands if c.quote}
        self.assertEqual(kinds["release.publish"], "plan")
        self.assertEqual({kinds["vast.rent"], kinds["vast.probe"]}, {"price"})

    def test_an_object_says_what_it_holds(self):
        table = types.normalise_spec("t", {"type": "object", "fields": {"a": "int", "b": {"type": "bool",
                                                                                          "optional": True}}})
        self.assertEqual(types.coerce("t", table, {"a": 1}), {"a": 1})  # an optional key left out stays out
        with self.assertRaises(types.ValueError_) as raised:
            types.coerce("t", table, {"a": 1, "c": 2})
        self.assertEqual(raised.exception.field, "t.c")
        by_name = types.normalise_spec("m", {"type": "object", "entries": {"type": "object", "fields": {"x": "string"}}})
        with self.assertRaises(types.ValueError_) as raised:
            types.coerce("m", by_name, {"one": {"x": "s"}, "two": {"x": 3}})
        self.assertEqual(raised.exception.field, "m.two.x")
        self.assertEqual(types.json_schema(by_name)["additionalProperties"]["properties"]["x"], {"type": "string"})
        for bad in ({"type": "string", "entries": "int"}, {"type": "object", "fields": {}, "entries": "int"},
                    {"type": "object", "fields": {"a": "nope"}}):
            with self.assertRaises(types.ValueError_):
                types.normalise_spec("p", bad)

    def test_the_module_tables_read_as_maps_are_typed_at_load(self):
        """[modules.ci.projects], [modules.ci] tool_env, [modules.toolchain] substitutions and [modules.ledger]
        parsers are checked with the rest of the config: a wrong key or type stops the daemon with its file and line,
        not the first command that reads it."""
        from wb_core.manifest import discover
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from harness import REPO
        schemas = {m.name: m.config for m in discover([REPO / "modules"]) if m.name in ("ci", "toolchain", "ledger")}
        folder = Path(tempfile.mkdtemp(prefix="wb-typed-"))
        (folder / "modules").mkdir()

        def check(name, text):
            (folder / "modules" / name).write_text(text, encoding="utf-8")
            try:
                return resolve(wbconfig.load(folder), schemas)
            finally:
                (folder / "modules" / name).unlink()

        good = check("ci.toml", "[projects.demo]\nrepo = 'Demo'\npython = ['r.txt']\ngate = false\n"
                                "[projects.demo.env]\nGRADLE_OPTS = '-Xmx1g'\n")
        self.assertEqual(good.modules["ci"]["projects"],
                         {"demo": {"repo": "Demo", "python": ["r.txt"], "gate": False, "env": {"GRADLE_OPTS": "-Xmx1g"}}})
        for name, text, where, key in (
                ("ci.toml", "[projects.demo]\nrepo = 'Demo'\nbranch = 'main'\n", "modules/ci.toml:3",
                 "modules.ci.projects.demo.branch"),
                ("ci.toml", "[projects.demo]\ngate = 3\n", "modules/ci.toml:2", "modules.ci.projects.demo.gate"),
                ("ci.toml", "[projects.demo.env]\nN = 3\n", "modules/ci.toml:2", "modules.ci.projects.demo.env.N"),
                ("ci.toml", "[tool_env]\nORTHRUS_SCRUB_RULES_FILE = 1\n", "modules/ci.toml:2",
                 "modules.ci.tool_env.ORTHRUS_SCRUB_RULES_FILE"),
                ("toolchain.toml", "[substitutions]\n'a:b:1' = 2\n", "modules/toolchain.toml:",
                 "modules.toolchain.substitutions.a:b:1"),
                ("ledger.toml", "[parsers.client]\nfps = 1\n", "modules/ledger.toml:2", "modules.ledger.parsers.client.fps")):
            with self.subTest(key=key):
                with self.assertRaises(SettingsError) as raised:
                    check(name, text)
                self.assertIn(where, str(raised.exception))
                self.assertIn(f": {key}: ", str(raised.exception))

class TreeDigests(unittest.TestCase):
    def test_unchanged_files_are_not_read_again(self):
        import os
        from unittest import mock
        from wb_core import module
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("a.bin", "b.bin"):
                (root / name).write_bytes(name.encode() * 1000)
                os.utime(root / name, (time.time() - 60, time.time() - 60))  # older than the racy window
            known: dict = {}
            first = module.sha256_tree(root, known)
            with mock.patch.object(module, "sha256_file", side_effect=module.sha256_file) as read:
                self.assertEqual(module.sha256_tree(root, known), first)
                self.assertEqual(read.call_count, 0)  # both from what is known
                (root / "a.bin").write_bytes(b"changed")
                changed = module.sha256_tree(root, known)
                self.assertEqual(read.call_count, 1)  # only the file that changed
            self.assertNotEqual(changed, first)
            self.assertEqual(changed, module.sha256_tree(root))  # the same digest as without the record

    def test_a_watched_digest_lists_a_folder_whole_before_it_reads_and_stops_when_its_watch_raises(self):
        from unittest import mock
        from wb_core import module
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "deep").mkdir()
            for index in range(5):
                (root / "deep" / f"{index}.bin").write_bytes(b"x" * (index + 1))
            seen = []
            watched = module.sha256_tree(root, None, lambda *call: seen.append(call))
            self.assertEqual(watched, module.sha256_tree(root))  # a watch changes nothing of the digest
            stages = [call[0] for call in seen]
            self.assertEqual(stages.index("listed"), stages.index("reading") - 1)  # the whole list, then the reads
            self.assertEqual(seen[stages.index("listed")][1:], (5, 15, 0))
            self.assertEqual(seen[-1], ("reading", 5, 15, 15))

            def refuse(stage, files, size, read):
                if stage == "listed":
                    raise module.ParamError("too large")
            with mock.patch.object(module, "sha256_file", side_effect=module.sha256_file) as read:
                with self.assertRaises(module.ParamError):
                    module.sha256_tree(root, None, refuse)
                self.assertEqual(read.call_count, 0)  # refused by its size: not a byte was read
            with mock.patch.object(module, "LISTED_EVERY", 2):
                listing = []
                module.sha256_tree(root, None, lambda *call: listing.append(call))
            self.assertEqual([call[1] for call in listing if call[0] == "listing"], [2, 4])  # said while it lists


class CacheKey(unittest.TestCase):
    def test_a_modules_config_is_part_of_a_cached_results_key(self):
        from types import SimpleNamespace
        from wb_core.manifest import Command
        from wb_core.service import Workbench
        service = Workbench.__new__(Workbench)  # only the key arithmetic
        service.image_digest = "sha256:" + "0" * 64
        service.modules, service.checker, service.python = {}, SimpleNamespace(jdks={}), sys.executable
        command = Command(module="m", name="c", summary="", handler="m:c", version="1", deterministic=True)
        keys = []
        for greeting in ("hello", "hi", "hi"):
            service.settings = SimpleNamespace(modules={"m": {"greeting": greeting}, "other": {"x": greeting}})
            keys.append(service._cache_key(command, {"text": "a"}, []))
        self.assertNotEqual(keys[0], keys[1])  # a config change never serves the old result
        self.assertEqual(keys[1], keys[2])


class QuoteExpiry(unittest.TestCase):
    """A plan that costs nothing and is checked again when it runs waits a day for a yes; a price waits minutes."""

    @staticmethod
    def ttl(kind: str, quote: dict, quotes: dict | None = None) -> float:
        from types import SimpleNamespace
        from wb_core.service import Workbench
        settings = SimpleNamespace(core={"quotes": quotes or resolve(wbconfig.Config(None)).core["quotes"]})
        entry = SimpleNamespace(command=SimpleNamespace(quote_kind=kind))
        return Workbench._quote_ttl(SimpleNamespace(settings=settings), entry, quote)

    def test_defaults(self):
        core = resolve(wbconfig.Config(None)).core["quotes"]
        self.assertEqual((core["ttl"], core["plan_ttl"]), (300.0, 86400.0))

    def test_a_free_plan_waits_plan_ttl(self):
        self.assertEqual(self.ttl("plan", {"max_cost": 0.0, "plan": {}}), 86400.0)
        self.assertEqual(self.ttl("plan", {"max_cost": 0}, {"ttl": 300.0, "plan_ttl": 7200.0}), 7200.0)

    def test_a_price_keeps_ttl(self):
        for kind, quote in (("price", {"max_cost": 0.0}), ("price", {"max_cost": 1.2, "dph": 0.4}),
                            ("plan", {"max_cost": 0.5}), ("plan", {"max_cost": 0.0, "dph": 0.3}),
                            ("plan", {}), ("plan", {"max_cost": "0"}), ("plan", {"max_cost": False})):
            self.assertEqual(self.ttl(kind, quote), 300.0, msg=(kind, quote))

    def test_plan_ttl_is_bounded(self):
        with self.assertRaises(SettingsError):
            resolve(wbconfig.Config(None, {"core": {"quotes": {"plan_ttl": "8d"}}}))
        with self.assertRaises(SettingsError):
            resolve(wbconfig.Config(None, {"core": {"quotes": {"ttl": "24h"}}}))  # a price never waits a day


class StateFolder(unittest.TestCase):
    def test_a_native_daemon_keeps_its_state_in_the_users_folder(self):
        import os
        from unittest import mock
        from wb_core import settings as wbsettings
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "workbench.toml").write_text("", encoding="utf-8")
            resolved = resolve(wbconfig.load(folder))
            with mock.patch.dict(os.environ, {"WB_IN_CONTAINER": ""}), \
                    mock.patch.object(wbsettings, "in_container", return_value=False):
                os.environ.pop("WB_STATE_DIR", None)
                self.assertEqual(resolved.state_dir, wbsettings.native_state_dir())  # never a drive's root
            with mock.patch.object(wbsettings, "in_container", return_value=True):
                self.assertEqual(resolved.state_dir, Path("/var/lib/wb"))       # the container's volume
            with mock.patch.dict(os.environ, {"WB_STATE_DIR": folder}):
                self.assertEqual(resolved.state_dir, Path(folder))             # the environment wins


class LogFiles(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.pair = logs.RollingPair(self.folder, 1)  # every record after the first is past the size limit
        self.addCleanup(self.pair.close)

    def _write(self, msg: str):
        self.pair.write({"ts": time.time(), "level": "INFO", "msg": msg})

    def test_files_that_cannot_be_packed_go_on_and_are_packed_once_they_can(self):
        def full(source, target, *_):
            target.write(source.read(4))
            raise OSError(28, "No space left on device")
        self._write("one")
        with mock.patch.object(logs.shutil, "copyfileobj", full):
            self._write("two")
            self._write("three")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["latest.jsonl", "latest.log"])
        self.assertEqual(len((self.folder / "latest.log").read_text().splitlines()), 3)
        self.pair.roll_after = 0.0  # ROLL_RETRY is over
        self._write("four")
        self.assertEqual(len((self.folder / "latest.log").read_text().splitlines()), 1)
        self.assertEqual(len(list(self.folder.glob("*.gz"))), 2)

    def test_files_that_could_not_be_opened_are_opened_by_a_later_record(self):
        self._write("one")
        with mock.patch.object(logs, "open", side_effect=OSError(28, "full"), create=True), \
                self.assertRaises(OSError):
            self._write("two")
        self.pair.roll_after = 0.0
        self._write("three")
        self.assertIn("three", (self.folder / "latest.log").read_text())

    def test_files_of_an_earlier_day_stay_due_until_they_are_packed(self):
        def fails(*_, **__):
            raise OSError(28, "No space left on device")
        yesterday = time.time() - 86400
        for case in ("at startup", "packing", "packing and opening"):
            with self.subTest(case), tempfile.TemporaryDirectory() as name:
                folder = Path(name)
                for file in ("latest.log", "latest.jsonl"):
                    (folder / file).write_text("yesterday\n")
                    os.utime(folder / file, (yesterday, yesterday))
                record = {"ts": time.time(), "level": "INFO", "msg": "today"}
                with mock.patch.object(logs.gzip, "open", fails):
                    pair = logs.RollingPair(folder, 1 << 20)  # never past the size limit
                    if case != "at startup":
                        pair.roll_after = 0.0
                        if case == "packing":
                            pair.write(record)
                        else:
                            with mock.patch.object(logs, "open", fails, create=True), self.assertRaises(OSError):
                                pair.write(record)
                pair.write(record)
                self.assertEqual(list(folder.glob("*.gz")), [])  # ROLL_RETRY is not over
                pair.roll_after = 0.0
                pair.write(record)
                pair.close()
                self.assertEqual(len((folder / "latest.log").read_text().splitlines()), 1)
                self.assertEqual(len(list(folder.glob("*.gz"))), 2)


class Quiet(unittest.TestCase):
    def test_a_measurement_on_the_host_keeps_new_container_work_waiting(self):
        from wb_core.service import Running, Workbench
        service = Workbench.__new__(Workbench)  # only the scheduling arithmetic
        service.cpu_budget, service.mem_budget = 8.0, 8.0
        service.running = {"j1": Running("j1", "host", 0.0, 0.0, set(), True)}
        self.assertFalse(service._fits("container", 1.0, 1.0, set(), False))  # the same hardware
        self.assertTrue(service._fits("rental", 0.0, 0.0, set(), False))      # another machine
        service.running = {"j2": Running("j2", "container", 1.0, 1.0, set(), False)}
        self.assertFalse(service._fits("host", 0.0, 0.0, set(), True))         # a measurement waits for quiet


class Paths(unittest.TestCase):
    def setUp(self):
        self.map = PathMap([Root("projects", "/srv/projects", "/mnt/projects", "ro"),
                            Root("out", "/srv/work/out", "/mnt/out", "rw")])

    def test_host_and_container_forms(self):
        self.assertEqual(self.map.resolve("/srv/projects/mymod/tools").container, "/mnt/projects/mymod/tools")
        self.assertEqual(self.map.resolve("/mnt/projects/mymod/tools").container, "/mnt/projects/mymod/tools")
        self.assertEqual(self.map.resolve("/srv/work/out/x", need_write=True).container, "/mnt/out/x")
        self.assertEqual(self.map.resolve("/mnt/out/x").container, "/mnt/out/x")
        self.assertEqual(self.map.resolve("/srv/work/out").container, "/mnt/out")

    def test_identity_mounts(self):
        """A root mounted at its own host path (container = host) resolves to itself."""
        same = PathMap([Root("work", "/srv/work", "/srv/work", "rw")])
        self.assertEqual(same.resolve("/srv/work/a/b", need_write=True).container, "/srv/work/a/b")
        self.assertEqual(same.to_host("/srv/work/a/b"), "/srv/work/a/b")

    def test_refusals(self):
        with self.assertRaises(PathError):
            self.map.resolve("/srv/elsewhere")
        with self.assertRaises(PathError):
            self.map.resolve("/srv/projects-other/x")  # a sibling whose name starts like a root is not under it
        with self.assertRaises(PathError) as refused:
            self.map.resolve("/srv/projects/mymod", need_write=True)
        # A folder the job may not write: the refusal names where it may write, and its fix says so too.
        self.assertIn("read-only; write under /srv/work/out (out)", str(refused.exception))
        self.assertEqual(refused.exception.fix, "give a folder under /srv/work/out (out)")
        with self.assertRaises(PathError) as nowhere:
            PathMap([Root("projects", "/srv/projects", "/mnt/projects", "ro")]).resolve("/srv/projects/x", need_write=True)
        self.assertEqual(nowhere.exception.fix, "add a read-write root under [paths.roots]")
        for value in ("relative/path", "C:/work", "/srv/work/out/../../etc/passwd"):  # scrub: allow
            with self.assertRaises(PathError, msg=value):
                self.map.resolve(value)

    def test_host_path(self):
        self.assertEqual(self.map.to_host("/mnt/out/cmp-01/report.json"), "/srv/work/out/cmp-01/report.json")
        self.assertEqual(self.map.to_host("/mnt/projects"), "/srv/projects")
        self.assertEqual(self.map.to_host("/var/lib/wb/jobs/x"), "/var/lib/wb/jobs/x")  # under no root: as it was


class Lifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon(files={"modules/selftest.toml": "greeting = 'hi'\n"}).start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_health_and_registry(self):
        health = self.c.health()
        self.assertTrue(health["ok"])
        names = {c["name"]: c for c in self.c.commands(all=True)}
        self.assertIn("selftest.echo", names)
        self.assertTrue(names["selftest.echo"]["active"])
        self.assertTrue(names["selftest.spend"]["spends"])
        self.assertFalse(names["selftest.echo"]["listed"])
        self.assertEqual(health["activities"], 0)

    def test_echo_ok_with_output_measurement_and_module_config(self):
        result = self.c.submit("selftest.echo", {"text": "ab", "times": "3"}).result(timeout=60)
        self.assertEqual(result["schema"], "wb/result/v1")
        self.assertEqual((result.outcome, result.code), ("ok", 0))
        self.assertEqual(result.data.text, "ababab")
        self.assertEqual(result.data.greeting, "hi")
        self.assertEqual(result["measurements"][0]["value"], 6)
        self.assertEqual(result["outputs"][0]["name"], "echo")
        self.assertEqual(len(result["outputs"][0]["sha256"]), 64)
        self.assertIn("echo", result["timings"]["phases"])

    def test_cache_for_deterministic_command(self):
        first = self.c.submit("selftest.echo", {"text": "cache-me"}).result(timeout=60)
        second = self.c.submit("selftest.echo", {"text": "cache-me"}).result(timeout=60)
        fresh = self.c.submit("selftest.echo", {"text": "cache-me"}, fresh=True).result(timeout=60)
        self.assertFalse(first["cache"]["hit"])
        self.assertTrue(second["cache"]["hit"])
        self.assertEqual(second["cache"]["from"], first["job"])
        self.assertEqual(second["data"], first["data"])
        self.assertFalse(fresh["cache"]["hit"])

    def test_invalid_params_settle_with_usage(self):
        result = self.c.submit("selftest.echo", {"times": 0}).result(timeout=10)
        self.assertEqual((result.state, result.outcome, result.code), ("settled", "usage", 2))
        self.assertEqual(result["reasons"][0]["name"], "times")
        unknown = self.c.submit("selftest.echo", {"nope": 1}).result(timeout=10)
        self.assertEqual(unknown.outcome, "usage")

    def test_unknown_command_is_404(self):
        with self.assertRaises(WbError) as raised:
            self.c.submit("selftest.nothing", {})
        self.assertEqual(raised.exception.status, 404)

    def test_outcome_codes(self):
        for outcome, code in (("finding", 1), ("usage", 2), ("environment", 3), ("crash", 3)):
            result = self.c.submit("selftest.fail", {"outcome": outcome}).result(timeout=60)
            self.assertEqual(result.code, code, outcome)
        crash = self.c.submit("selftest.fail", {"outcome": "crash"}).result(timeout=60)
        self.assertIn("RuntimeError", crash.summary)
        self.assertNotIn("Traceback", json.dumps(crash))

    def test_cancel_running_job(self):
        job = self.c.submit("selftest.sleep", {"seconds": "30s"})
        for _ in range(100):
            if job.refresh().state == "running":
                break
            time.sleep(0.1)
        job.cancel()
        result = job.wait(timeout=30)
        self.assertEqual(result.state, "cancelled")
        self.assertEqual(result.exit_code, 4)

    def test_approval_flow_with_requote(self):
        job = self.c.submit("selftest.spend", {"price": 0.0, "raise_to": 0.5})
        with self.assertRaises(ApprovalRequired) as raised:
            job.result(timeout=60)
        first = raised.exception.quote
        self.assertEqual(first["dph"], 0.0)
        import calendar
        left = calendar.timegm(time.strptime(first["expires_at"][:19], "%Y-%m-%dT%H:%M:%S")) - time.time()
        self.assertLess(left, 301, "a priced quote keeps [quotes] ttl, five minutes, even at no cost")
        self.assertIn("question", raised.exception.prompt)
        with self.assertRaises(WbError) as wrong:
            job.approve("q_NOTTHEQUOTE")
        self.assertEqual(wrong.exception.status, 409)
        # A job's own token reads what the job needs but never approves: the person's token does.
        from wb.client import Client
        token = self.d.workbench.job_token(job.id)
        as_job = Client(self.c.url, token).job(job.id)
        self.assertEqual(as_job.refresh().state, "awaiting_approval")
        with self.assertRaises(WbError) as refused:
            as_job.approve(first["id"])
        self.assertEqual(refused.exception.status, 403)
        job.approve(first["id"], via="relayed")
        with self.assertRaises(ApprovalRequired) as again:
            job.result(timeout=60)  # the run found a higher price: a new quote, the old yes void
        second = again.exception.quote
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["dph"], 0.5)
        job.approve(second["id"])
        result = job.result(timeout=60)
        self.assertEqual(result.outcome, "ok")
        self.assertEqual(result.data.quote, second["id"])
        self.assertEqual(result["approval"]["approved"]["via"], "direct")
        self.assertEqual(result["cost"]["amount"], 0.0)
        with self.assertRaises(WbError) as ended:
            as_job.refresh()  # the job ended, and its token with it
        self.assertEqual(ended.exception.status, 401)

    def test_a_cancel_while_a_quote_is_made_stands(self):
        workbench, store = self.d.workbench, self.d.workbench._store_quote

        def state(job):
            for _ in range(200):
                if job.id not in workbench.quoting and job.id not in workbench.running:
                    break
                time.sleep(0.05)
            return job.refresh().state

        def cancelled_first(job, *args, **kwargs):
            workbench.cancel(job)
            return store(job, *args, **kwargs)

        def cancelled_after(job, *args, **kwargs):
            stored = store(job, *args, **kwargs)
            workbench.cancel(job)
            return stored
        with mock.patch.object(workbench, "_store_quote", cancelled_first):
            self.assertEqual(state(self.c.submit("selftest.spend", {"price": 0.0})), "cancelled")
        with mock.patch.object(workbench, "_run_worker_sync", side_effect=lambda job, *a, **k: workbench.cancel(job)
                               and {"outcome": "environment", "summary": "no quote"}):
            self.assertEqual(state(self.c.submit("selftest.spend", {"price": 0.0})), "cancelled")
        for moment in (cancelled_first, cancelled_after):  # the job runs, and its worker asks for a new yes
            job = self.c.submit("selftest.spend", {"price": 0.0, "raise_to": 0.5})
            with self.assertRaises(ApprovalRequired) as raised:
                job.result(timeout=60)
            with mock.patch.object(workbench, "_store_quote", moment):
                job.approve(raised.exception.quote["id"])
                for _ in range(400):
                    if job.refresh().state == "cancelled":
                        break
                    time.sleep(0.05)
                self.assertEqual(state(job), "cancelled", moment.__name__)
            self.assertIsNone(workbench.db.one("SELECT 1 FROM quote WHERE job = ? AND status = 'open'", (job.id,)))

    def test_a_yes_never_brings_a_cancelled_job_back(self):
        workbench = self.d.workbench
        job = self.c.submit("selftest.spend", {"price": 0.0})
        with self.assertRaises(ApprovalRequired) as raised:
            job.result(timeout=60)
        add_event, cancels = workbench.add_event, []

        def cancelled_meanwhile(name, kind, data, ts=None):
            if kind == "approval" and not cancels:
                cancels.append(threading.Thread(target=workbench.cancel, args=(name,)))
                cancels[0].start()
                cancels[0].join(1)  # it cannot end before the yes is whole
            return add_event(name, kind, data, ts)
        with mock.patch.object(workbench, "add_event", cancelled_meanwhile):
            job.approve(raised.exception.quote["id"])
            cancels[0].join(30)
        self.assertEqual(job.result(timeout=60).state, "cancelled")

    def _until(self, ready, seconds=60):
        end = time.time() + seconds
        while not ready():
            self.assertLess(time.time(), end, "waited too long")
            time.sleep(0.05)

    def test_a_cancel_while_a_job_is_submitted_stands(self):
        workbench, translate = self.d.workbench, self.d.workbench._translate

        def cancelled_first(command, params, out):
            workbench.cancel(workbench.db.one("SELECT id FROM job WHERE state = 'new'")["id"])
            return translate(command, params, out)
        for command, params in (("selftest.echo", {"text": "a"}), ("selftest.spend", {"price": 0.0})):
            with mock.patch.object(workbench, "_translate", cancelled_first):
                job = workbench.submit(command, params)
            self.assertEqual(job["state"], "cancelled", command)
            self.assertNotIn(job["job"], workbench.quoting)
            time.sleep(0.5)  # the dispatcher has nothing to take
            self.assertEqual(workbench._job_row(job["job"])["state"], "cancelled", command)

    def test_a_child_submitted_as_its_parent_ends_is_cancelled(self):
        workbench = self.d.workbench
        parent = self.c.submit("selftest.echo", {"text": "parent"}, fresh=True)
        parent.result(timeout=60)
        child = workbench.submit("selftest.sleep", {"seconds": "20s"}, parent=parent.id)
        self.assertEqual(child["state"], "cancelled")

        # one queued after the parent's children were cancelled, and before the parent's own end
        finish, late = workbench._finish, []

        def submitted_first(job, *args, **kwargs):
            if job == parent.id and not late:
                late.append(workbench.submit("selftest.sleep", {"seconds": "20s"}, parent=job)["job"])
            return finish(job, *args, **kwargs)
        with mock.patch.object(workbench, "_finish", submitted_first):
            parent = self.c.submit("selftest.sleep", {"seconds": "1s"}, fresh=True)
            parent.result(timeout=60)
            self._until(lambda: late and workbench._job_row(late[0])["state"] in ("cancelled", "settled"), 15)
        self.assertEqual(workbench._job_row(late[0])["state"], "cancelled")

    def test_a_cancel_of_a_job_quoted_again_takes_its_children_and_its_token(self):
        workbench, tokens, token = self.d.workbench, [], self.d.workbench.job_token
        job = self.c.submit("selftest.spend", {"price": 0.0, "raise_to": 0.5})
        with self.assertRaises(ApprovalRequired) as raised:
            job.result(timeout=60)
        first = raised.exception.quote["id"]
        with mock.patch.object(workbench, "job_token", lambda name: tokens.append(token(name)) or tokens[-1]):
            job.approve(first)
            child = self.c.submit("selftest.sleep", {"seconds": "30s"}, fresh=True)
            workbench.db.execute("UPDATE job SET parent = ? WHERE id = ?", (job.id, child.id))
            self._until(lambda: job.id not in workbench.running and workbench.db.one(
                "SELECT 1 FROM quote WHERE job = ? AND status = 'open' AND id != ?", (job.id, first)))
        self.assertEqual(workbench.cancel(job.id)["state"], "cancelled")
        self.assertEqual(child.result(timeout=20).state, "cancelled")
        self.assertTrue(tokens)
        self.assertNotIn(job.id, [workbench.token_job(one) for one in tokens])

    def test_a_cancel_outlives_a_restart(self):
        first = Daemon().start()
        second, held = None, threading.Event()
        try:
            workbench, inputs = first.workbench, first.workbench._inputs

            def digesting(*args, **kwargs):
                held.wait(60)
                return inputs(*args, **kwargs)
            with mock.patch.object(workbench, "_inputs", digesting):
                job = workbench.submit("selftest.echo", {"text": "restart"})["job"]
                self._until(lambda: job in workbench.running)
                workbench.cancel(job)
                state = first.root / "state-of-a-daemon-that-died"
                shutil.copytree(first.state, state)
                second = Daemon(state=state).start()
                self._until(lambda: second.workbench._job_row(job)["state"] in ("cancelled", "settled"))
                self.assertEqual(second.workbench._job_row(job)["state"], "cancelled")
        finally:
            held.set()
            if second:
                second.stop()
            first.stop()

    def test_an_expired_quote_never_overwrites_a_yes(self):
        workbench, query = self.d.workbench, self.d.workbench.db.query
        job = self.c.submit("selftest.spend", {"price": 0.0})
        with self.assertRaises(ApprovalRequired) as raised:
            job.result(timeout=60)
        quote, seen = raised.exception.quote["id"], []

        def approved_meanwhile(sql, params=()):
            if "q.expires < ?" not in sql or seen:
                return query(sql, params)
            rows = [row for row in query(sql, (time.time() + 3600,)) if row["id"] == quote]
            seen.append(len(rows))
            workbench.approve(job.id, quote)
            return rows
        with mock.patch.object(workbench.db, "query", approved_meanwhile):
            self._until(lambda: seen, 30)
            self._until(lambda: workbench._job_row(job.id)["state"] in ("settled", "cancelled"), 30)
        self.assertEqual(seen, [1])
        self.assertEqual(job.refresh().outcome, "ok")
        self.assertEqual(workbench.db.one("SELECT status FROM quote WHERE id = ?", (quote,))["status"], "approved")

    def test_a_result_reported_before_a_cancel_cut_the_worker_short_is_kept(self):
        workbench = self.d.workbench
        for outcome, state in (("ok", "settled"), ("environment", "cancelled")):
            done = json.dumps({"kind": "done", "ts": 0, "outcome": outcome, "summary": "done", "data": {}})

            def cut_short(spec, done=done):
                workbench.cancel(spec["job"])
                return subprocess.Popen([sys.executable, "-c", f"print({done!r}); raise SystemExit(1)"], text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with mock.patch.object(workbench, "_spawn", cut_short):
                result = self.c.submit("selftest.echo", {"text": "short"}, fresh=True).result(timeout=60)
            self.assertEqual(result.state, state)

    def test_a_job_cancelled_as_it_was_digested_is_not_started_again(self):
        workbench, run, finish = self.d.workbench, self.d.workbench._run_job, self.d.workbench._finish
        runs = []

        def slowly(*args, **kwargs):
            time.sleep(1.5)  # the row still says queued: the dispatcher looks at it several times
            return finish(*args, **kwargs)

        def cancelled(*args, **kwargs):
            workbench.cancel(args[3])
            return {}
        with mock.patch.object(workbench, "_run_job", lambda job, *a: runs.append(job) or run(job, *a)), \
                mock.patch.object(workbench, "_inputs", cancelled), mock.patch.object(workbench, "_finish", slowly):
            job = self.c.submit("selftest.echo", {"text": "once"}, fresh=True)
            other = threading.Timer(0.3, lambda: [self._wake() for _ in range(10)])
            other.start()
            self.assertEqual(job.result(timeout=60).state, "cancelled")
            other.join()
            self._until(lambda: job.id not in workbench.running)
        self.assertEqual(runs, [job.id])

    def _wake(self):
        with self.d.workbench.cond:
            self.d.workbench.cond.notify_all()
        time.sleep(0.05)

    def test_a_job_whose_result_cannot_be_stored_still_ends(self):
        workbench, store = self.d.workbench, self.d.workbench._store
        failed = []

        def full(job, artifacts, out_requested):
            if artifacts:
                failed.append(job)
                raise OSError(28, "No space left on device")
            return store(job, artifacts, out_requested)
        with mock.patch.object(workbench, "_store", full):
            job = self.c.submit("selftest.echo", {"text": "full"}, fresh=True)
            self._until(lambda: workbench._job_row(job.id)["state"] in ("settled", "cancelled"), 30)
        result = job.refresh()
        self.assertEqual((result.state, result.outcome), ("settled", "environment"))
        self.assertIn("could not be stored", result.summary)
        self.assertIn("ended ok", result.summary)
        self.assertEqual(failed, [job.id])
        self._until(lambda: job.id not in workbench.running, 10)

    def test_a_job_ends_once_its_result_can_be_stored_again(self):
        workbench, finish = self.d.workbench, self.d.workbench._finish
        tries = []

        def full(*args, **kwargs):
            tries.append(args[0])
            if len(tries) < 4:
                raise sqlite3.OperationalError("database or disk is full")
            return finish(*args, **kwargs)
        with mock.patch.object(workbench, "_finish", full), mock.patch.object(service, "END_RETRY", 0.05):
            job = self.c.submit("selftest.echo", {"text": "full for a while"}, fresh=True)
            self._until(lambda: workbench._job_row(job.id)["state"] in ("settled", "cancelled"), 30)
        result = job.refresh()
        self.assertEqual((result.state, result.outcome), ("settled", "environment"))
        self.assertIn("disk is full", result.summary)
        self.assertEqual(tries, [job.id] * 4)

    def test_a_loop_of_the_daemon_outlives_a_pass_that_fails(self):
        workbench = self.d.workbench
        for name, part in (("dispatch", "_snapshot"), ("quotes", "expire_activities")):
            with self.subTest(name):
                calls, real = [], getattr(workbench, part)

                def full(*args, calls=calls, real=real):
                    calls.append(1)
                    if len(calls) < 3:
                        raise sqlite3.OperationalError("database or disk is full")
                    return real(*args)
                with mock.patch.object(workbench, part, full), mock.patch.object(scheduler, "PASS_RETRY", 0.05):
                    self._until(lambda calls=calls: len(calls) >= 3, 30)
                self.assertTrue(next(t for t in workbench.threads if t.name == name).is_alive())
        self.assertEqual(self.c.submit("selftest.echo", {"text": "after"}, fresh=True).result(timeout=60).outcome, "ok")

    def test_a_job_that_gets_no_thread_stays_queued(self):
        start, refused = threading.Thread.start, []

        def none(thread):
            if thread.name.startswith("job-") and not refused:
                refused.append(thread.name)
                raise RuntimeError("can't start new thread")
            return start(thread)
        with mock.patch.object(threading.Thread, "start", none), mock.patch.object(scheduler, "PASS_RETRY", 0.05):
            result = self.c.submit("selftest.echo", {"text": "later"}, fresh=True).result(timeout=60)
        self.assertEqual((result.outcome, refused), ("ok", [f"job-{result.job}"]))

    def test_a_quote_that_fails_settles_its_job_once_it_can_be_stored(self):
        workbench, settle = self.d.workbench, self.d.workbench._settle
        tries = []

        def full(job, *args, **kwargs):
            tries.append(job)
            if len(tries) < 3:
                raise sqlite3.OperationalError("database or disk is full")
            return settle(job, *args, **kwargs)
        with mock.patch.object(workbench, "_settle", full), mock.patch.object(service, "END_RETRY", 0.05), \
                mock.patch.object(workbench, "_store_quote", side_effect=sqlite3.OperationalError("full")):
            job = self.c.submit("selftest.spend", {"price": 0.0, "raise_to": 0.5})
            self._until(lambda: workbench._job_row(job.id)["state"] == "settled", 30)
        self.assertEqual((job.refresh().outcome, tries), ("environment", [job.id] * 3))

    def test_a_worker_past_its_time_is_killed_when_its_cancel_cannot_be_stored(self):
        workbench = self.d.workbench
        command = workbench.lookup("selftest.sleep").command
        with mock.patch.object(command, "timeout", 1), mock.patch.object(command, "cancel_grace", 1), \
                mock.patch.object(workbench, "_mark_cancel"):  # its worker never hears of it
            add_event = workbench.add_event

            def full(job, kind, data, *args):
                if data.get("msg") == "cancel requested":
                    raise sqlite3.OperationalError("database or disk is full")
                return add_event(job, kind, data, *args)
            with mock.patch.object(workbench, "add_event", full):
                job = self.c.submit("selftest.sleep", {"seconds": "60s"}, fresh=True)
                self._until(lambda: workbench._job_row(job.id)["state"] in ("settled", "cancelled"), 30)
        self.assertEqual(job.refresh().state, "cancelled")

    def test_a_job_the_cache_settled_keeps_its_result(self):
        workbench, execute = self.d.workbench, self.d.workbench.db.execute
        first = self.c.submit("selftest.echo", {"text": "kept"})
        first.result(timeout=60)
        self._until(lambda: first.id not in workbench.running)  # its result is in the cache
        failed = []

        def refuse(sql, params=()):  # what follows once its end is recorded
            if sql.startswith("UPDATE job SET envelope") and not failed:
                failed.append(params[-1])
                raise sqlite3.OperationalError("disk I/O error")
            return execute(sql, params)
        with mock.patch.object(workbench.db, "execute", refuse):
            job = self.c.submit("selftest.echo", {"text": "kept"})
            self._until(lambda: failed and job.id not in workbench.running and job.refresh().state == "settled")
        self.assertEqual(failed, [job.id])
        self.assertEqual(job.refresh().outcome, "ok")

    def test_a_name_that_is_not_utf8_can_be_logged_and_stored(self):
        workbench, absorb = self.d.workbench, self.d.workbench._absorb

        def named(job, entry, event, collected, result):
            if event.get("kind") == "log":
                event["msg"] = "found caf\udce9.txt"
            absorb(job, entry, event, collected, result)
            if "summary" in result:
                result["summary"] = "copied caf\udce9.txt"
        with mock.patch.object(workbench, "_absorb", named):
            job = self.c.submit("selftest.echo", {"text": "named"}, fresh=True)
            result = job.result(timeout=60)
        self.assertEqual((result.outcome, result.summary), ("ok", "copied caf\\udce9.txt"))
        log = (workbench.state / "jobs" / job.id / "job.log").read_text(encoding="utf-8")
        self.assertIn("found caf\\udce9.txt", log)

    def test_a_worker_that_cannot_be_heard_is_stopped_before_its_job_ends(self):
        workbench, absorb = self.d.workbench, self.d.workbench._absorb
        processes = []

        def deaf(job, entry, event, collected, result):
            if event.get("kind") == "progress":
                processes.append(workbench.running[job].process)
                raise sqlite3.OperationalError("disk I/O error")
            return absorb(job, entry, event, collected, result)
        with mock.patch.object(workbench, "_absorb", deaf):
            job = self.c.submit("selftest.sleep", {"seconds": "60s"}, fresh=True)
            self._until(lambda: job.refresh().state == "settled", 45)
        self.assertEqual(job.refresh().outcome, "environment")
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())

    def test_a_child_that_cannot_be_told_of_the_cancel_keeps_no_one_from_ending(self):
        workbench, write = self.d.workbench, Path.write_text
        parent = self.c.submit("selftest.sleep", {"seconds": "4s"}, fresh=True)
        self._until(lambda: parent.refresh().state == "running")
        children = [self.c.submit("selftest.sleep", {"seconds": "30s"}, fresh=True) for _ in range(2)]
        self._until(lambda: all(child.refresh().state == "running" for child in children))
        for child in children:
            workbench.db.execute("UPDATE job SET parent = ? WHERE id = ?", (parent.id, child.id))
        refused = []

        def refuse(path, *args, **kwargs):
            if path.name == "cancel" and path.parent.name == children[0].id:
                refused.append(path)
                raise PermissionError(13, "Permission denied")
            return write(path, *args, **kwargs)
        with mock.patch.object(Path, "write_text", refuse):
            self._until(lambda: parent.refresh().state == "settled", 30)
        self.assertTrue(refused)
        self.assertEqual(parent.refresh().outcome, "ok")
        self.assertEqual(children[1].result(timeout=30).state, "cancelled")
        workbench.cancel(children[0].id)
        self.assertEqual(children[0].result(timeout=30).state, "cancelled")

    def test_a_quote_seen_to_expire_can_still_be_asked_for_again(self):
        workbench = self.d.workbench
        job = self.c.submit("selftest.spend", {"price": 0.0})
        with self.assertRaises(ApprovalRequired) as raised:
            job.result(timeout=60)
        first = raised.exception.quote["id"]
        workbench.db.execute("UPDATE quote SET status = 'expired' WHERE id = ?", (first,))  # as _expiry_loop does
        with self.assertRaises(WbError) as refused:
            job.approve(first)
        self.assertIn("a new quote is being made", str(refused.exception))
        job.refresh()
        with self.assertRaises(ApprovalRequired) as again:
            job.result(timeout=60)
        self.assertNotEqual(again.exception.quote["id"], first)
        job.approve(again.exception.quote["id"])
        self.assertEqual(job.result(timeout=60).outcome, "ok")

    def test_a_new_quote_takes_the_place_of_the_approved_one(self):
        workbench = self.d.workbench
        job = self.c.submit("selftest.spend", {"price": 0.0, "raise_to": 0.5})
        with self.assertRaises(ApprovalRequired) as raised:
            job.result(timeout=60)
        job.approve(raised.exception.quote["id"])
        with self.assertRaises(ApprovalRequired):
            job.result(timeout=60)
        self.assertIsNone(workbench.approved_quote(job.id))
        self.assertEqual([row["status"] for row in workbench.db.query(
            "SELECT status FROM quote WHERE job = ? ORDER BY created", (job.id,))], ["replaced", "open"])
        workbench.cancel(job.id)

    def test_idempotency_key(self):
        a = self.c.submit("selftest.echo", {"text": "idem"}, idempotency_key="same-key-1")
        b = self.c.submit("selftest.echo", {"text": "idem"}, idempotency_key="same-key-1")
        self.assertEqual(a.id, b.id)

    def test_paths_inputs_and_outputs(self):
        source = self.d.data / "input.txt"
        source.write_text("payload", encoding="utf-8")
        out = self.d.out / "copy-01"
        result = self.c.submit("selftest.copy", {"source": str(source)}, out=str(out)).result(timeout=60)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(result["inputs"][0]["host_path"], str(source))
        self.assertTrue((out / "input.txt").exists())
        self.assertEqual(Path(result["outputs"][0]["host_path"]), out / "input.txt")
        refused = self.c.submit("selftest.copy", {"source": str(source)}, out=str(self.d.data / "x")).result(timeout=10)
        self.assertEqual(refused.outcome, "usage")
        outside = self.c.submit("selftest.copy", {"source": str(self.d.root / "token")}).result(timeout=10)
        self.assertEqual(outside.outcome, "usage")

    def test_config_reload_applies_module_config_and_refuses_fixed_changes(self):
        d = self.d

        def reloader():  # as the daemon's: the same folders, with the port the service is serving on
            fresh = resolve(wbconfig.load(d.config_dir, required=True), {m.name: m.config for m in d.modules})
            fresh.core["api"]["port"] = d.port
            return fresh
        d.workbench.reloader = reloader
        module_file = d.config_dir / "modules" / "selftest.toml"
        main_file = d.config_dir / "workbench.toml"
        original = main_file.read_text(encoding="utf-8")
        try:
            module_file.write_text("greeting = 'reloaded'\n", encoding="utf-8")
            self.assertTrue(self.c.reload_config()["reloaded"])
            result = self.c.submit("selftest.echo", {"text": "after a reload"}).result(timeout=60)
            self.assertEqual(result.data.greeting, "reloaded")  # a new job sees the new module config
            main_file.write_text(original.replace('max_wait = "10s"', 'max_wait = "11s"'), encoding="utf-8")
            with self.assertRaises(WbError) as raised:
                self.c.reload_config()
            self.assertIn("core.api", str(raised.exception))  # the API needs a restart; nothing changed
            self.assertIn("needs `wb restart` (it drains running jobs first); nothing was reloaded",
                          str(raised.exception))
            self.assertEqual(d.workbench.settings.core["api"]["max_wait"], 10)
        finally:
            main_file.write_text(original, encoding="utf-8")
            module_file.write_text("greeting = 'hi'\n", encoding="utf-8")
            self.c.reload_config()
            d.workbench.reloader = None

    def test_a_list_of_input_paths_keys_the_cache_by_content(self):
        one, two = self.d.data / "list-one.txt", self.d.data / "list-two.txt"
        one.write_text("a", encoding="utf-8")
        two.write_text("bb", encoding="utf-8")
        params = {"sources": [str(one), str(two)]}
        first = self.c.submit("selftest.sizes", params).result(timeout=60)
        self.assertEqual((first.outcome, first.data.sizes), ("ok", [1, 2]), first.summary)
        self.assertEqual([i.get("index") for i in first["inputs"]], [0, 1])
        again = self.c.submit("selftest.sizes", params).result(timeout=60)
        self.assertTrue(again["cache"]["hit"])
        two.write_text("ccc", encoding="utf-8")  # one file of the list changed: the old result must not be served
        changed = self.c.submit("selftest.sizes", params).result(timeout=60)
        self.assertFalse(changed["cache"]["hit"])
        self.assertEqual(changed.data.sizes, [1, 3])

    def test_an_input_path_that_is_not_there_is_a_usage_refusal(self):
        there = self.d.data / "list-there.txt"
        there.write_text("a", encoding="utf-8")
        gone = self.d.data / "not-there.txt"
        for command, params in (("selftest.sizes", {"sources": [str(there), str(gone)]}),
                                ("selftest.checkout", {"repo": str(gone)})):
            with self.subTest(command=command):
                result = self.c.submit(command, params).result(timeout=60)
                self.assertEqual(result.outcome, "usage", result.summary)  # the request's mistake, not the machine's
                self.assertIn("does not exist", result.summary)
                self.assertIn("not-there.txt", result.summary)
                self.assertNotIn("Error", result.summary)

    def test_a_checkout_input_is_recorded_by_its_head_not_hashed(self):
        import subprocess
        repo = self.d.data / "checkout"
        repo.mkdir()
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "one"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=repo,
                           check=True, capture_output=True)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
        result = self.c.submit("selftest.checkout", {"repo": str(repo)}).result(timeout=60)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(result.data.head, head)
        self.assertEqual(result["inputs"][0]["head"], head)
        self.assertNotIn("sha256", result["inputs"][0])

    def test_an_undigested_input_is_recorded_by_its_path_only(self):
        folder = self.d.data / "inventoried"
        for name in ("a.txt", "b/c.txt"):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b"x")
        result = self.c.submit("selftest.count", {"folder": str(folder)}).result(timeout=60)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(result.data.files, 2)
        self.assertEqual(result["inputs"][0]["digest"], "none")
        self.assertNotIn("sha256", result["inputs"][0])

    def test_chain_calls_through_the_api(self):
        result = self.c.submit("selftest.chain", {"text": "x"}).result(timeout=90)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(result.data.inner_outcome, "ok")
        self.assertEqual(result["children"], [result.data.inner])

    def test_events_stream_and_json(self):
        job = self.c.submit("selftest.echo", {"text": "events", "times": 2})
        kinds = [e["kind"] for e in job.events()]
        self.assertEqual(kinds[0], "state")
        self.assertIn("progress", kinds)
        self.assertIn("measurement", kinds)
        batch = self.c.request("GET", f"/v1/jobs/{job.id}/events?format=json&after=0")
        self.assertTrue(batch["finished"])

    def test_auth_host_check_and_origin(self):
        url = f"http://127.0.0.1:{self.d.port}/v1/health"
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(url, timeout=5)
        self.assertEqual(raised.exception.code, 401)
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.d.token,
                                                       "Host": "evil.example:80"})
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(raised.exception.code, 421)
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.d.token,
                                                       "Origin": "https://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(raised.exception.code, 403)

    def test_logs_minecraft_style(self):
        self.c.submit("selftest.echo", {"text": "log-me"}, fresh=True).result(timeout=60)
        logs = self.d.state / "logs"
        self.assertTrue((logs / "latest.log").exists())
        self.assertTrue((logs / "latest.jsonl").exists())
        self.assertTrue((logs / "modules" / "selftest" / "latest.log").exists())
        lines = self.c.logs(module="selftest", limit=50)
        self.assertTrue(any("echo" in line["msg"] for line in lines))


class InputDigests(unittest.TestCase):
    """A job's input digest never holds it unseen: too large an input is refused before it is read, a long digest
    says how far it is, and a cancel stops it."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon('[core.inputs]\nmax_files = 4\nmax_gb = 0.001\nnotice = "0s"\n').start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def folder(self, name: str, files: int, size: int = 3) -> Path:
        folder = self.d.data / name
        folder.mkdir()
        for index in range(files):
            (folder / f"{index}.bin").write_bytes(b"x" * size)
        return folder

    def test_an_input_past_the_limits_is_refused_before_a_byte_is_read(self):
        from unittest import mock
        from wb_core import module
        with mock.patch.object(module, "sha256_file", side_effect=module.sha256_file) as read:
            many = self.c.submit("selftest.copy", {"source": str(self.folder("many", 5))}).result(timeout=30)
            large = self.c.submit("selftest.copy", {"source": str(self.folder("large", 1, 2 << 20))}).result(timeout=30)
            self.assertEqual(read.call_count, 0)
        for refused in (many, large):
            self.assertEqual((refused.outcome, refused.code), ("usage", 2), refused.summary)
            self.assertIn("too large to digest", refused.summary)
            self.assertIn("[core.inputs] max_files and max_gb", refused.summary)
            self.assertIn('digest = "git"', refused.summary)  # what a checkout's parameter is missing
        self.assertIn("5 files", many.summary)
        within = self.c.submit("selftest.copy", {"source": str(self.folder("within", 4))}).result(timeout=30)
        self.assertNotEqual(within.outcome, "usage", within.summary)  # at the limit, not past it

    def test_a_long_digest_says_how_far_it_is_and_a_cancel_stops_it(self):
        from unittest import mock
        from wb_core import module
        stop = time.time() + 60

        def slow(path, tick=None):  # a read that never ends on its own
            while time.time() < stop:
                time.sleep(0.05)
                if tick:
                    tick(1)
            return "0" * 64
        with mock.patch.object(module, "sha256_file", side_effect=slow):
            job = self.c.submit("selftest.copy", {"source": str(self.folder("slow", 2))})
            waiting = None
            for _ in range(200):
                envelope = job.refresh()
                waiting = (envelope["waiting"] or {}).get("reason")
                if waiting and "read " in waiting:
                    break
                time.sleep(0.05)
            self.assertEqual((envelope.state, envelope["phase"]), ("queued", "preparing"))
            self.assertIn("digesting input source", waiting)
            self.assertIn("in 2 files", waiting)
            self.assertIn(f"wb cancel {job.id} stops it", waiting)
            began = time.time()
            job.cancel()
            result = job.wait(timeout=30)
        self.assertEqual((result.state, result.exit_code), ("cancelled", 4))
        self.assertEqual(result.summary, "cancelled while its inputs were digested")
        self.assertLess(time.time() - began, 10)
        self.assertIsNone(result["waiting"])
        self.assertTrue(self.c.health()["ok"])
        after = self.c.submit("selftest.echo", {"text": "next"}).result(timeout=30)  # its reservation was given back
        self.assertEqual(after.outcome, "ok")

    def test_a_checkout_is_read_through_git_and_never_by_its_content(self):
        params = {f"{m.name}.{c.name}.{name}": spec for m in self.d.modules for c in m.commands
                  for name, spec in c.params.items()}
        for name in ("lab.resolve.folder", "lab.run.driver_root", "selftest.checkout.repo"):
            self.assertEqual(params[name].get("digest"), "git", name)


def _started_worker(daemon, job) -> dict:
    """The job's worker once it is recorded. A job reads as running before its worker is started and its PID and
    mark written, so the state alone does not say there is a worker to find yet."""
    for _ in range(100):
        row = daemon.workbench.db.one("SELECT worker_pid, worker_mark FROM job WHERE id = ?", (job.id,))
        if row["worker_mark"]:
            return row
        time.sleep(0.1)
    return row


class CancelWindows(unittest.TestCase):
    """A cancel that arrives in the moments between two states of a job: each test holds the service at one of them,
    cancels there, and lets it go on."""

    GRACE = 30  # a command's cancel_grace unless its manifest sets one: a lost cancel ends only after it

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.c, cls.w = cls.d.client, cls.d.workbench

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def cancelled(self, job, within=GRACE / 2, requests=1) -> dict:
        began = time.monotonic()
        result = job.wait(timeout=self.GRACE + 30)
        self.assertEqual((result.state, result.exit_code), ("cancelled", 4), result.summary)
        self.assertLess(time.monotonic() - began, within, "the cancel was lost, and the grace ended the job")
        kinds = [(e["kind"], e["data"]) for e in self.w.events(job.id)]
        self.assertEqual(sum(data.get("msg") == "cancel requested" and data.get("level") == "WARNING"
                             for kind, data in kinds if kind == "log"), requests)
        ends = [data["state"] for kind, data in kinds if kind == "state" and data["state"] in
                ("settled", "cancelled", "interrupted")]
        self.assertEqual(ends, ["cancelled"])
        with self.w.cond:  # it gives up its place once its end is recorded
            self.assertTrue(self.w.cond.wait_for(lambda: job.id not in self.w.running, 10), "it kept its place")
        return result

    def at(self, name, job_of, before=False, times=1):
        """Cancels the job each time the service's method ``name`` has run (``before``: is about to)."""
        from unittest import mock
        real, seen = getattr(self.w, name), []

        def held(*args, **kwargs):
            job = job_of(args)
            if before:
                seen.extend(self.w.cancel(job)["state"] for _ in range(times))
            answer = real(*args, **kwargs)
            if not before:
                seen.extend(self.w.cancel(job)["state"] for _ in range(times))
            return answer
        return mock.patch.object(self.w, name, held), seen

    def test_as_the_worker_is_started_but_not_yet_known_to_the_job(self):
        patch, seen = self.at("_spawn", lambda args: args[0]["job"])
        with patch:
            job = self.c.submit("selftest.sleep", {"seconds": "90s"})
            self.cancelled(job, requests=2)  # the service's own line, and the worker's when it reads the request
        self.assertEqual(seen, ["running"])

    def test_a_second_cancel_in_that_window_adds_nothing(self):
        patch, _ = self.at("_spawn", lambda args: args[0]["job"], times=3)
        with patch:
            self.cancelled(self.c.submit("selftest.sleep", {"seconds": "90s"}), requests=2)

    def test_before_the_worker_is_started_starts_none(self):
        from unittest import mock
        patch, _ = self.at("_spec", lambda args: args[0])
        with patch, mock.patch.object(self.w, "_spawn", side_effect=AssertionError("a worker was started")):
            result = self.cancelled(self.c.submit("selftest.sleep", {"seconds": "90s"}))
        self.assertEqual(result.summary, "cancelled before its worker started")

    def test_as_the_result_is_recorded_leaves_the_result(self):
        patch, _ = self.at("_finish", lambda args: args[0], before=True)
        with patch:
            result = self.c.submit("selftest.echo", {"text": "ended"}, fresh=True).result(timeout=60)
        self.assertEqual((result.state, result.outcome), ("settled", "ok"))

    def test_a_job_seen_to_have_ended_has_the_event_that_says_so(self):
        from unittest import mock
        real, seen = self.w.add_event, {}

        def slow(job, kind, data, ts=None):  # what another thread reads as the last event is about to be written
            if kind == "state" and data["state"] in ("settled", "cancelled"):
                reader = threading.Thread(target=lambda: seen.update({job: self.w.db.one(
                    "SELECT state FROM job WHERE id = ?", (job,))["state"]}))
                reader.start()
                reader.join()
            return real(job, kind, data, ts)
        with mock.patch.object(self.w, "add_event", slow):
            ended = self.c.submit("selftest.echo", {"text": "seen"}, fresh=True)
            ended.result(timeout=60)
            quoted = self.c.submit("selftest.spend", {"price": 0.0})
            self.assertEqual(quoted.wait(timeout=60).state, "awaiting_approval")
            quoted.cancel()
        self.assertEqual((seen[ended.id], seen[quoted.id]), ("running", "awaiting_approval"))

    def test_while_its_quote_is_made_or_stored_asks_for_no_approval(self):
        for before in (True, False):
            patch, _ = self.at("_store_quote", lambda args: args[0], before=before)
            with self.subTest(before=before), patch:
                job = self.c.submit("selftest.spend", {"price": 0.0})
                self.cancelled(job, requests=0)
                while job.id in self.w.quoting:
                    time.sleep(0.02)
                self.assertEqual(job.refresh().state, "cancelled")
                self.assertIsNone(self.w.db.one("SELECT id FROM quote WHERE job = ? AND status = 'open'", (job.id,)))

    def test_as_it_is_approved_is_never_run(self):
        from unittest import mock
        from wb_core.service import Conflict
        job = self.c.submit("selftest.spend", {"price": 0.0})
        with self.assertRaises(ApprovalRequired) as raised:
            job.result(timeout=60)
        read = self.w._job_row

        def cancelled_since(name):  # approve reads the job, and it is cancelled before the yes is written
            row = read(name)
            patch.stop()
            self.w.cancel(name)
            return row
        patch = mock.patch.object(self.w, "_job_row", cancelled_since)
        patch.start()
        with self.assertRaises(Conflict):
            self.w.approve(job.id, raised.exception.quote["id"])
        job.refresh()
        self.cancelled(job, requests=0)
        self.assertIsNone(self.w.db.one("SELECT job FROM approval WHERE job = ?", (job.id,)))


class Restart(unittest.TestCase):
    def test_running_job_is_interrupted_by_restart(self):
        first = Daemon().start()
        job = first.client.submit("selftest.sleep", {"seconds": "60s"})
        pid = _started_worker(first, job)["worker_pid"]
        # Simulate a crash: the dead daemon's threads may no longer write anything.
        first.workbench._finish = lambda *a, **k: None
        first.workbench.add_event = lambda *a, **k: 0
        first.workbench.stopping.set()
        first.server.shutdown()
        first.server.server_close()
        first.hub.close()
        from wb_core.service import process_mark
        self.assertIsNotNone(process_mark(pid))  # the worker outlived its daemon: the restart is what ends it
        second = Daemon(root=first.root).start()
        try:
            env = second.client.job(job.id).refresh()
            self.assertEqual(env.state, "interrupted")
            self.assertEqual(env.exit_code, 4)
            for _ in range(100):
                if process_mark(pid) is None:
                    break
                time.sleep(0.1)
            self.assertIsNone(process_mark(pid), "the job's own worker is killed")
            done = second.client.submit("selftest.echo", {"text": "after"}).result(timeout=60)
            self.assertEqual(done.outcome, "ok")
        finally:
            second.stop()

    def test_a_restart_leaves_no_job_waiting_for_what_will_not_come(self):
        first = Daemon()  # not started: nothing takes the jobs, so each stays as a daemon that died left it
        workbench, second = first.workbench, None
        with mock.patch.object(workbench, "_start_quote"):  # it died as each quote was made
            unquoted = workbench.submit("selftest.spend", {"price": 0.0})["job"]
            requoted = workbench.submit("selftest.spend", {"price": 0.0})["job"]
            marked = workbench.submit("selftest.spend", {"price": 0.0})["job"]
        now = time.time()
        for job, status in ((requoted, "replaced"), (marked, "open")):
            workbench.db.execute("INSERT INTO quote VALUES (?, ?, ?, ?, ?, ?)",
                                 (f"q_{status}", job, now, now + 30, json.dumps({"quote": {}, "prompt": {}}), status))
        workbench.db.execute("INSERT INTO approval VALUES (?, 'q_replaced', 'direct', ?)", (requoted, now))
        workbench.db.execute("UPDATE job SET state = 'awaiting_approval' WHERE id = ?", (marked,))
        folder = workbench.state / "jobs" / marked
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cancel").write_text("cancel", encoding="ascii")
        submitted = workbench.submit("selftest.echo", {"text": "cut short"}, idempotency_key="again")["job"]
        workbench.db.execute("UPDATE job SET state = 'new' WHERE id = ?", (submitted,))
        family = [workbench.submit("selftest.sleep", {"seconds": "60s"})["job"]]
        for _ in range(3):
            family.append(workbench.submit("selftest.sleep", {"seconds": "60s"}, parent=family[-1])["job"])
        workbench.db.execute("UPDATE job SET state = 'running' WHERE id = ?", (family[0],))
        first.stop(keep=True)
        try:
            second = Daemon(root=first.root).start()
            states = {job: second.workbench._job_row(job)["state"] for job in (marked, submitted, *family)}
            self.assertEqual(states, {marked: "cancelled", submitted: "interrupted", family[0]: "interrupted",
                                      **{job: "cancelled" for job in family[1:]}})
            for job in (unquoted, requoted):
                envelope = second.workbench.wait(job, 60)
                self.assertEqual(envelope["state"], "awaiting_approval")
            retried = second.workbench.submit("selftest.echo", {"text": "cut short"}, idempotency_key="again")
            self.assertNotEqual(retried["job"], submitted)
            self.assertEqual(second.client.job(retried["job"]).result(timeout=60).outcome, "ok")
        finally:
            if second:
                second.stop()
            shutil.rmtree(first.root, ignore_errors=True)

    def test_a_yes_is_recorded_whole_or_not_at_all(self):
        daemon = Daemon()  # not started: nothing takes the job
        workbench = daemon.workbench
        try:
            with mock.patch.object(workbench, "_start_quote"):
                job = workbench.submit("selftest.spend", {"price": 0.0})["job"]
            now = time.time()
            workbench.db.execute("INSERT INTO quote VALUES ('q_half', ?, ?, ?, ?, 'open')",
                                 (job, now, now + 30, json.dumps({"quote": {}, "prompt": {}})))
            workbench.db.execute("UPDATE job SET state = 'awaiting_approval' WHERE id = ?", (job,))
            with mock.patch.object(workbench, "_set_state", side_effect=OSError("no space left")), \
                    self.assertRaises(OSError):
                workbench.approve(job, "q_half", "direct")
            self.assertEqual(workbench.db.one("SELECT status FROM quote WHERE id = 'q_half'")["status"], "open")
            self.assertIsNone(workbench.db.one("SELECT * FROM approval WHERE job = ?", (job,)))
            self.assertEqual(workbench.approve(job, "q_half", "direct")["state"], "queued")
        finally:
            daemon.stop()

    def test_a_restart_takes_up_a_yes_and_quotes_nothing_that_is_not_active(self):
        first = Daemon()  # not started: nothing takes the jobs
        workbench, second = first.workbench, None
        with mock.patch.object(workbench, "_start_quote"):
            approved = workbench.submit("selftest.spend", {"price": 0.0})["job"]
            unquoted = workbench.submit("selftest.spend", {"price": 0.0})["job"]
        now = time.time()
        workbench.db.execute("INSERT INTO quote VALUES ('q_yes', ?, ?, ?, ?, 'approved')",
                             (approved, now, now + 30, json.dumps({"quote": {}, "prompt": {}})))
        workbench.db.execute("INSERT INTO approval VALUES (?, 'q_yes', 'direct', ?)", (approved, now))
        workbench.db.execute("UPDATE job SET state = 'awaiting_approval' WHERE id = ?", (approved,))
        first.stop(keep=True)
        try:
            second = Daemon(root=first.root)
            entry = second.workbench.lookup("selftest.spend")
            with mock.patch.object(entry.activation, "active", False), \
                    mock.patch.object(second.workbench, "_start_quote") as quoted:
                second.workbench.recover()
            quoted.assert_not_called()
            self.assertEqual(second.workbench._job_row(approved)["state"], "queued")
            row = second.workbench._job_row(unquoted)
            self.assertEqual((row["state"], row["outcome"]), ("settled", "environment"))
            self.assertIn("is not active", row["summary"])
        finally:
            if second:
                second.stop()
            shutil.rmtree(first.root, ignore_errors=True)

    def test_a_restart_never_kills_a_process_that_now_has_the_workers_pid(self):
        """After a restart the old worker's PID may be another process's (a new container's PID space; Windows reuses
        PIDs within seconds): recovery leaves that process alone, and kills only what is still the job's worker."""
        import subprocess
        first = Daemon().start()
        job = first.client.submit("selftest.sleep", {"seconds": "60s"})
        worker = _started_worker(first, job)
        self.assertTrue(worker["worker_mark"])
        first.stop(keep=True)
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            # The dead daemon's record, now naming a PID that a process of someone else's holds.
            first.workbench.db.execute("UPDATE job SET state = 'running', worker_pid = ? WHERE id = ?",
                                       (bystander.pid, job.id))
            first.workbench.db.close()
            second = Daemon(root=first.root)
            try:
                second.workbench.recover()
                self.assertEqual(second.workbench.db.one("SELECT state FROM job WHERE id = ?", (job.id,))["state"],
                                 "interrupted")
                time.sleep(0.5)
                self.assertIsNone(bystander.poll(), "a process that only shares the PID was killed")
            finally:
                second.stop()
        finally:
            bystander.kill()
            bystander.wait()


class RestartHost(unittest.TestCase):
    def test_a_restart_cancels_the_host_run_of_a_job_it_interrupts(self):
        class Host:
            cancelled: list = []

            def cancel(self, run, timeout=30):
                self.cancelled.append(run)
                return {}

            def health(self):
                return {"ok": True}

        host = Host()
        d = Daemon(host_client=host).start()
        try:
            job = d.client.submit("selftest.echo", {"text": "on the host"}).result(timeout=60)
            d.workbench.db.execute("UPDATE job SET state = 'running', worker_mark = ? WHERE id = ?",
                                   ("host:r_left", job.job))
            d.workbench.recover()  # returns before the runner answers: the cancel goes on once the daemon serves
            d.workbench.cancelling.join(10)
            self.assertEqual(host.cancelled, ["r_left"])
            self.assertEqual(d.client.job(job.job).refresh().state, "interrupted")
        finally:
            d.stop()


class LostHost(unittest.TestCase):
    def test_a_cancelled_job_whose_host_goes_away_is_cancelled(self):
        class Host:
            def __init__(self):
                self.workbench = None
                self.starts = True

            def start(self, command, request):
                self.workbench.cancel(request["job"])
                if not self.starts:
                    raise OSError("connection refused")
                return "r_lost"

            def events(self, run, after, wait=20):
                raise OSError("connection refused")

            def cancel(self, run, timeout=30):
                raise OSError("connection refused")

            def health(self):
                return {"ok": True}
        host = Host()
        d = Daemon(host_client=host)
        host.workbench = d.workbench
        d.workbench.settings.core["host"].update(enabled=True, heartbeat_timeout=1)
        d.start()
        try:
            for host.starts in (True, False):
                job = d.workbench.submit("selftest.host-sleep", {"seconds": "5s"})["job"]
                end = time.time() + 60
                while d.workbench._job_row(job)["state"] not in ("settled", "cancelled") and time.time() < end:
                    time.sleep(0.1)
                row = d.workbench._job_row(job)
                self.assertEqual(row["state"], "cancelled", row["summary"])
                self.assertIn("connection refused", row["summary"])
        finally:
            d.stop()


class TransactionLock(unittest.TestCase):
    def test_a_transaction_that_cannot_begin_gives_the_lock_back(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Database(Path(folder) / "wb.sqlite")
            other = sqlite3.connect(database.path, isolation_level=None)
            try:
                database.connect().execute("PRAGMA busy_timeout=50")
                other.execute("BEGIN IMMEDIATE")
                with self.assertRaises(sqlite3.OperationalError), database.transaction():
                    self.fail("it began while another connection wrote")
                other.execute("ROLLBACK")
                wrote = threading.Thread(target=database.execute, daemon=True,
                                         args=("INSERT INTO meta VALUES ('after', 'yes')",))
                wrote.start()
                wrote.join(10)
                self.assertFalse(wrote.is_alive(), "the write lock was kept")
            finally:
                other.close()
                database.close()

    def test_one_inside_another_is_part_of_it(self):
        def write(key):
            with database.transaction():
                database.execute("INSERT INTO meta VALUES (?, 'yes')", (key,))

        def written():
            return {row["key"] for row in database.query("SELECT key FROM meta WHERE value = 'yes'")}
        with tempfile.TemporaryDirectory() as folder:
            database = Database(Path(folder) / "wb.sqlite")
            try:
                with self.assertRaises(OSError), database.transaction():
                    write("undone")
                    raise OSError("no space left")
                self.assertEqual(written(), set())
                with database.transaction():
                    write("first")
                    write("second")
                self.assertEqual(written(), {"first", "second"})
                write("alone")
                self.assertEqual(written(), {"first", "second", "alone"})
            finally:
                database.close()

    def test_a_commit_that_fails_leaves_nothing_open(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Database(Path(folder) / "wb.sqlite")
            try:
                database.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
                database.execute("CREATE TABLE child (parent INTEGER REFERENCES parent (id) "
                                 "DEFERRABLE INITIALLY DEFERRED)")
                with self.assertRaises(sqlite3.IntegrityError), database.transaction() as connection:
                    connection.execute("INSERT INTO child VALUES (1)")  # refused as it is committed
                self.assertFalse(database.connect().in_transaction)
                with database.transaction() as connection:
                    connection.execute("INSERT INTO parent VALUES (1)")
                self.assertEqual(len(database.query("SELECT * FROM parent")), 1)
            finally:
                database.close()


class Backup(unittest.TestCase):
    def test_a_restored_backup_opens_with_queued_jobs_still_queued(self):
        """wb backup's online copy, taken while one job runs and two wait, restored as another daemon's state: the
        running job is interrupted, as any restart leaves it, and the waiting ones are still queued and then run."""
        import shutil
        import subprocess
        from wb import backup
        restore = Path(tempfile.mkdtemp(prefix="wb-restore-"))
        copy = restore / "state" / "db" / "wb.sqlite"
        copy.parent.mkdir(parents=True)
        first = Daemon().start()
        try:
            running = first.client.submit("selftest.sleep", {"seconds": "60s"})
            for _ in range(100):
                if running.refresh().state == "running":
                    break
                time.sleep(0.1)
            first.client.request("POST", "/v1/drain", {"on": True})  # what keeps them queued: a deploy's drain
            queued = [first.client.submit("selftest.echo", {"text": f"kept {n}"}) for n in range(2)]
            for job in queued:
                for _ in range(100):
                    if (job.refresh().get("waiting") or {}).get("reason", "").startswith("draining"):
                        break
                    time.sleep(0.1)
            source = first.workbench.state / "db" / "wb.sqlite"
            subprocess.run([sys.executable, "-c", backup.snapshot_script(source.as_posix(), copy.as_posix())],
                           check=True, capture_output=True)
        finally:
            first.stop()
        try:
            counts = backup._counts(copy)  # what the backup's manifest records
            self.assertEqual((counts["jobs"].get("queued"), counts["jobs"].get("running"), counts["check"]),
                             (2, 1, "ok"))
            second = Daemon(state=restore / "state")
            try:
                second.workbench.recover()
                states = {row["id"]: row["state"] for row in second.workbench.db.query("SELECT id, state FROM job")}
                self.assertEqual([states[job.id] for job in queued], ["queued", "queued"])
                self.assertEqual(states[running.id], "interrupted")
                second.start()
                for job in queued:
                    self.assertEqual(second.client.job(job.id).result(timeout=60).outcome, "ok")
            finally:
                second.stop()
        finally:
            shutil.rmtree(restore, ignore_errors=True)


class Parking(unittest.TestCase):
    """A machine parks the modules it does not run ([core.modules] park): their manifests and config are still read,
    but their commands are inactive and say why, their startup hooks and schedules do not run, and a module that
    requires a parked one is inactive with it."""

    PARK = "park = ['jar', 'vast', 'not-a-module']"

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon(f"[core.modules]\n{cls.PARK}\n",
                       files={"schedules.toml": "[market]\ncommand = 'vast.market'\nevery = '1m'\n"}).start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_a_parked_modules_commands_are_inactive_and_say_why(self):
        commands = {c["name"]: c for c in self.c.commands(all=True)}
        audit = commands["jar.audit"]
        self.assertFalse(audit["active"])
        self.assertEqual((audit["reasons"][0]["kind"], audit["reasons"][0]["name"]), ("parked", "jar"))
        self.assertIn("[core.modules] park", audit["reasons"][0]["fix"])
        proof = commands["mixin.remap-proof"]  # requires the jar module, which is parked
        self.assertFalse(proof["active"])
        self.assertIn("module", [r["kind"] for r in proof["reasons"]])
        self.assertTrue(commands["selftest.echo"]["active"])
        refused = self.c.submit("jar.audit", {"argv": ["--help"]}).result(timeout=30)
        self.assertEqual(refused.outcome, "environment")
        self.assertEqual(refused["reasons"][0]["kind"], "parked")

    def test_a_parked_modules_startup_hook_does_not_run(self):
        self.assertNotIn("vast", self.d.workbench.hooks)
        plain = Daemon().start()
        try:
            self.assertIn("vast", plain.workbench.hooks)  # the hook the parked machine passed over
        finally:
            plain.stop()

    def test_a_schedule_for_a_parked_module_is_not_run(self):
        time.sleep(8)  # the first round is due 5 s after start, and the loop looks every 2 s
        ran = self.d.workbench.db.one("SELECT count(*) AS n FROM job WHERE command = 'vast.market'")["n"]
        self.assertEqual(ran, 0)

    def test_a_name_this_release_lacks_is_a_warning(self):
        said = [w for w in self.d.settings.warnings if "not-a-module" in w]
        self.assertEqual(len(said), 1, self.d.settings.warnings)
        self.assertIn("passed over", said[0])

    def test_a_change_to_parking_needs_a_restart(self):
        d = self.d

        def reloader():
            fresh = resolve(wbconfig.load(d.config_dir, required=True), {m.name: m.config for m in d.modules})
            fresh.core["api"]["port"] = d.port
            return fresh
        d.workbench.reloader = reloader
        main_file = d.config_dir / "workbench.toml"
        original = main_file.read_text(encoding="utf-8")
        try:
            main_file.write_text(original.replace(self.PARK, "park = ['jar']"), encoding="utf-8")
            with self.assertRaises(WbError) as raised:
                self.c.reload_config()
            self.assertIn("core.modules", str(raised.exception))
            self.assertIn("vast", d.workbench.settings.parked)  # nothing changed
        finally:
            main_file.write_text(original, encoding="utf-8")
            d.workbench.reloader = None


class Activities(unittest.TestCase):
    """Host-side work that is no job (a verb's keeper v_..., a play p_...): registered under the client's id, known by
    its heartbeat, ended by its client, lost when it stops beating, and never read as a job."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_migration_9_makes_the_activity_table_with_every_column(self):
        db = self.d.workbench.db
        self.assertIsNotNone(db.one("SELECT 1 FROM schema_migration WHERE module = 'core' AND version = 9"))
        columns = [row["name"] for row in db.query("PRAGMA table_info(activity)")]
        self.assertEqual(columns, ["id", "kind", "caller", "words", "cwd", "host", "pid", "pid_started", "state",
                                   "code", "why", "quiet", "granted", "overlapped", "gpu", "note", "session",
                                   "output", "started", "beat", "ended"])

    def test_open_beat_end_and_read(self):
        running = self.c.health()["activities"]
        opened = self.c.open_activity("v_open1", caller="flow/p1", words=["check", "--quiet"], cwd="/w/p",
                                      host="a-host", pid=4242, pid_started="123.4", quiet=True, gpu=True,
                                      output="/tmp/verbs/v_open1/output")
        self.assertEqual((opened["id"], opened["kind"], opened["state"]), ("v_open1", "verb", "running"))
        self.assertEqual((opened["words"], opened["quiet"], opened["gpu"], opened["overlapped"]),
                         (["check", "--quiet"], True, True, []))
        self.assertTrue(opened["started"].endswith("Z"))
        with self.assertRaises(WbError) as again:
            self.c.open_activity("v_open1")
        self.assertEqual(again.exception.status, 409)
        beat = self.c.beat_activity("v_open1", state="waiting", note="waiting for quiet")
        self.assertEqual((beat["state"], beat["note"]), ("waiting", "waiting for quiet"))
        self.assertEqual(self.c.beat_activity("v_open1")["state"], "waiting")  # a bare beat keeps the state
        self.assertEqual(self.c.health()["activities"], running)  # health counts the running ones
        self.c.beat_activity("v_open1", state="running")
        self.assertEqual(self.c.health()["activities"], running + 1)
        ended = self.c.end_activity("v_open1", code=1, why="a finding")
        self.assertEqual((ended["state"], ended["code"], ended["why"]), ("ended", 1, "a finding"))
        self.assertTrue(ended["ended"])
        self.assertEqual(self.c.end_activity("v_open1", code=0)["code"], 1)  # said again: nothing changes
        with self.assertRaises(WbError) as late:
            self.c.beat_activity("v_open1")
        self.assertEqual(late.exception.status, 409)
        self.assertEqual(self.c.activity("v_open1")["state"], "ended")
        with self.assertRaises(WbError) as missing:
            self.c.activity("v_nobody")
        self.assertEqual(missing.exception.status, 404)

    def test_a_play_is_listed_by_kind_state_and_caller(self):
        self.c.open_activity("p_list1", caller="someone/else", session="s_1")
        self.c.open_activity("v_list2", caller="someone/else", state="waiting")
        plays = self.c.activities(kind="play", caller="someone/else")
        self.assertEqual([a["id"] for a in plays], ["p_list1"])
        self.assertEqual(plays[0]["session"], "s_1")
        self.assertEqual([a["id"] for a in self.c.activities(state="waiting", caller="someone/else")], ["v_list2"])
        self.c.end_activity("p_list1", state="stopped", why="cancelled")
        self.assertEqual(self.c.activity("p_list1")["state"], "stopped")

    def test_refusals(self):
        for body, status in (({"id": "j_1"}, 400), ({"id": "v_"}, 400), ({"id": "v_x", "kind": "play"}, 400),
                             ({"id": "v_x", "state": "ended"}, 400), ({"id": "v_x", "pid": "12"}, 400),
                             ({"id": "v_x", "words": "check"}, 400), ({"id": "v_x", "colour": "red"}, 400),
                             ({"id": "v_x", "quiet": "false"}, 400)):
            with self.subTest(body=body):
                with self.assertRaises(WbError) as refused:
                    self.c.request("POST", "/v1/activities", body)
                self.assertEqual(refused.exception.status, status)
        self.c.open_activity("v_refuse1")
        for path, body in (("beat", {"state": "ended"}), ("beat", {"pid": 3}), ("end", {"state": "lost"}),
                           ("end", {"code": "1"})):
            with self.subTest(path=path, body=body):
                with self.assertRaises(WbError) as refused:
                    self.c.request("POST", f"/v1/activities/v_refuse1/{path}", body)
                self.assertEqual(refused.exception.status, 400)
        with self.assertRaises(WbError) as refused:
            self.c.activities(state="gone")
        self.assertEqual(refused.exception.status, 400)

    def test_no_beat_for_a_minute_is_lost_and_a_beat_brings_it_back(self):
        wb = self.d.workbench
        self.c.open_activity("v_quiet1")
        self.c.open_activity("p_quiet2", state="waiting")
        self.c.open_activity("v_fresh3")
        self.c.end_activity(self.c.open_activity("v_done4")["id"])
        old = time.time() - 61
        wb.db.execute("UPDATE activity SET beat = ? WHERE id IN ('v_quiet1', 'p_quiet2', 'v_done4')", (old,))
        self.assertEqual(sorted(wb.expire_activities()), ["p_quiet2", "v_quiet1"])
        lost = self.c.activity("v_quiet1")
        self.assertEqual((lost["state"], lost["why"]), ("lost", "no beat for 60 s"))
        self.assertEqual(self.c.activity("v_fresh3")["state"], "running")
        self.assertEqual(self.c.activity("v_done4")["state"], "ended")
        self.assertEqual(wb.expire_activities(), [])
        back = self.c.beat_activity("v_quiet1")
        self.assertEqual((back["state"], back["why"]), ("running", None))
        self.assertEqual(self.c.end_activity("p_quiet2", code=0)["state"], "ended")  # a lost one may still end

    def test_an_activity_is_no_job(self):
        self.c.open_activity("v_nojob1")
        self.assertNotIn("v_nojob1", [e["job"] for e in self.c.jobs(limit=1000)])
        self.assertNotIn("v_nojob1", json.dumps(self.d.workbench.gc_list()))


class Listing(unittest.TestCase):
    """Plumbing out of the listings: listed = false hides a command that still runs by name; internal also refuses a
    submit that comes neither from its owner verb nor from a job of its owner command. An unknown name answers with
    the closest names."""

    @classmethod
    def setUpClass(cls):
        import dataclasses
        from harness import REPO
        from wb_core.manifest import discover
        modules = discover([REPO / "modules"])
        selftest = next(m for m in modules if m.name == "selftest")
        owners = {"echo": "selftest.chain", "fail": "land"}  # for this test only: no shipped command is internal
        selftest.commands = [dataclasses.replace(c, internal=owners.get(c.name)) for c in selftest.commands]
        cls.d = Daemon(modules=modules).start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_unlisted_commands_are_left_out_unless_all(self):
        listed = {c["name"] for c in self.c.commands()}
        every = {c["name"]: c for c in self.c.commands(all=True)}
        for name in ("selftest.sleep", "ci.gate", "github.runner"):
            self.assertNotIn(name, listed)
            self.assertIn(name, every)
            self.assertFalse(every[name]["listed"])
        self.assertIn("ci.run", listed)
        self.assertTrue(every["ci.run"]["listed"])
        self.assertIsNone(every["ci.run"]["internal"])
        self.assertEqual(every["selftest.fail"]["internal"], "land")
        self.assertFalse(every["selftest.fail"]["listed"])  # internal implies unlisted
        self.assertFalse(self.c.command("selftest.sleep")["listed"])  # described by name
        ran = self.c.submit("selftest.sleep", {"seconds": "0s"}).result(timeout=60)  # and runnable
        self.assertEqual(ran.outcome, "ok")

    def test_an_internal_command_runs_only_for_its_owner(self):
        with self.assertRaises(WbError) as refused:
            self.c.submit("selftest.fail", {"outcome": "finding"})
        self.assertEqual(refused.exception.status, 400)
        self.assertEqual(str(refused.exception),
                         "selftest.fail is plumbing of wb land and is not run directly; use wb land")
        with self.assertRaises(WbError) as other:
            self.c.submit("selftest.fail", {"outcome": "finding"}, verb="check")
        self.assertEqual(other.exception.status, 400)
        owned = self.c.submit("selftest.fail", {"outcome": "finding"}, verb="land").result(timeout=60)
        self.assertEqual(owned.outcome, "finding")
        with self.assertRaises(WbError) as direct:
            self.c.submit("selftest.echo", {"text": "x"})
        self.assertIn("plumbing of selftest.chain", str(direct.exception))
        chained = self.c.submit("selftest.chain", {"text": "x"}).result(timeout=60)  # a job of its owner command
        self.assertEqual((chained.outcome, chained.data.inner_outcome), ("ok", "ok"), chained.summary)

    def test_an_unknown_command_names_the_closest(self):
        def refusal(name, **headers):
            with self.assertRaises(WbError) as raised:
                self.c.request("POST", "/v1/jobs", {"command": name, "params": {}}, headers)
            self.assertEqual(raised.exception.status, 404)
            return str(raised.exception)
        self.assertEqual(refusal("ci.stats"),
                         "unknown command 'ci.stats'. Did you mean ci.status? (wb ls ci lists the module)")
        self.assertEqual(refusal("ci.stats", **{"X-Wb-Via": "mcp"}),
                         "unknown command 'ci.stats'. Did you mean ci.status? (commands(module=\"ci\") lists the "
                         "module)")
        self.assertIn("Did you mean selftest.sleep? (wb ls --all selftest lists the module)", refusal("selftest.slep"))
        self.assertIn("Did you mean ci.status", refusal("cii.status"))  # a module mistyped: every name is weighed
        self.assertIn("Did you mean runs.stats?", refusal("tools.stat"))  # a former name, said by its current one
        self.assertNotIn("selftest.echo", refusal("selftest.ech"))  # another's plumbing is never offered
        self.assertEqual(refusal("zzzz.qqqq"), "unknown command 'zzzz.qqqq' (wb ls lists every command)")
        self.assertEqual(refusal("ci.zzzzzz"), "unknown command 'ci.zzzzzz' (wb ls ci lists the module)")
        with self.assertRaises(WbError) as described:
            self.c.command("ci.stats")
        self.assertIn("Did you mean ci.status?", str(described.exception))


class OldNames(unittest.TestCase):
    """A primary name files a command (store.verify for ci's store-verify); its <module>.<name> is then only the name
    older job rows carry, still found there, and a submit by it is an unknown name that points at the new one. An
    alias a manifest keeps is a former name that still resolves, said and counted (core migration 10). A retired name
    is an unknown name like any other."""

    @classmethod
    def setUpClass(cls):
        import dataclasses
        from harness import REPO
        from wb_core.manifest import discover
        modules = discover([REPO / "modules"])
        selftest = next(m for m in modules if m.name == "selftest")
        # for this test only: selftest.echo filed as demo.echo, as ci's store-verify is filed as store.verify
        # for a shim period, with demo.say kept as an alias
        selftest.commands = [dataclasses.replace(c, primary="demo.echo", aliases=["demo.say"]) if c.name == "echo"
                             else c for c in selftest.commands]
        cls.d = Daemon(modules=modules).start()
        cls.c = cls.d.client
        cls.wb = cls.d.workbench

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def uses(self) -> dict:
        return {u["name"]: u for u in self.c.shim_uses()}

    def test_migration_10_makes_the_shim_use_table(self):
        db = self.wb.db
        self.assertIsNotNone(db.one("SELECT 1 FROM schema_migration WHERE module = 'core' AND version = 10"))
        columns = [row["name"] for row in db.query("PRAGMA table_info(shim_use)")]
        self.assertEqual(columns, ["name", "caller", "day", "uses", "last", "instead"])

    def test_a_former_name_runs_the_command_under_its_primary_name_says_so_and_is_counted(self):
        every = {c["name"]: c for c in self.c.commands(all=True)}
        self.assertIn("demo.echo", every)
        self.assertNotIn("selftest.echo", every)
        self.assertEqual((every["demo.echo"]["module"], every["demo.echo"]["aliases"]), ("selftest", ["demo.say"]))
        self.assertEqual(self.c.command("demo.say")["name"], "demo.echo")
        before = self.uses().get("demo.say", {}).get("uses", 0)
        old = self.c.submit("demo.say", {"text": "old name"}).result(timeout=60)
        self.assertEqual((old.outcome, old.command), ("ok", "demo.echo"))  # recorded under the primary name
        said = [e["data"]["msg"] for e in self.wb.events(old.job) if e["kind"] == "log"]
        self.assertIn("demo.say is the old name of demo.echo: use demo.echo", said)
        current = self.c.submit("demo.echo", {"text": "new name"}).result(timeout=60)
        self.assertEqual(current.outcome, "ok")
        self.assertFalse([e for e in self.wb.events(current.job) if "old name" in str(e["data"])])
        counted = self.uses()["demo.say"]
        self.assertEqual((counted["uses"], counted["instead"]), (before + 1, "demo.echo"))
        self.assertEqual(counted["last_day"], time.strftime("%Y-%m-%d", time.gmtime()))

    def test_an_older_name_is_refused_with_the_name_it_is_now(self):
        answers = {"selftest.echo": "demo.echo", "ci.store-verify": "store.verify", "ci.store-refill": "store.refill",
                   "ci.store-import": "store.import", "tools.jar-audit": "jar.audit"}  # set.land: internal, not offered
        for name, now in answers.items():
            with self.subTest(name=name), self.assertRaises(WbError) as raised:
                self.c.submit(name, {})
            self.assertEqual(raised.exception.status, 404)
            self.assertTrue(str(raised.exception).startswith(f"unknown command '{name}'. Did you mean {now}"),
                            str(raised.exception))
        self.assertNotIn("selftest.echo", self.uses())  # an unknown name is not counted
        self.assertEqual(self.wb.lookup("selftest.echo").command.full, "demo.echo")  # the rows it is in still are
        self.assertEqual(self.wb.lookup("ci.store-verify").command.full, "store.verify")

    def test_rows_under_an_older_name_are_listed_by_any_name_and_still_run(self):
        self.assertEqual(self.wb.names_of("selftest.echo"), ["demo.echo", "demo.say", "selftest.echo"])
        self.assertEqual(self.wb.names_of("demo.echo"), ["demo.echo", "demo.say", "selftest.echo"])
        self.assertEqual(self.wb.names_of("zz.unknown"), ["zz.unknown"])
        with self.wb.cond:
            self.wb.draining = True  # a root job waits, as one queued before a deploy that renamed its command
        try:
            job = self.c.submit("demo.echo", {"text": "queued before the rename"})
            self.wb.db.execute("UPDATE job SET command = 'selftest.echo' WHERE id = ?", (job.id,))
        finally:
            with self.wb.cond:
                self.wb.draining = False
                self.wb.cond.notify_all()
        self.assertEqual(job.result(timeout=60).outcome, "ok")  # the dispatcher finds it by its former name
        for name in ("demo.echo", "selftest.echo"):
            self.assertIn(job.id, [e.job for e in self.c.jobs(command=name)], name)

    def test_a_retired_name_is_an_unknown_name_with_its_nearest_names_and_is_not_counted(self):
        for name in ("lab.gpu", "ci.hook", "ci.actions", "tools.actions", "lab.queue", "lab.freeze", "lab.thaw"):
            with self.subTest(name=name), self.assertRaises(WbError) as raised:
                self.c.submit(name, {})
            self.assertEqual(raised.exception.status, 404)
            self.assertTrue(str(raised.exception).startswith(f"unknown command '{name}'"), str(raised.exception))
            self.assertNotIn("retired", str(raised.exception))
            self.assertNotIn(name, self.uses())
        with self.assertRaises(WbError) as raised:
            self.c.submit("lab.gpu", {})
        self.assertIn("Did you mean ", str(raised.exception))
        self.assertIn("(wb ls lab lists the module)", str(raised.exception))

    def test_a_clients_old_name_is_counted_by_its_caller_and_a_bad_one_refused(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"WB_CALLER": "flow/p14"}):
            self.assertTrue(self.c.shim_used("wb show", "wb job"))
            self.assertTrue(self.c.shim_used("wb show", "wb job"))
        seen = self.uses()["wb show"]
        self.assertEqual((seen["uses"], seen["last_by"], seen["instead"]), (2, "flow/p14", "wb job"))
        for body in ({"name": ""}, {"name": "x" * 121}, {"name": "caf\u00e9"}, {"name": 3},
                     {"name": "wb show", "instead": 4}):
            with self.subTest(body=body), self.assertRaises(WbError) as raised:
                self.c.request("POST", "/v1/shims", body)
            self.assertEqual(raised.exception.status, 400)

    def test_a_jobs_shim_event_is_counted_against_its_caller(self):
        from wb_core.service import Collected
        job = self.c.submit("demo.echo", {"text": "shim event"}).result(timeout=60)
        self.wb.db.execute("UPDATE job SET caller = 'worker/b' WHERE id = ?", (job.job,))
        self.wb._absorb(job.job, self.wb.lookup("demo.echo"), {"kind": "shim", "name": "ci.run workflow=",
                                                                "instead": "checks=[...]"}, Collected(), {})
        seen = self.uses()["ci.run workflow="]
        self.assertEqual((seen["last_by"], seen["instead"]), ("worker/b", "checks=[...]"))

    def test_old_uses_older_than_the_window_are_left_out(self):
        self.wb.note_shim("tools.pins", "old/caller", "toolchain.pins", ts=time.time() - 40 * 86400)
        self.assertNotIn("tools.pins", {u["name"] for u in self.wb.shim_uses(30)})
        self.assertIn("tools.pins", {u["name"] for u in self.wb.shim_uses(60)})


class ListingFlags(unittest.TestCase):
    def manifest(self, extra: str) -> Path:
        folder = Path(tempfile.mkdtemp(prefix="wb-manifest-"))
        self.addCleanup(__import__("shutil").rmtree, folder, True)
        path = folder / "module.toml"
        path.write_text('[module]\nname = "demo"\nversion = "1"\n[[command]]\nname = "x"\nhandler = "wb_demo:x"\n'
                        + extra, encoding="utf-8")
        return path

    def test_listed_and_internal_are_read_and_checked(self):
        from wb_core.manifest import ManifestError, parse
        plain = parse(self.manifest(""), "wb_demo").commands[0]
        self.assertEqual((plain.listed, plain.internal, plain.shown), (True, None, True))
        hidden = parse(self.manifest("listed = false\n"), "wb_demo").commands[0]
        self.assertEqual((hidden.listed, hidden.shown, hidden.describe()["listed"]), (False, False, False))
        owned = parse(self.manifest('internal = "plan.run"\n'), "wb_demo").commands[0]
        self.assertEqual((owned.internal, owned.shown, owned.describe()["internal"]), ("plan.run", False, "plan.run"))
        for bad in ('listed = "no"\n', "internal = true\n", 'internal = ""\n', 'internal = "a b"\n'):
            with self.subTest(bad=bad), self.assertRaises(ManifestError):
                parse(self.manifest(bad), "wb_demo")

    def test_the_shipped_plumbing_is_unlisted_and_the_landings_is_internal_to_wb_land(self):
        from harness import REPO
        from wb_core.manifest import discover
        commands = {c.full: c for m in discover([REPO / "modules"]) for c in m.commands}
        unlisted = sorted(name for name, c in commands.items() if not c.listed)
        self.assertEqual(unlisted, sorted(["ci.gate", "github.runner"]
                                          + [n for n in commands if n.startswith("selftest.")]))
        self.assertEqual(len([n for n in unlisted if n.startswith("selftest.")]), 16)
        self.assertEqual({name: c.internal for name, c in commands.items() if c.internal},
                         {"set.land": "land", "set.reach": "land", "release.land-copy": "land", "lab.turn": "plan.run"})

    def test_primary_is_read_and_checked(self):
        from wb_core.manifest import ManifestError, parse
        filed = parse(self.manifest('primary = "store.x"\naliases = ["tools.x"]\n'), "wb_demo").commands[0]
        self.assertEqual((filed.full, filed.own, filed.former, filed.recorded),
                         ("store.x", "demo.x", ["tools.x"], ["tools.x", "demo.x"]))  # demo.x: rows carry it alone
        self.assertEqual(filed.describe()["name"], "store.x")
        self.assertEqual(filed.describe()["module"], "demo")
        self.assertEqual(filed.describe()["aliases"], ["tools.x"])
        plain = parse(self.manifest(""), "wb_demo").commands[0]
        self.assertEqual((plain.full, plain.former, plain.recorded), ("demo.x", [], []))
        for bad in ('primary = "x"\n', 'primary = "demo.y"\n', 'primary = 3\n', 'primary = "a b.c"\n',
                    'primary = "store.x"\naliases = ["store.x"]\n'):
            with self.subTest(bad=bad), self.assertRaises(ManifestError):
                parse(self.manifest(bad), "wb_demo")

    def test_the_stores_and_the_sets_commands_are_filed_under_store_and_set(self):
        from harness import REPO
        from wb_core.manifest import discover
        commands = {c.full: c for m in discover([REPO / "modules"]) for c in m.commands}
        filed = {name: c.own for name, c in commands.items() if c.primary}
        self.assertEqual(filed, {"store.verify": "ci.store-verify", "store.refill": "ci.store-refill",
                                 "store.export": "ci.store-export", "store.import": "ci.store-import",
                                 "store.platform": "ci.store-platform", "set.land": "ci.land",
                                 "set.reach": "ci.reach"})
        retired = ("ci.hook", "ci.actions", "lab.gpu", "lab.freeze", "lab.thaw")
        self.assertFalse(set(retired) & set(commands))
        self.assertEqual({a for c in commands.values() for a in c.former}, set())  # 0.1.0 cut every alias


class Connections(unittest.TestCase):
    """The daemon keeps no database connection for a thread that has ended (each request, job and quote has its own)."""

    BOUND = 8  # this thread, the three long-lived loops and a few threads still on their way out

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def settles(self):
        """A thread releases after its answer is sent, so the count is polled."""
        opened = self.d.workbench.db._opened
        deadline = time.monotonic() + 20
        while len(opened) > self.BOUND and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertLessEqual(len(self.d.workbench.db._opened), self.BOUND)

    def test_request_threads_release(self):
        self.c.open_activity("v_conn1")
        for _ in range(50):
            self.c.health()
            self.c.beat_activity("v_conn1")
        self.c.end_activity("v_conn1", code=0)
        self.settles()

    def test_job_and_quote_threads_release(self):
        for number in range(8):
            self.c.submit("selftest.echo", {"text": f"conn-{number}"}).result(timeout=60)
            with self.assertRaises(ApprovalRequired):
                self.c.submit("selftest.spend", {"price": 0.0}).result(timeout=60)
        self.settles()


class Release(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Database(Path(self.folder.name) / "wb.sqlite")
        self.addCleanup(self.db.close)

    def test_release_closes_this_threads_connection_and_use_reopens(self):
        connection = self.db.connect()._connection
        self.db.release()
        self.assertEqual(self.db._opened, [])
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        self.assertEqual(self.db.one("SELECT 1 AS n")["n"], 1)
        self.assertEqual(len(self.db._opened), 1)

    def test_release_with_none_twice_and_around_close(self):
        self.db.release()
        self.db.release()
        other = threading.Thread(target=self.db.release)  # a thread that never connected
        other.start()
        other.join()
        self.db.close()
        self.db.release()
        self.db.connect()
        self.db.release()
        self.db.close()
        self.assertEqual(self.db._opened, [])

    def test_release_leaves_other_threads_connections(self):
        ready, done, seen = threading.Event(), threading.Event(), []

        def hold():
            connection = self.db.connect()._connection
            ready.set()
            done.wait(10)
            seen.append(connection.execute("SELECT 1").fetchone()[0])

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(ready.wait(10))
        self.db.connect()
        self.db.release()
        done.set()
        thread.join(10)
        self.assertEqual(seen, [1])


if __name__ == "__main__":
    unittest.main()
