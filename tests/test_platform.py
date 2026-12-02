"""The deployment: the compose file per kind and engine, the folders a kind keeps, login start-up, and links."""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO  # noqa: E402

from wb import compose, deployment, platform  # noqa: E402
from wb import config as wbconfig  # noqa: E402
from wb.deployment import Deployment, Engine  # noqa: E402
from wb_host import startup  # noqa: E402

DOCKER = Deployment("workstation", "wb", Engine("docker"))
ROOTLESS = Deployment("workstation", "wb", Engine("docker", rootless=True))
PODMAN = Deployment("workstation", "wb", Engine("podman", rootless=True))
DESKTOP = Deployment("workstation", "wb", Engine("docker-desktop"))
SERVER = Deployment("server", "lab2", Engine("docker"))


class Compose(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "workbench.toml").write_text("[core.api]\nport = 7377\n", encoding="utf-8")
        self.run = self.folder / "run"
        self.run.mkdir()
        (self.run / "token").write_text("t", encoding="ascii")

    def service(self, deployment, **kw):
        return compose.generate(wbconfig.load(self.folder), self.run, deployment, **kw)["services"]["wb"]

    def test_docker_as_root_shares_the_host_loopback(self):
        service = self.service(DOCKER)
        self.assertEqual(service["network_mode"], "host")
        self.assertNotIn("ports", service)
        self.assertEqual(service["environment"]["WB_API_LISTEN"], "127.0.0.1")
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://127.0.0.1:7378")
        self.assertEqual((service["environment"]["WB_UID"], service["environment"]["WB_GID"]),
                         (str(os.getuid()), str(os.getgid())))
        self.assertEqual(service["restart"], "unless-stopped")
        self.assertEqual(service["labels"]["cc.orthrus.wb.deployment"], "workstation/wb/docker")

    def test_the_host_runners_port_comes_from_config(self):
        (self.folder / "workbench.toml").write_text("[core.api]\nport = 7477\n[runner]\nport = 7578\n",
                                                   encoding="utf-8")
        service = self.service(DOCKER)
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://127.0.0.1:7578")
        self.assertEqual(service["environment"]["WB_API_PORT"], "7477")

    def test_rootless_docker_publishes_on_loopback_and_runs_as_container_root(self):
        service = self.service(ROOTLESS)
        self.assertNotIn("network_mode", service)
        self.assertEqual(service["ports"], ["127.0.0.1:7377:7377"])
        self.assertNotIn("extra_hosts", service)
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://10.0.2.2:7378")
        self.assertEqual((service["environment"]["WB_UID"], service["environment"]["WB_GID"]), ("0", "0"))

    def test_rootless_docker_without_the_host_loopback_is_refused(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(compose.ComposeError) as raised:
                compose.check_engine(ROOTLESS)
        self.assertIn("DISABLE_HOST_LOOPBACK=false", str(raised.exception))
        with mock.patch.dict(os.environ, {"DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK": "false"}):
            compose.check_engine(ROOTLESS)
        for fine in (DOCKER, PODMAN, DESKTOP):
            compose.check_engine(fine)

    def test_rootless_podman_keeps_the_users_id_and_the_host_network(self):
        service = self.service(PODMAN)
        self.assertEqual(service["network_mode"], "host")
        self.assertEqual((service["userns_mode"], service["user"]), ("keep-id", "0:0"))
        self.assertEqual(service["environment"]["WB_UID"], str(os.getuid()))
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://127.0.0.1:7378")
        self.assertNotIn("userns_mode", self.service(DOCKER))

    def test_docker_desktop_publishes_on_loopback_and_names_the_host(self):
        service = self.service(DESKTOP)
        self.assertEqual(service["ports"], ["127.0.0.1:7377:7377"])
        self.assertEqual(service["extra_hosts"], ["host.docker.internal:host-gateway"])
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://host.docker.internal:7378")
        self.assertEqual(service["environment"]["WB_UID"], "1000")

    def test_an_instance_names_the_project_and_its_volume(self):
        document = compose.generate(wbconfig.load(self.folder), self.run, SERVER)
        self.assertEqual(document["name"], "lab2")
        self.assertEqual(list(document["volumes"]), ["lab2-state"])
        service = document["services"]["wb"]
        self.assertEqual(service["volumes"][0], "lab2-state:/var/lib/wb")
        self.assertEqual(service["environment"]["WB_INSTANCE"], "lab2")
        self.assertEqual(service["restart"], "no")  # its unit supervises it
        default = compose.generate(wbconfig.load(self.folder), self.run, DOCKER)
        self.assertEqual((default["name"], list(default["volumes"])), ("wb", ["wb-state"]))  # as before
        (self.folder / "workbench.toml").write_text("[core.image]\nvolume = 'kept'\n", encoding="utf-8")
        self.assertEqual(list(compose.generate(wbconfig.load(self.folder), self.run, SERVER)["volumes"]), ["kept"])

    def test_missing_secret_is_left_out_with_a_warning(self):
        (self.folder / "secrets.toml").write_text("[vast_api_key]\nhost = 'no/such/file'\n", encoding="utf-8")
        warnings = []
        document = compose.generate(wbconfig.load(self.folder), self.run, DOCKER, warnings)
        self.assertNotIn("vast_api_key", document["secrets"])
        self.assertNotIn("vast_api_key", [s["source"] for s in document["services"]["wb"]["secrets"]])
        self.assertIn("vast_api_key", warnings[0])

    def test_the_config_its_layers_and_every_secret_are_mounted_under_the_private_folder(self):
        # Mounted files keep their own modes; the entrypoint makes /run/wb Workbench's alone, so a check's steps,
        # which run as a user of their own, reach none of them (image/entrypoint.sh).
        layer = Path(tempfile.mkdtemp())
        secret = self.folder / "vast.key"
        secret.write_text("k", encoding="ascii")
        (self.folder / "workbench.toml").write_text(f"[core.config]\nlayers = ['{layer.as_posix()}']\n[core.api]\nport = 7377\n",
                                                   encoding="utf-8")
        (self.folder / "secrets.toml").write_text(f"[vast_api_key]\nhost = '{secret.as_posix()}'\n", encoding="utf-8")
        (self.run / "host.token").write_text("h", encoding="ascii")
        service = self.service(DOCKER)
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
        environment = self.service(DOCKER)["environment"]
        self.assertEqual(environment["WB_OWNED_DIRS"], "/mnt/out/cache/pins:/mnt/out/ci/records")
        # A ro root, a root itself, a relative path and an escape are never given away.
        (modules / "toolchain.toml").write_text("", encoding="utf-8")
        for value in ("/mnt/src/cache", "/mnt/out", "cache/pins", "/mnt/out/../src"):
            (modules / "ci.toml").write_text(f"pin_cache = '{value}'\n", encoding="utf-8")
            self.assertEqual(compose.owned_dirs(wbconfig.load(self.folder)), [], value)
        (modules / "ci.toml").write_text("", encoding="utf-8")
        self.assertNotIn("WB_OWNED_DIRS", self.service(DOCKER)["environment"])

    def test_a_servers_token_is_readable_by_its_group_and_a_workstations_by_its_user_alone(self):
        for kind, mode in (("workstation", 0o600), ("server", 0o640)):
            path = self.folder / f"{kind}.token"
            compose.write_secret_file(path, "x", mode=Deployment(kind).token_mode())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, kind)
            self.assertEqual(path.read_text(encoding="ascii"), "x")


class Kinds(unittest.TestCase):
    """What each kind keeps where."""

    def test_a_workstation_keeps_the_users_folders(self):
        home = Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(home / "data")}):
            self.assertEqual(DOCKER.releases(), home / "data" / "wb" / "releases")
            self.assertEqual(DOCKER.lab_home(), home / "data" / "wb" / "lab")
        self.assertEqual(DOCKER.run_folder(home / "cfg"), home / "cfg" / "run")
        self.assertIsNone(DOCKER.gpu_folder())
        self.assertEqual((DOCKER.scope, DOCKER.unit("wb-host")), (["--user"], "wb-host.service"))

    def test_a_server_keeps_the_machines_folders(self):
        self.assertEqual(SERVER.run_folder(Path("/etc/wb")), Path("/var/lib/wb-lab2/run"))
        self.assertEqual(SERVER.releases(), Path("/opt/wb/lab2"))
        self.assertEqual(Deployment("server").releases(), Path("/opt/wb/releases"))
        self.assertEqual(SERVER.lab_home(), Path("/var/lib/wb-host/lab2/lab"))
        self.assertEqual(SERVER.gpu_folder(), Path("/var/lib/wb-gpu"))  # one lease for every instance and user
        self.assertEqual((SERVER.scope, SERVER.unit("wb-host")), ([], "wb-host@lab2.service"))  # scrub: allow

    def test_kind_and_instance_are_checked_and_the_environment_wins(self):
        with self.assertRaises(deployment.DeploymentError):
            Deployment("laptop")
        for bad in ("WB", "1st", "a_b", "x" * 32):
            with self.assertRaises(deployment.DeploymentError, msg=bad):
                Deployment("workstation", bad)
        with mock.patch.dict(os.environ, {"WB_KIND": "server", "WB_INSTANCE": "ci"}):
            found = deployment.named("workstation", "wb")
        self.assertEqual((found.kind, found.instance), ("server", "ci"))

    def test_the_settings_take_the_lab_and_the_lease_from_the_kind(self):
        from wb_core.settings import resolve
        folder = Path(tempfile.mkdtemp())
        (folder / "workbench.toml").write_text("[core.deployment]\nkind = 'server'\ninstance = 'lab2'\n",
                                              encoding="utf-8")
        runner = resolve(wbconfig.load(folder)).runner
        self.assertEqual(runner["lab_home"], "/var/lib/wb-host/lab2/lab")
        self.assertEqual((runner["lease_file"], runner["coordination_dir"]),
                         ("/var/lib/wb-gpu/gpu.lock", "/var/lib/wb-gpu/coordination"))
        self.assertEqual(runner["token_file"], "/var/lib/wb-lab2/run/host.token")
        (folder / "workbench.toml").write_text("[runner]\nlab_home = '/srv/lab'\nlease_file = '/srv/lab/l.lock'\n",
                                              encoding="utf-8")
        runner = resolve(wbconfig.load(folder)).runner
        self.assertEqual((runner["lab_home"], runner["lease_file"]), ("/srv/lab", "/srv/lab/l.lock"))
        self.assertIsNone(runner.get("coordination_dir"))  # a workstation's lanes stay under its lab home
        self.assertEqual(runner["token_file"], str(folder / "run" / "host.token"))
        from wb_core.settings import SettingsError
        (folder / "workbench.toml").write_text("[core.deployment]\ninstance = 'Not_Valid'\n", encoding="utf-8")
        with self.assertRaises(SettingsError) as refused:
            resolve(wbconfig.load(folder))
        self.assertIn("workbench.toml", str(refused.exception))

    def test_a_user_without_a_folder_of_their_own_reaches_the_servers(self):
        home, system = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(home)}, clear=False), \
                mock.patch.object(wbconfig, "SYSTEM_FOLDER", system):
            os.environ.pop("WB_CONFIG", None)
            self.assertEqual(wbconfig.default_folder(), home / "wb")  # no server config either
            (system / "workbench.toml").write_text("", encoding="utf-8")
            self.assertEqual(wbconfig.default_folder(), system)
            (home / "wb").mkdir()
            self.assertEqual(wbconfig.default_folder(), home / "wb")  # their own wins


class Engines(unittest.TestCase):
    """Which engine this machine has, as its CLIs say."""

    def detect(self, answers: dict, which: dict, name="auto"):
        def ask(argv, timeout=20):
            return answers.get(argv[0])
        with mock.patch.object(deployment, "_ask", side_effect=ask), \
                mock.patch.object(deployment.shutil, "which", side_effect=which.get), \
                mock.patch.dict(os.environ, {}, clear=True):
            return deployment.detect_engine(name)

    def test_docker_as_root_rootless_or_desktop(self):
        docker = {"docker": "/usr/bin/docker"}
        self.assertEqual(self.detect({"docker": '{"SecurityOptions": ["name=seccomp"]}'}, docker), Engine("docker"))
        self.assertEqual(self.detect({"docker": '{"SecurityOptions": ["name=seccomp", "name=rootless"]}'}, docker),
                         Engine("docker", rootless=True))
        self.assertEqual(self.detect({"docker": '{"OperatingSystem": "Docker Desktop"}'}, docker),
                         Engine("docker-desktop"))

    def test_podman_when_docker_does_not_answer(self):
        both = {"docker": "/usr/bin/docker", "podman": "/usr/bin/podman"}
        self.assertEqual(self.detect({"podman": "true"}, both), Engine("podman", rootless=True))
        self.assertEqual(self.detect({"podman": "false"}, {"podman": "/usr/bin/podman"}), Engine("podman"))

    def test_none_is_said_and_a_named_one_is_taken(self):
        with self.assertRaises(deployment.DeploymentError):
            self.detect({}, {})
        self.assertEqual(self.detect({"podman": "true"}, {}, name="podman"), Engine("podman", rootless=True))
        with mock.patch.dict(os.environ, {"WB_ENGINE": "nerdctl"}):
            with self.assertRaises(deployment.DeploymentError):
                deployment.detect_engine()

    def test_commands_per_engine(self):
        self.assertEqual(Engine("docker").compose, ["docker", "compose"])
        self.assertEqual(Engine("podman", rootless=True).compose, ["podman", "compose"])
        self.assertEqual(Engine("podman").label, "podman")
        self.assertEqual(ROOTLESS.label, "workstation/wb/docker-rootless")


class ServerUnits(unittest.TestCase):
    """A server's instance as system units: the core, a headless display and the host runner on it."""

    def server(self, **kw):
        from wb_host import units
        return units.Server(instance="lab2", config=Path("/etc/wb"), release=Path("/opt/wb/lab2/current"), **kw)

    def test_each_part_is_a_unit_of_the_instance_with_its_paths_written_out(self):
        from wb_host import units
        root = Path(tempfile.mkdtemp())
        plan = units.server_plan(self.server(), root)
        names = sorted(p.relative_to(root).as_posix() for p in plan.files)
        self.assertEqual(names, ["etc/systemd/system/wb-core@lab2.service",  # scrub: allow
                                 "etc/systemd/system/wb-display@lab2.service",  # scrub: allow
                                 "etc/systemd/system/wb-host@lab2.service",  # scrub: allow
                                 "etc/sysusers.d/wb.conf", "etc/tmpfiles.d/wb.conf", "etc/wb/xorg-lab2.conf"])
        core = plan.files[root / "etc/systemd/system/wb-core@lab2.service"]  # scrub: allow
        self.assertIn("ExecStart=/opt/wb/lab2/current/bin/wb up --foreground", core)
        self.assertIn("ExecStop=/opt/wb/lab2/current/bin/wb down", core)
        self.assertIn("Environment=WB_INSTANCE=lab2", core)
        self.assertIn("StateDirectory=wb-lab2", core)  # /var/lib/wb-lab2: the run folder of wb.deployment
        self.assertIn("SupplementaryGroups=docker", core)
        host = plan.files[root / "etc/systemd/system/wb-host@lab2.service"]  # scrub: allow
        self.assertIn("Requires=wb-display@lab2.service", host)  # scrub: allow
        self.assertIn("Environment=DISPLAY=:90", host)
        self.assertIn("SupplementaryGroups=video render wb-gpu wb", host)
        self.assertIn("ExecStart=/opt/wb/lab2/current/bin/wb host serve", host)
        self.assertEqual(plan.commands[-1], ["systemctl", "enable", "--now", "wb-display@lab2.service",  # scrub: allow
                                             "wb-core@lab2.service", "wb-host@lab2.service"])  # scrub: allow
        made = plan.files[root / "etc/tmpfiles.d/wb.conf"]
        for line in ("d /etc/wb 0750 root wb -", "d /opt/wb/lab2 0755 root root -", "d /var/lib/wb-gpu 2775 root wb-gpu -"):
            self.assertIn(line, made)

    def test_the_display_is_xorg_on_the_gpu_or_xvfb(self):
        from wb_host import units
        xorg = units.display_unit(self.server())
        self.assertIn("ExecStart=/usr/bin/Xorg :90 -config /etc/wb/xorg-lab2.conf", xorg)
        self.assertIn('Option "AllowEmptyInitialConfiguration" "true"', units.xorg_conf(self.server()))
        xvfb = units.server_plan(self.server(headless="xvfb", display=7), Path(tempfile.mkdtemp()))
        text = "".join(xvfb.files.values())
        self.assertIn("ExecStart=/usr/bin/Xvfb :7 -screen 0 1920x1080x24", text)
        self.assertNotIn("xorg-lab2.conf", " ".join(str(p) for p in xvfb.files))
        with self.assertRaises(ValueError):
            units.server_plan(self.server(headless="wayland"))

    def test_podman_needs_no_docker_group(self):
        from wb_host import units
        core = units.core_unit(self.server(engine="podman"))
        self.assertNotIn("docker", core)
        self.assertIn("After=network-online.target podman.socket", core)

    def test_uninstall_keeps_the_users_and_the_state(self):
        from wb_host import units
        root = Path(tempfile.mkdtemp())
        plan = units.server_uninstall_plan(self.server(), root)
        self.assertEqual(plan.commands[0], ["systemctl", "disable", "--now", "wb-host@lab2.service",  # scrub: allow
                                            "wb-core@lab2.service", "wb-display@lab2.service"])  # scrub: allow
        self.assertFalse(any("sysusers" in str(p) or "tmpfiles" in str(p) for p in plan.files))

    def test_a_servers_core_makes_the_host_token_its_runner_reads(self):
        base = Path(tempfile.mkdtemp())
        (base / "config").mkdir()
        (base / "config" / "workbench.toml").write_text("[core.deployment]\nkind = 'server'\ninstance = 'lab2'\n",
                                                        encoding="utf-8")
        with mock.patch.dict(os.environ, {"WB_RUN": str(base / "run"), "WB_RELEASES": str(base / "releases")}):
            compose.write(wbconfig.load(base / "config"), deployment=SERVER)
        for name in ("token", "host.token"):
            self.assertEqual(stat.S_IMODE((base / "run" / name).stat().st_mode), 0o640, name)
        workstation = Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"WB_RUN": str(workstation / "run"), "WB_RELEASES": str(base / "releases")}):
            compose.write(wbconfig.load(base / "config"), deployment=DOCKER)
        host = workstation / "run" / "host.token"  # made here too: the core may start before wb-host
        self.assertEqual(stat.S_IMODE(host.stat().st_mode), 0o600)


class ServerLifecycle(unittest.TestCase):
    """On a server the instance's units own the container and the runner: wb up, down and deploy go through them."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "workbench.toml").write_text("[core.deployment]\nkind = 'server'\ninstance = 'lab2'\n",
                                                   encoding="utf-8")

    def test_up_and_down_start_and_stop_the_core_unit(self):
        import subprocess
        ran = []
        with mock.patch.object(compose.subprocess, "run",
                               side_effect=lambda argv, **_: ran.append(argv) or subprocess.CompletedProcess(argv, 0)), \
                mock.patch.object(compose, "_wait_for_health", return_value={"ok": True}):
            compose.up(wbconfig.load(self.folder))
            compose.down(wbconfig.load(self.folder))
        self.assertEqual(ran, [["systemctl", "start", "wb-core@lab2.service"],  # scrub: allow
                               ["systemctl", "stop", "wb-core@lab2.service"]])  # scrub: allow

    def test_the_host_runner_restarts_through_its_system_unit(self):
        import subprocess
        from wb_host import startup
        units = Path(tempfile.mkdtemp())
        found = Deployment("server", "lab2")
        with mock.patch.object(Deployment, "unit_file", lambda self, part: units / self.unit(part)):
            self.assertIn("no host runner unit", startup.restart(found))
            (units / "wb-host@lab2.service").write_text("[Service]\nExecStart=/opt/wb/lab2/current/bin/wb host serve\n",  # scrub: allow
                                                         encoding="utf-8")
            self.assertEqual(startup.exec_start(deployment=found), "/opt/wb/lab2/current/bin/wb host serve")
            with mock.patch.object(startup.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
                self.assertEqual(startup.restart(found), "restarted")
        self.assertEqual(run.call_args[0][0], ["systemctl", "restart", "wb-host@lab2.service"])  # scrub: allow

    def test_a_routine_runs_under_the_deployment_it_was_started_for(self):
        from types import SimpleNamespace
        from wb_host.runner import Runner
        runner = Runner.__new__(Runner)
        runner.settings = SimpleNamespace(core={"deployment": {"kind": "server", "instance": "lab2", "engine": "podman"}})
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runner.deployment_env(), {"WB_INSTANCE": "lab2", "WB_KIND": "server", "WB_ENGINE": "podman"})
            runner.settings.core["deployment"]["engine"] = "auto"
            self.assertNotIn("WB_ENGINE", runner.deployment_env())

    def test_the_lease_lock_is_the_groups_whatever_the_umask(self):
        from wb_host import lease
        lock = Path(tempfile.mkdtemp()) / "gpu.lock"
        before = os.umask(0o022)
        try:
            held = lease.Lease(lock, {"who": "test"})
        finally:
            os.umask(before)
        held.close()
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o660)


class ToolPaths(unittest.TestCase):
    def test_host_paths_are_translated_and_the_rest_refused(self):
        sys.path.insert(0, str(REPO / "modules" / "tools"))
        from wb_core.module import ParamError
        from wb_tools import adapter

        class Ctx:
            spec = {"roots": [{"name": "work", "host": "/srv/work", "container": "/mnt/work", "mode": "ro"},
                              {"name": "data", "host": "/data", "container": "/mnt/data", "mode": "ro"}]}
        argv = ["compare", "/srv/work/ref", "--profile=/srv/work/p.json", "/data/cand", "/opt/jdk/26", "x"]
        self.assertEqual(adapter._translate(Ctx(), argv),
                         ["compare", "/mnt/work/ref", "--profile=/mnt/work/p.json", "/mnt/data/cand", "/opt/jdk/26", "x"])
        # Host and container paths look alike on Linux: a path under no root is refused unless it is the image's own.
        for outside in ("/var/lib/wb/db/wb.sqlite", "/run/wb/secrets/wb_token", "--key=/etc/shadow", "/opt/../etc/x"):
            with self.assertRaises(ParamError, msg=outside):
                adapter._translate(Ctx(), [outside])


class Startup(unittest.TestCase):
    def test_each_platform_starts_the_launcher_in_the_desktop_session(self):
        home = Path(tempfile.mkdtemp())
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
        for name in ("linux", "macos"):
            self.assertTrue(startup.uninstall_plan(REPO, name, home).commands)
        with self.assertRaises(ValueError):
            startup.install_plan(REPO, "windows", home)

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


if __name__ == "__main__":
    unittest.main()
