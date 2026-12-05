"""Platform neutrality: the compose profile per Docker flavour, login start-up on each OS, and directory links."""

import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO  # noqa: E402

from wb import compose, platform  # noqa: E402
from wb import config as wbconfig  # noqa: E402
from wb_host import startup  # noqa: E402


class Compose(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "workbench.toml").write_text("[core.api]\nport = 7377\n", encoding="utf-8")
        self.run = self.folder / "run"
        self.run.mkdir()
        (self.run / "token").write_text("t", encoding="ascii")

    def test_desktop_publishes_on_loopback(self):
        document = compose.generate(wbconfig.load(self.folder), self.run, platform.Profile("windows", "desktop"))
        service = document["services"]["wb"]
        self.assertEqual(service["ports"], ["127.0.0.1:7377:7377"])
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://host.docker.internal:7378")
        self.assertNotIn("network_mode", service)

    def test_missing_secret_is_left_out_with_a_warning(self):
        (self.folder / "secrets.toml").write_text("[vast_api_key]\nhost = 'no/such/file'\n", encoding="utf-8")
        warnings = []
        document = compose.generate(wbconfig.load(self.folder), self.run, platform.Profile("windows", "desktop"),
                                    warnings)
        self.assertNotIn("vast_api_key", document["secrets"])
        self.assertNotIn("vast_api_key", [s["source"] for s in document["services"]["wb"]["secrets"]])
        self.assertIn("vast_api_key", warnings[0])

    def test_the_config_its_layers_and_every_secret_are_mounted_under_the_private_folder(self):
        # Mounted files keep their drive's modes; the entrypoint makes /run/wb Workbench's alone, so a check's steps,
        # which run as a user of their own, reach none of them (image/entrypoint.sh).
        layer = Path(tempfile.mkdtemp())
        secret = self.folder / "vast.key"
        secret.write_text("k", encoding="ascii")
        (self.folder / "workbench.toml").write_text(f"[core.config]\nlayers = ['{layer.as_posix()}']\n[core.api]\nport = 7377\n",
                                                   encoding="utf-8")
        (self.folder / "secrets.toml").write_text(f"[vast_api_key]\nhost = '{secret.as_posix()}'\n", encoding="utf-8")
        (self.run / "host.token").write_text("h", encoding="ascii")
        document = compose.generate(wbconfig.load(self.folder), self.run, platform.Profile("linux", "native"))
        service = document["services"]["wb"]
        self.assertEqual(sorted((s["source"], s["target"]) for s in service["secrets"]),
                         [("vast_api_key", "/run/wb/secrets/vast_api_key"), ("wb_host_token", "/run/wb/secrets/wb_host_token"),
                          ("wb_token", "/run/wb/secrets/wb_token")])
        targets = [v.split(":")[-2] for v in service["volumes"]]
        self.assertIn("/run/wb/config", targets)
        self.assertIn("/run/wb/layers/0", targets)
        self.assertNotIn("/etc/wb", targets)
        environment = service["environment"]
        self.assertEqual((environment["WB_CONFIG"], environment["WB_SECRETS_DIR"], environment["WB_CONFIG_LAYERS"]),
                         ("/run/wb/config", "/run/wb/secrets", "/run/wb/layers/0"))

    def test_native_linux_shares_the_host_loopback(self):
        document = compose.generate(wbconfig.load(self.folder), self.run, platform.Profile("linux", "native"))
        service = document["services"]["wb"]
        self.assertEqual(service["network_mode"], "host")
        self.assertNotIn("ports", service)
        self.assertEqual(service["environment"]["WB_API_LISTEN"], "127.0.0.1")
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://127.0.0.1:7378")

    def test_wsl_engine_shares_the_loopback_and_names_drive_paths_its_way(self):
        from unittest import mock
        with mock.patch.object(platform, "engine_path", side_effect=lambda p, f=None: f"/engine{Path(p).as_posix()}"):
            document = compose.generate(wbconfig.load(self.folder), self.run, platform.Profile("windows", "wsl"))
        service = document["services"]["wb"]
        self.assertEqual(service["network_mode"], "host")
        self.assertNotIn("ports", service)
        self.assertNotIn("extra_hosts", service)
        self.assertEqual(service["environment"]["WB_API_LISTEN"], "127.0.0.1")
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://127.0.0.1:7378")
        self.assertEqual(service["volumes"][1], f"/engine{self.folder.as_posix()}:/run/wb/config:ro")
        self.assertEqual(document["secrets"]["wb_token"]["file"], f"/engine{(self.run / 'token').as_posix()}")
        self.assertEqual(service["labels"]["cc.orthrus.wb.profile"], "windows/wsl")

    def test_wb_up_makes_the_host_token_so_the_core_has_it_whichever_starts_first(self):
        """The compose file mounts the host runner's token only if it exists; wb host serve made it, so a core started
        before its runner had none and every host routine was refused with 401."""
        from unittest import mock
        (self.run / "token").unlink()
        environment = {"WB_RELEASES": str(Path(tempfile.mkdtemp()) / "releases")}
        with mock.patch.dict(os.environ, environment), \
                mock.patch.object(platform, "profile", return_value=platform.Profile("linux", "native")):
            path, _ = compose.write(wbconfig.load(self.folder))
            made = (self.run / "host.token").read_text(encoding="ascii")
            document = __import__("json").loads(path.read_text(encoding="utf-8"))
            self.assertIn("wb_host_token", document["secrets"])
            compose.write(wbconfig.load(self.folder))  # a second wb up keeps the runner's token: the runner holds it
        self.assertEqual((self.run / "host.token").read_text(encoding="ascii"), made)

    def test_wsl_engine_without_mirrored_networking_is_refused(self):
        from unittest import mock
        with mock.patch.object(platform, "wsl_networking", return_value="nat"):
            with self.assertRaises(compose.ComposeError) as raised:
                compose.check_engine(platform.Profile("windows", "wsl"))
        self.assertIn("mirrored", str(raised.exception))
        with mock.patch.object(platform, "wsl_networking", return_value="mirrored"):
            compose.check_engine(platform.Profile("windows", "wsl"))
        compose.check_engine(platform.Profile("windows", "desktop"))  # asks WSL nothing

    def test_folders_workbench_writes_in_an_rw_root_are_given_to_its_user(self):
        out, src = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        (self.folder / "paths.toml").write_text(
            f"[roots.out]\nhost = '{out}'\ncontainer = '/mnt/out'\nmode = 'rw'\n"
            f"[roots.src]\nhost = '{src}'\ncontainer = '/mnt/src'\nmode = 'ro'\n", encoding="utf-8")
        modules = self.folder / "modules"
        modules.mkdir()
        (modules / "ci.toml").write_text("pin_cache = '/mnt/out/cache/pins'\nrecords = '/mnt/out/ci/records'\n",
                                         encoding="utf-8")
        (modules / "toolchain.toml").write_text("pin_cache = '/mnt/out/cache/pins'\n", encoding="utf-8")
        environment = compose.generate(wbconfig.load(self.folder), self.run,
                                       platform.Profile("windows", "desktop"))["services"]["wb"]["environment"]
        self.assertEqual(environment["WB_OWNED_DIRS"], "/mnt/out/cache/pins:/mnt/out/ci/records")
        # A ro root, a root itself, a relative path and an escape are never given away.
        (modules / "toolchain.toml").write_text("", encoding="utf-8")
        for value in ("/mnt/src/cache", "/mnt/out", "cache/pins", "/mnt/out/../src"):
            (modules / "ci.toml").write_text(f"pin_cache = '{value}'\n", encoding="utf-8")
            self.assertEqual(compose.owned_dirs(wbconfig.load(self.folder)), [], value)
        (modules / "ci.toml").write_text("", encoding="utf-8")
        environment = compose.generate(wbconfig.load(self.folder), self.run,
                                       platform.Profile("windows", "desktop"))["services"]["wb"]["environment"]
        self.assertNotIn("WB_OWNED_DIRS", environment)


class Engines(unittest.TestCase):
    """Where the docker CLI runs and how host paths reach it, per Docker flavour."""

    def test_wsl_engine_paths_are_the_distros(self):
        cases = {r"D:\work\ref": "/mnt/d/work/ref", "E:\\": "/mnt/e",  # scrub: allow
                 "e:/a/b/": "/mnt/e/a/b", "C:": "/mnt/c"}  # scrub: allow
        for host, engine in cases.items():
            self.assertEqual(platform.engine_path(host, "wsl"), engine, host)
        for host in (r"\\server\share\x", "relative\\x"):
            with self.assertRaises(ValueError):
                platform.engine_path(host, "wsl")
        self.assertEqual(platform.engine_path(r"D:\work", "desktop"), r"D:\work")  # scrub: allow

    def test_docker_runs_in_the_engines_distro(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"WB_WSL_DISTRO": "Lab"}):
            self.assertEqual(platform.docker_command("wsl"), ["wsl.exe", "-d", "Lab", "--exec", "docker"])
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(platform.docker_command("wsl"), ["wsl.exe", "--exec", "docker"])
        self.assertEqual(platform.docker_command("desktop"), ["docker"])
        self.assertEqual(platform.docker_command("native"), ["docker"])

    def test_windows_without_a_docker_cli_uses_wsl(self):
        from unittest import mock
        found = {"docker": None, "wsl.exe": r"C:\Windows\System32\wsl.exe"}  # scrub: allow
        with mock.patch.object(platform, "os_name", return_value="windows"), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(platform.shutil, "which", side_effect=found.get):
            self.assertEqual(platform.docker_flavour(), "wsl")
            found["docker"] = r"C:\Program Files\Docker\docker.exe"  # scrub: allow
            self.assertEqual(platform.docker_flavour(), "desktop")
        with mock.patch.dict(os.environ, {"WB_DOCKER_FLAVOUR": "wsl"}):
            self.assertEqual(platform.docker_flavour(), "wsl")


class ToolPaths(unittest.TestCase):
    def test_posix_and_windows_host_paths_are_translated(self):
        sys.path.insert(0, str(REPO / "modules" / "tools"))
        from wb_tools import adapter

        class Ctx:
            spec = {"roots": [{"name": "home", "host": "/Users/kim", "container": "/mnt/home", "mode": "ro"},  # scrub: allow
                              {"name": "d", "host": r"D:\data", "container": "/mnt/d", "mode": "ro"}]}  # scrub: allow
        argv = ["compare", "/Users/kim/ref", "--profile=/Users/kim/p.json", r"D:\data\cand", "/opt/jdk/26", "x"]  # scrub: allow
        self.assertEqual(adapter._translate(Ctx(), argv),
                         ["compare", "/mnt/home/ref", "--profile=/mnt/home/p.json", "/mnt/d/cand", "/opt/jdk/26", "x"])

    def test_a_posix_path_under_no_root_is_refused_unless_it_is_the_images(self):
        """On a Linux host a host path and a container path look alike: one under no root could name the state, the
        config or a secret, so only the image's own read-only /opt passes through."""
        sys.path.insert(0, str(REPO / "modules" / "tools"))
        from wb_core.module import ParamError
        from wb_tools import adapter

        class Ctx:
            spec = {"roots": [{"name": "work", "host": "/srv/work", "container": "/mnt/work", "mode": "ro"}]}
        self.assertEqual(adapter._translate(Ctx(), ["/opt/jdk/26/bin/java", "/opt/wb/release", "/srv/work/a.jar"]),
                         ["/opt/jdk/26/bin/java", "/opt/wb/release", "/mnt/work/a.jar"])
        for outside in ("/var/lib/wb/db/wb.sqlite", "/run/wb/secrets/wb_token", "--key=/etc/shadow", "/opt/../etc/x",
                        "/optional/x"):
            with self.assertRaises(ParamError, msg=outside):
                adapter._translate(Ctx(), [outside])
        # Machine config's tool_env (a scrub's terms file in the config folder) is not the caller's: it passes as given.
        self.assertEqual(adapter._env_value(Ctx(), "/run/wb/config/scrub-rules.toml"), "/run/wb/config/scrub-rules.toml")


class Startup(unittest.TestCase):
    def test_each_platform_starts_the_launcher_in_the_desktop_session(self):
        home = Path(tempfile.mkdtemp())
        windows = startup.install_plan(REPO, "windows", home)
        script = windows.commands[0][-1]
        self.assertIn("-AtLogOn", script)
        self.assertIn(str(REPO / "bin" / "wb-host.pyw"), script)
        self.assertNotIn("PYTHONPATH", script)
        self.assertNotEqual(Path(windows.commands[0][0]).name.lower(), "pwsh")  # Windows PowerShell is always there
        linux = startup.install_plan(REPO, "linux", home)
        unit = next(iter(linux.files.values()))
        self.assertIn("WantedBy=graphical-session.target", unit)
        self.assertIn(f"ExecStart={REPO / 'bin' / 'wb'} host serve", unit)
        self.assertEqual(linux.commands[-1], ["systemctl", "--user", "enable", "--now", "wb-host.service"])
        macos = startup.install_plan(REPO, "macos", home)
        plist = next(iter(macos.files.values()))
        self.assertIn("<string>Aqua</string>", plist)
        self.assertIn("<key>RunAtLoad</key><true/>", plist)
        self.assertEqual(macos.commands[0][:2], ["launchctl", "bootstrap"])
        for name in ("windows", "linux", "macos"):
            self.assertTrue(startup.uninstall_plan(REPO, name, home).commands)

    def test_apply_writes_and_removes_files(self):
        home = Path(tempfile.mkdtemp())
        plan = startup.install_plan(REPO, "linux", home)
        plan.commands = []
        startup.apply(plan)
        unit = next(iter(plan.files))
        self.assertTrue(unit.exists())
        removal = startup.uninstall_plan(REPO, "linux", home)
        removal.commands = []
        startup.apply(removal, removing=True)
        self.assertFalse(unit.exists())


class Launcher(unittest.TestCase):
    def test_the_launcher_is_committed_executable(self):
        """Units, shims, hooks and the MCP entry all run bin/wb itself; a release is a git archive, so its mode is the
        one git records. A checkout made on Windows cannot see the bit, so git's record is what is checked."""
        import subprocess
        listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-s", "bin/wb"], capture_output=True, text=True)
        if listed.returncode != 0 or not listed.stdout:
            self.skipTest("not a git checkout")
        self.assertTrue(listed.stdout.startswith("100755 "), listed.stdout)


class Links(unittest.TestCase):
    def test_link_round_trip_leaves_the_target_alone(self):
        root = Path(tempfile.mkdtemp())
        target = root / "lab" / "frozen"
        target.mkdir(parents=True)
        (target / "manifest.json").write_text("{}", encoding="utf-8")
        link = root / "riven" / ".local" / "frozen"
        link.parent.mkdir(parents=True)
        kind = platform.make_link(link, target)
        self.assertEqual(kind, "junction" if os.name == "nt" else "symlink")
        self.assertTrue(platform.is_link(link))
        self.assertTrue((link / "manifest.json").exists())
        self.assertTrue(platform.same_volume(target, link.parent))
        platform.remove_link(link)
        self.assertFalse(link.exists())
        self.assertTrue((target / "manifest.json").exists())
        with self.assertRaises(ValueError):
            platform.remove_link(target)


class ImageTools(unittest.TestCase):
    """wb build passes the machine's optional tools to the image, and refuses one the pins do not name."""

    def test_named_tools_become_the_build_argument(self):
        from unittest import mock
        with mock.patch.object(compose.subprocess, "run") as run, mock.patch.object(compose, "repo_root",
                                                                                     return_value=REPO):
            run.return_value.returncode = 0
            self.assertEqual(compose.build("wb-core:test", ["node", "zig"]), 0)
            command = run.call_args[0][0]
            self.assertEqual(command[command.index("--build-arg") + 1], "TOOLS=node,zig")
            label = command[command.index("--label") + 1]
            self.assertEqual(label, f"{compose.INPUTS_LABEL}={compose.inputs_digest(REPO, ['node', 'zig'])}")
            self.assertFalse(any(a.startswith("WB_COMMIT=") for a in command))  # the image holds no code to name
            compose.build("wb-core:test")
            arguments = [a for a in run.call_args[0][0] if a.startswith(("TOOLS=", "WB_COMMIT="))]
            self.assertEqual(arguments, [])  # no tools: no TOOLS argument

    def test_a_tool_the_pins_do_not_name_is_refused(self):
        from unittest import mock
        with mock.patch.object(compose, "repo_root", return_value=REPO):
            with self.assertRaises(compose.ComposeError) as raised:
                compose.build("wb-core:test", ["cobol"])
        self.assertIn("cobol, which image/pins.toml does not pin", str(raised.exception))


def _image_pins():
    import importlib.util
    spec = importlib.util.spec_from_file_location("wb_image_pins_test", REPO / "image" / "pins.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class JdkLock(unittest.TestCase):
    """The JDK policy (image/jdks.toml) and its lock (image/jdks.lock): refresh resolves only what the lock lacks."""

    @classmethod
    def setUpClass(cls):
        cls.pins = _image_pins()
        cls.v = cls.pins.jdk_vendors

    def build(self, key, platform, vendor="temurin", version="1", release="r1", sha="a"):
        return self.v.Build(key, vendor, platform, version, f"https://e/{key}-{platform}-{version}", sha * 64,
                            release if vendor == "temurin" else "")

    def fake(self, broken=()):
        asked = []

        def resolve(key, vendor, platform, release=""):
            asked.append((key, vendor, platform, release))
            if (key, vendor, platform) in broken:
                raise self.v.ResolveError(f"{vendor} has no {key} for {platform}")
            return self.build(key, platform, vendor, version=release or "latest", release=release or "rN")
        return resolve, asked

    def test_refresh_fills_what_is_missing_with_the_same_release_and_keeps_the_rest(self):
        policy = {"26": {"vendor": "temurin", "fallback": "", "platforms": ["linux-x64", "linux-aarch64"]},
                  "17": {"vendor": "temurin", "fallback": "", "platforms": ["linux-x64"]}}
        held = [self.build("26", "linux-x64", release="jdk-26.0.2.1+1"), self.build("8", "linux-x64")]
        resolve, asked = self.fake()
        fresh = self.pins.refresh(policy, held, resolve=resolve, verify=lambda b: None, say=lambda _: None)
        got = {(b.key, b.platform): b for b in fresh}
        self.assertEqual(sorted(got), [("17", "linux-x64"), ("26", "linux-aarch64"), ("26", "linux-x64")])  # 8 dropped
        self.assertIs(got[("26", "linux-x64")], held[0])  # kept as it was
        self.assertIn(("26", "temurin", "linux-aarch64", "jdk-26.0.2.1+1"), asked)  # the sibling's release
        self.assertIn(("17", "temurin", "linux-x64", ""), asked)  # a new key: the latest
        self.assertEqual(len(asked), 2)

    def test_update_resolves_a_key_again_and_a_failure_writes_nothing(self):
        policy = {"26": {"vendor": "temurin", "fallback": "", "platforms": ["linux-x64"]}}
        held = [self.build("26", "linux-x64", release="old")]
        resolve, asked = self.fake()
        fresh = self.pins.refresh(policy, held, update={"26"}, resolve=resolve, verify=lambda b: None,
                                  say=lambda _: None)
        self.assertEqual((asked, fresh[0].version), ([("26", "temurin", "linux-x64", "")], "latest"))
        resolve, _ = self.fake(broken={("26", "temurin", "linux-x64")})
        with self.assertRaises(self.v.ResolveError):
            self.pins.refresh(policy, [], resolve=resolve, verify=lambda b: None, say=lambda _: None)

    def test_the_fallback_is_taken_only_where_declared_said_and_verified(self):
        policy = {"8": {"vendor": "temurin", "fallback": "corretto", "platforms": ["linux-x64", "mac-aarch64"]}}
        resolve, asked = self.fake(broken={("8", "temurin", "mac-aarch64")})
        verified, said = [], []
        fresh = self.pins.refresh(policy, [], resolve=resolve, verify=verified.append, say=said.append)
        vendors = {b.platform: b.vendor for b in fresh}
        self.assertEqual(vendors, {"linux-x64": "temurin", "mac-aarch64": "corretto"})
        self.assertEqual([b.vendor for b in verified], ["corretto"])  # Corretto's two answers are checked
        self.assertTrue(any("taking corretto's" in line for line in said), said)
        self.assertEqual(self.pins.lock_problems(policy, fresh), [])

    def test_check_names_a_missing_an_extra_and_a_wrong_vendors_build(self):
        policy = {"26": {"vendor": "temurin", "fallback": "", "platforms": ["linux-x64", "linux-aarch64"]}}
        held = [self.build("26", "linux-x64", vendor="corretto"), self.build("17", "linux-x64")]
        problems = self.pins.lock_problems(policy, held)
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(any("26 linux-aarch64: not in the lock" in p for p in problems))
        self.assertTrue(any("17 linux-x64: in the lock, not in jdks.toml" in p for p in problems))
        self.assertTrue(any("locked from corretto" in p for p in problems))

    def test_the_lookup_gives_a_key_to_temurin_before_corretto(self):
        """Two installs of one major: key 26 is Temurin's, which a project pinning JvmVendorSpec.ADOPTIUM needs;
        Corretto's is still reachable by its folder's name."""
        from types import SimpleNamespace
        from wb_core.requirements import find_jdks
        root = Path(tempfile.mkdtemp())
        java = "java.exe" if os.name == "nt" else "java"
        for name in ("corretto-26.0.2.11.1", "temurin-26.0.2.1+1", "corretto-8.472.08.1"):
            (root / name / "bin").mkdir(parents=True)
            (root / name / "bin" / java).write_text("")
        found = find_jdks(SimpleNamespace(core={"jdks": {"root": str(root)}}))
        self.assertEqual(found["26"], str(root / "temurin-26.0.2.1+1"))
        self.assertEqual(found["8"], str(root / "corretto-8.472.08.1"))  # the only 8: Corretto's
        self.assertEqual(found["corretto-26.0.2.11.1"], str(root / "corretto-26.0.2.11.1"))

    def test_an_installed_build_is_found_by_its_key(self):
        """The folder an install makes reads back as the build's key, Java 8's 1.8.0 versions too."""
        from types import SimpleNamespace
        from wb_core.requirements import find_jdks
        root = Path(tempfile.mkdtemp())
        java = "java.exe" if os.name == "nt" else "java"
        builds = [self.build("8", "linux-x64", version="1.8.0_514-b01"), self.build("26", "linux-x64",
                                                                                  version="26.0.2.1+1"),
                  self.build("28-ea", "linux-x64", version="28-beta+25-ea"),
                  self.build("8", "linux-x64", vendor="corretto", version="8.472.08.1")]
        self.assertEqual([b.folder for b in builds], ["temurin-8-1.8.0_514-b01", "temurin-26.0.2.1+1",
                                                      "temurin-28-beta+25-ea", "corretto-8.472.08.1"])
        for build in builds:
            (root / build.folder / "bin").mkdir(parents=True)
            (root / build.folder / "bin" / java).write_text("")
        found = find_jdks(SimpleNamespace(core={"jdks": {"root": str(root)}}))
        self.assertEqual(found["8"], str(root / "temurin-8-1.8.0_514-b01"))  # Temurin's, before Corretto's
        self.assertEqual(found["26"], str(root / "temurin-26.0.2.1+1"))
        self.assertEqual(found["28-ea"], str(root / "temurin-28-beta+25-ea"))

    def test_a_distributions_jdks_are_found_after_the_machines_own(self):
        """/usr/lib/jvm, where a Linux distribution's packages put JDKs: its folders read by their major, Java 8's
        1.8.0 too, its aliases and runtime-only packages left out, and a JDK of the machine's own taking a key."""
        from types import SimpleNamespace
        from wb_core import requirements
        own, system, home = (Path(tempfile.mkdtemp()) for _ in range(3))

        def jdk(root: Path, name: str, javac: bool = True):
            (root / name / "bin").mkdir(parents=True)
            (root / name / "bin" / "java").write_text("")
            if javac:
                (root / name / "bin" / "javac").write_text("")
        jdk(own, "temurin-26.0.2.1+1")
        eight = "java-1.8.0-openjdk-1.8.0.392.b08-4.fc41.x86_64"
        for name in ("java-26-openjdk", "java-26-temurin", "java-21-openjdk-amd64", eight):
            jdk(system, name)
        jdk(system, "java-17-openjdk", javac=False)  # the runtime alone
        (system / "default").symlink_to(system / "java-26-temurin")

        def find(root: Path) -> dict:
            with mock.patch.object(requirements, "SYSTEM_JDKS", system), \
                    mock.patch.object(requirements, "_in_container", return_value=False), \
                    mock.patch("pathlib.Path.home", return_value=home):
                return requirements.find_jdks(SimpleNamespace(core={"jdks": {"root": str(root)}}))
        found = find(own)
        self.assertEqual(found["26"], str(own / "temurin-26.0.2.1+1"))  # the machine's own first
        self.assertEqual(found["21"], str(system / "java-21-openjdk-amd64"))
        self.assertEqual(found["8"], str(system / eight))
        self.assertNotIn("17", found)
        self.assertNotIn("default", found)
        self.assertEqual(find(Path(tempfile.mkdtemp()))["26"], str(system / "java-26-temurin"))  # before OpenJDK's
        with mock.patch.object(requirements, "_in_container", return_value=True):
            self.assertNotIn("21", requirements.find_jdks(SimpleNamespace(core={"jdks": {"root": str(own)}})))

    def test_the_repositorys_lock_matches_its_policy_and_rentals_take_the_x64_build(self):
        pins = self.pins.load()
        builds = [b for platforms in pins["jdk"].values() for b in platforms.values()]
        self.assertEqual(self.pins.lock_problems(self.pins.load_policy(), builds), [])
        script = self.pins.bootstrap(pins, ["26"], gpu=False)
        self.assertIn(pins["jdk"]["26"]["linux-x64"].url, script)
        self.assertNotIn(pins["jdk"]["26"]["linux-aarch64"].url, script)
        pins["jdk"]["26"].pop("linux-x64")
        with self.assertRaises(KeyError):
            self.pins.bootstrap(pins, ["26"], gpu=False)


class Deployments(unittest.TestCase):
    """[core.deployment]: a kind, an instance and an engine. A machine that sets none is generated as before."""

    def setUp(self):
        from wb import deployment
        self.d = deployment
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "workbench.toml").write_text("[core.api]\nport = 7377\n", encoding="utf-8")
        self.run = self.folder / "run"
        self.run.mkdir()
        (self.run / "token").write_text("t", encoding="ascii")

    def generate(self, given, text="[core.api]\nport = 7377\n"):
        (self.folder / "workbench.toml").write_text(text, encoding="utf-8")
        from unittest import mock
        with mock.patch.object(platform, "engine_path", side_effect=lambda p, f=None: Path(p).as_posix()):
            if isinstance(given, platform.Profile):
                return compose.generate(wbconfig.load(self.folder), self.run, given)
            return compose.generate(wbconfig.load(self.folder), self.run, deployment=given)

    def test_the_default_deployment_is_generated_as_before_on_every_engine(self):
        for os_name, flavour, url in (("windows", "desktop", "http://host.docker.internal:7378"),
                                      ("windows", "wsl", "http://127.0.0.1:7378"),
                                      ("linux", "native", "http://127.0.0.1:7378")):
            profile = platform.Profile(os_name, flavour)
            by_profile = self.generate(profile)
            by_deployment = self.generate(self.d.Deployment(engine=self.d.Engine(flavour), os=os_name))
            self.assertEqual(by_profile, by_deployment, flavour)
            service = by_profile["services"]["wb"]
            self.assertEqual((by_profile["name"], list(by_profile["volumes"])), ("wb", ["wb-state"]), flavour)
            self.assertEqual(service["labels"], {"cc.orthrus.wb.profile": f"{os_name}/{flavour}"}, flavour)
            self.assertNotIn("WB_INSTANCE", service["environment"], flavour)
            self.assertEqual(service["environment"]["WB_HOST_URL"], url, flavour)
            self.assertEqual(service["restart"], "unless-stopped", flavour)
            self.assertNotIn("userns_mode", service, flavour)
            self.assertEqual("extra_hosts" in service, flavour == "desktop", flavour)
            self.assertEqual("WB_UID" in service["environment"], os_name == "linux" and hasattr(os, "getuid"), flavour)

    def test_an_instance_names_its_project_volume_and_label(self):
        server = self.d.Deployment("server", "lab2", self.d.Engine(), os="linux")
        document = self.generate(server)
        service = document["services"]["wb"]
        self.assertEqual((document["name"], list(document["volumes"])), ("lab2", ["lab2-state"]))
        self.assertEqual(service["volumes"][0], "lab2-state:/var/lib/wb")
        self.assertEqual(service["environment"]["WB_INSTANCE"], "lab2")
        self.assertEqual(service["labels"]["cc.orthrus.wb.deployment"], "server/lab2/docker")
        kept = self.generate(server, "[core.image]\nvolume = 'kept'\n")
        self.assertEqual(list(kept["volumes"]), ["kept"])  # a configured volume still wins

    def test_the_host_runners_port_comes_from_config(self):
        document = self.generate(platform.Profile("linux", "native"), "[core.api]\nport = 7477\n[runner]\nport = 7578\n")
        environment = document["services"]["wb"]["environment"]
        self.assertEqual((environment["WB_HOST_URL"], environment["WB_API_PORT"]), ("http://127.0.0.1:7578", "7477"))

    def test_rootless_docker_publishes_on_loopback_and_runs_as_container_root(self):
        from unittest import mock
        rootless = self.d.Deployment(engine=self.d.Engine(rootless=True), os="linux")
        service = self.generate(rootless)["services"]["wb"]
        self.assertNotIn("network_mode", service)
        self.assertEqual(service["ports"], ["127.0.0.1:7377:7377"])
        self.assertNotIn("extra_hosts", service)
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://10.0.2.2:7378")
        if hasattr(os, "getuid"):
            self.assertEqual((service["environment"]["WB_UID"], service["environment"]["WB_GID"]), ("0", "0"))
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(compose.ComposeError) as refused:
                compose.check_engine(rootless)
        self.assertIn("DISABLE_HOST_LOOPBACK=false", str(refused.exception))
        with mock.patch.dict(os.environ, {"DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK": "false"}):
            compose.check_engine(rootless)

    def test_rootless_podman_keeps_the_users_id_and_the_host_network(self):
        podman = self.d.Deployment(engine=self.d.Engine(cli="podman", rootless=True), os="linux")
        service = self.generate(podman)["services"]["wb"]
        self.assertEqual(service["network_mode"], "host")
        self.assertEqual((service["userns_mode"], service["user"]), ("keep-id", "0:0"))
        self.assertEqual(service["labels"]["cc.orthrus.wb.deployment"], "workstation/wb/podman-rootless")
        self.assertEqual(self.d.Engine(cli="podman").compose(), ["podman", "compose"])

    def test_engines_are_named_and_checked(self):
        self.assertEqual([self.d.engine_named(n).name for n in self.d.ENGINE_NAMES if n != "auto"],
                         [n for n in self.d.ENGINE_NAMES if n != "auto"])
        for bad in (dict(flavour="vm"), dict(cli="nerdctl"), dict(flavour="wsl", cli="podman"),
                    dict(flavour="desktop", rootless=True)):
            with self.assertRaises(self.d.DeploymentError, msg=bad):
                self.d.Engine(**bad)
        self.assertEqual(self.d.Engine("wsl").host_address(), "127.0.0.1")  # mirrored networking: one loopback

    def test_the_cli_follows_the_config_and_finds_podman_without_docker(self):
        from unittest import mock
        (self.folder / "workbench.toml").write_text("[core.deployment]\nengine = 'podman-rootless'\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.d.engine_cli(wbconfig.load(self.folder)), ["podman"])
            with mock.patch.object(wbconfig, "load", side_effect=ValueError("broken")), \
                    mock.patch.object(platform, "docker_command", return_value=["docker"]), \
                    mock.patch.object(platform, "os_name", return_value="windows"):
                self.assertEqual(self.d.engine_cli(), ["docker"])  # a config that does not load: the default
            with mock.patch.object(wbconfig, "load", return_value=wbconfig.load(self.folder.parent / "none")), \
                    mock.patch.object(platform, "os_name", return_value="linux"), \
                    mock.patch.object(self.d.shutil, "which", side_effect={"podman": "/usr/bin/podman"}.get):
                self.assertEqual(self.d.engine_cli(), ["podman"])  # auto, on Linux with Podman and no Docker

    def test_detection_follows_the_platform_and_asks_docker_then_podman(self):
        from unittest import mock
        found = {"docker": "/usr/bin/docker", "podman": "/usr/bin/podman"}
        answers = {}

        def ask(argv, timeout=20):
            return answers.get(argv[0])
        with mock.patch.object(platform, "profile", return_value=platform.Profile("windows", "wsl")), \
                mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.d.detect_engine(), self.d.Engine("wsl"))  # Windows: the flavour, asked nothing
        with mock.patch.object(platform, "profile", return_value=platform.Profile("linux", "native")), \
                mock.patch.object(self.d, "_ask", side_effect=ask), \
                mock.patch.object(self.d.shutil, "which", side_effect=found.get), \
                mock.patch.dict(os.environ, {}, clear=True):
            answers["docker"] = '["name=seccomp"]'
            self.assertEqual(self.d.detect_engine(), self.d.Engine())
            answers["docker"] = '["name=seccomp","name=rootless"]'
            self.assertEqual(self.d.detect_engine(), self.d.Engine(rootless=True))
            del answers["docker"]
            answers["podman"] = "true"
            self.assertEqual(self.d.detect_engine(), self.d.Engine(cli="podman", rootless=True))
        with mock.patch.dict(os.environ, {"WB_ENGINE": "podman"}):
            self.assertEqual(self.d.detect_engine(), self.d.Engine(cli="podman"))

    def test_a_workstation_keeps_its_folders_and_a_server_takes_the_machines(self):
        from unittest import mock
        workstation = self.d.Deployment()
        self.assertEqual(workstation.run_folder(self.folder), self.folder / "run")
        self.assertEqual((workstation.releases(), workstation.lab_home(), workstation.gpu_folder()), (None,) * 3)
        server = self.d.Deployment("server", "lab2")
        self.assertEqual(server.run_folder(self.folder), Path("/var/lib/wb-lab2/run"))
        self.assertEqual(server.releases(), Path("/opt/wb/lab2"))
        self.assertEqual(self.d.Deployment("server").releases(), Path("/opt/wb/releases"))
        self.assertEqual(server.lab_home(), Path("/var/lib/wb-host/lab2/lab"))
        self.assertEqual((server.gpu_folder(), server.token_mode()), (Path("/var/lib/wb-gpu"), 0o640))
        for bad in (dict(kind="laptop"), dict(instance="WB"), dict(instance="a_b"), dict(instance="x" * 32)):
            with self.assertRaises(self.d.DeploymentError, msg=bad):
                self.d.Deployment(**bad)
        with mock.patch.dict(os.environ, {"WB_KIND": "server", "WB_INSTANCE": "ci"}):
            found = self.d.named()
        self.assertEqual((found.kind, found.instance), ("server", "ci"))

    def test_settings_keep_a_workstations_defaults_and_fill_a_servers(self):
        from wb_core.settings import SettingsError, resolve
        from unittest import mock
        home = Path(tempfile.mkdtemp())
        own = home / ".config" / "wb"
        own.mkdir(parents=True)
        (own / "workbench.toml").write_text("", encoding="utf-8")
        with mock.patch("pathlib.Path.home", return_value=home), mock.patch.dict(os.environ, {"HOME": str(home),
                                                                                             "USERPROFILE": str(home)}):
            runner = resolve(wbconfig.load(own)).runner
        self.assertEqual((runner["lab_home"], runner["token_file"]), ("../Lab", "~/.config/wb/run/host.token"))
        self.assertIsNone(runner.get("lease_file"))
        (self.folder / "workbench.toml").write_text("[core.deployment]\nkind = 'server'\ninstance = 'lab2'\n",
                                                   encoding="utf-8")
        runner = resolve(wbconfig.load(self.folder)).runner
        self.assertEqual(Path(runner["lab_home"]).as_posix(), "/var/lib/wb-host/lab2/lab")
        self.assertEqual(Path(runner["lease_file"]).as_posix(), "/var/lib/wb-gpu/gpu.lock")
        self.assertEqual(Path(runner["token_file"]).as_posix(), "/var/lib/wb-lab2/run/host.token")
        # A config folder elsewhere (WB_CONFIG): the runner reads the token `wb up` made beside the compose file it
        # mounts, not ~/.config/wb's (every host routine was refused with 401).
        (self.folder / "workbench.toml").write_text("", encoding="utf-8")
        runner = resolve(wbconfig.load(self.folder)).runner
        self.assertEqual(Path(runner["token_file"]), self.folder / "run" / "host.token")
        (self.folder / "workbench.toml").write_text("[core.deployment]\ninstance = 'Not_Valid'\n", encoding="utf-8")
        with self.assertRaises(SettingsError) as refused:
            resolve(wbconfig.load(self.folder))
        self.assertIn("workbench.toml", str(refused.exception))

    def test_a_user_without_a_folder_of_their_own_reaches_the_servers(self):
        from unittest import mock
        home, system = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        with mock.patch("pathlib.Path.home", return_value=home), mock.patch.object(wbconfig, "SYSTEM_FOLDER", system), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_CONFIG", None)
            self.assertEqual(wbconfig.default_folder(), home / ".config" / "wb")  # no server config either
            (system / "workbench.toml").write_text("", encoding="utf-8")
            self.assertEqual(wbconfig.default_folder(), system)
            (home / ".config" / "wb").mkdir(parents=True)
            self.assertEqual(wbconfig.default_folder(), home / ".config" / "wb")  # their own wins

    def test_the_host_runner_hands_routines_the_deployment_and_takes_rootless_dockers_host(self):
        from unittest import mock
        from wb_core.settings import resolve
        from wb_host.runner import Runner
        runner = Runner.__new__(Runner)  # the settings it holds are resolve()'s, as `wb host serve` gives them
        (self.folder / "workbench.toml").write_text("[core.deployment]\nkind = 'server'\ninstance = 'lab2'\n"
                                                   "engine = 'podman'\n", encoding="utf-8")
        runner.settings = resolve(wbconfig.load(self.folder))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runner.deployment_env(), {"WB_INSTANCE": "lab2", "WB_ENGINE": "podman"})
            (self.folder / "workbench.toml").write_text("", encoding="utf-8")
            runner.settings = resolve(wbconfig.load(self.folder))
            self.assertEqual(runner.deployment_env(), {})  # the default deployment: nothing added
        import inspect
        from wb_host import runner as runner_module
        self.assertIn("ROOTLESS_HOST", inspect.getsource(runner_module.HostServer.__init__))


if __name__ == "__main__":
    unittest.main()
