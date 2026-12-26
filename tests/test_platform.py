"""The deployment: the compose file per kind and engine, the folders a kind keeps, login start-up, and links."""

import os
import stat
import sys
import tempfile
import unittest
from unittest import mock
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

    def test_only_docker_as_root_on_a_workstation_is_tested(self):
        self.assertEqual(deployment.untested(DOCKER), [])
        for found in (ROOTLESS, PODMAN, DESKTOP):
            self.assertEqual(len(deployment.untested(found)), 1, found.engine.label)
        server = Deployment("server", "wb", Engine("docker"))
        self.assertEqual(deployment.untested(server, "xorg"), [deployment.UNTESTED["server"],
                                                               deployment.UNTESTED["xorg"]])

    def test_an_untested_engine_is_refused_unless_the_machine_allows_it(self):
        refused = wbconfig.Config(self.folder, {})
        with self.assertRaises(deployment.DeploymentError) as raised:
            deployment.refuse_untested(refused, PODMAN, "wb up")
        self.assertIn("rootless Podman", str(raised.exception))
        self.assertIn("[core.deployment] untested = true", str(raised.exception))
        allowed = wbconfig.Config(self.folder, {"core": {"deployment": {"untested": True}}})
        self.assertEqual(deployment.refuse_untested(allowed, PODMAN, "wb up"), deployment.untested(PODMAN))
        self.assertEqual(deployment.refuse_untested(refused, DOCKER, "wb up"), [])
        with mock.patch.dict(os.environ, {"DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK": "false"}):
            with self.assertRaises(deployment.DeploymentError):
                compose.check_engine(ROOTLESS, refused)
            compose.check_engine(ROOTLESS, allowed)

    def test_a_servers_units_are_refused_unless_the_machine_allows_them(self):
        from wb_host import cli as host_cli
        (self.folder / "workbench.toml").write_text('[core.deployment]\nkind = "server"\nengine = "docker"\n',
                                                   encoding="utf-8")
        args = mock.Mock(platform=None, yes=True)
        with mock.patch.dict(os.environ, {"WB_CONFIG": str(self.folder)}), \
                mock.patch.object(deployment, "detect_engine", return_value=Engine("docker")), \
                mock.patch("wb.releases.current", return_value=self.folder / "current"), \
                mock.patch.object(host_cli, "_carry_out", return_value=0) as carried:
            self.assertEqual(host_cli.install(args), 2)
            carried.assert_not_called()
            (self.folder / "workbench.toml").write_text('[core.deployment]\nkind = "server"\nengine = "docker"\n'
                                                       "untested = true\n", encoding="utf-8")
            self.assertEqual(host_cli.install(args), 0)
            carried.assert_called_once()

    def test_rootless_podman_keeps_the_users_id_and_the_host_network(self):
        service = self.service(PODMAN)
        self.assertEqual(service["network_mode"], "host")
        self.assertEqual((service["userns_mode"], service["user"]), ("keep-id", "0:0"))
        self.assertEqual(service["environment"]["WB_UID"], str(os.getuid()))
        self.assertEqual(service["environment"]["WB_HOST_URL"], "http://127.0.0.1:7378")
        self.assertEqual(service["labels"]["cc.orthrus.wb.deployment"], "workstation/wb/podman-rootless")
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

    def test_wb_up_makes_the_host_token_so_the_core_has_it_whichever_starts_first(self):
        """The compose file mounts the host runner's token only if it exists; wb host serve made it, so a core started
        before its runner had none and every host routine was refused with 401."""
        (self.run / "token").unlink()
        environment = {"WB_RELEASES": str(Path(tempfile.mkdtemp()) / "releases")}
        with mock.patch.dict(os.environ, environment):
            path, _ = compose.write(wbconfig.load(self.folder), deployment=DOCKER)
            made = (self.run / "host.token").read_text(encoding="ascii")
            document = __import__("json").loads(path.read_text(encoding="utf-8"))
            self.assertIn("wb_host_token", document["secrets"])
            compose.write(wbconfig.load(self.folder), deployment=DOCKER)  # a second wb up keeps it: the runner holds it
        self.assertEqual((self.run / "host.token").read_text(encoding="ascii"), made)

    def test_folders_workbench_writes_in_an_rw_root_are_given_to_its_user(self):
        out, src = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        (self.folder / "paths.toml").write_text(
            f"out = '{out}'\n[roots.src]\nhost = '{src}'\nmode = 'ro'\n", encoding="utf-8")
        environment = self.service(DOCKER)["environment"]
        self.assertEqual(environment["WB_OWNED_DIRS"], "/mnt/out/cache/pins:/mnt/out/ci/records:/mnt/out/store")
        # Without [paths] out each folder is under the state volume, which the entrypoint already owns.
        (self.folder / "paths.toml").write_text(f"[roots.src]\nhost = '{src}'\nmode = 'ro'\n", encoding="utf-8")
        self.assertEqual(compose.owned_dirs(wbconfig.load(self.folder)), [])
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
                              {"name": "data", "host": "/data", "container": "/mnt/inputs", "mode": "ro"}]}
        argv = ["compare", "/srv/work/ref", "--profile=/srv/work/p.json", "/data/cand", "/opt/jdk/26", "x"]
        self.assertEqual(adapter._translate(Ctx(), argv),
                         ["compare", "/mnt/work/ref", "--profile=/mnt/work/p.json", "/mnt/inputs/cand", "/opt/jdk/26", "x"])
        # Host and container paths look alike on Linux: a path under no root is refused unless it is the image's own.
        for outside in ("/var/lib/wb/db/wb.sqlite", "/run/wb/secrets/wb_token", "--key=/etc/shadow", "/opt/../etc/x"):
            with self.assertRaises(ParamError, msg=outside):
                adapter._translate(Ctx(), [outside])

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
        self.assertEqual(kind, "symlink")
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
        for name in ("corretto-26.0.2.11.1", "temurin-26.0.2.1+1", "corretto-8.472.08.1"):
            (root / name / "bin").mkdir(parents=True)
            (root / name / "bin" / "java").write_text("")
        found = find_jdks(SimpleNamespace(core={"jdks": {"root": str(root)}}))
        self.assertEqual(found["26"], str(root / "temurin-26.0.2.1+1"))
        self.assertEqual(found["8"], str(root / "corretto-8.472.08.1"))  # the only 8: Corretto's
        self.assertEqual(found["corretto-26.0.2.11.1"], str(root / "corretto-26.0.2.11.1"))

    def test_an_installed_build_is_found_by_its_key(self):
        """The folder an install makes reads back as the build's key, Java 8's 1.8.0 versions too."""
        from types import SimpleNamespace
        from wb_core.requirements import find_jdks
        root = Path(tempfile.mkdtemp())
        builds = [self.build("8", "linux-x64", version="1.8.0_514-b01"), self.build("26", "linux-x64",
                                                                                  version="26.0.2.1+1"),
                  self.build("28-ea", "linux-x64", version="28-beta+25-ea"),
                  self.build("8", "linux-x64", vendor="corretto", version="8.472.08.1")]
        self.assertEqual([b.folder for b in builds], ["temurin-8-1.8.0_514-b01", "temurin-26.0.2.1+1",
                                                      "temurin-28-beta+25-ea", "corretto-8.472.08.1"])
        for build in builds:
            (root / build.folder / "bin").mkdir(parents=True)
            (root / build.folder / "bin" / "java").write_text("")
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
            self.assertIn("image/jdks.toml", requirements.jdk_missing("25", found))  # the image's policy brings one
        with mock.patch.object(requirements, "_in_container", return_value=False):
            missing = requirements.jdk_missing("25", found)  # on the host: where its JDKs are found, and no restart
        self.assertTrue(missing.startswith("JDK 25 is not available (have: "), missing)
        for said in ("[core.jdks] root", "~/.jdks", "/usr/lib/jvm", "[runner] jdks", "no restart"):
            self.assertIn(said, missing)
        self.assertNotIn("image/", missing)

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
    """[core.deployment]: a kind, an instance and an engine, as config and the environment name them."""

    def setUp(self):
        self.d = deployment
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "workbench.toml").write_text("[core.api]\nport = 7377\n", encoding="utf-8")
        self.run = self.folder / "run"
        self.run.mkdir()
        (self.run / "token").write_text("t", encoding="ascii")

    def generate(self, given, text="[core.api]\nport = 7377\n"):
        (self.folder / "workbench.toml").write_text(text, encoding="utf-8")
        return compose.generate(wbconfig.load(self.folder), self.run, given)

    def test_the_default_deployment_keeps_its_project_volume_and_restart_on_every_engine(self):
        for engine, url in ((Engine("docker-desktop"), "http://host.docker.internal:7378"),
                            (Engine("docker"), "http://127.0.0.1:7378")):
            document = self.generate(Deployment(engine=engine))
            service = document["services"]["wb"]
            self.assertEqual((document["name"], list(document["volumes"])), ("wb", ["wb-state"]), engine.label)
            self.assertEqual(service["labels"], {"cc.orthrus.wb.deployment": f"workstation/wb/{engine.label}"})
            self.assertEqual(service["environment"]["WB_INSTANCE"], "wb", engine.label)
            self.assertEqual(service["environment"]["WB_HOST_URL"], url, engine.label)
            self.assertEqual(service["restart"], "unless-stopped", engine.label)
            self.assertNotIn("userns_mode", service, engine.label)
            self.assertEqual("extra_hosts" in service, engine.name == "docker-desktop", engine.label)
            self.assertIn("WB_UID", service["environment"], engine.label)

    def test_an_instance_names_its_project_volume_and_label(self):
        server = Deployment("server", "lab2", Engine("docker"))
        document = self.generate(server)
        service = document["services"]["wb"]
        self.assertEqual((document["name"], list(document["volumes"])), ("lab2", ["lab2-state"]))
        self.assertEqual(service["volumes"][0], "lab2-state:/var/lib/wb")
        self.assertEqual(service["environment"]["WB_INSTANCE"], "lab2")
        self.assertEqual(service["labels"]["cc.orthrus.wb.deployment"], "server/lab2/docker")
        kept = self.generate(server, "[core.image]\nvolume = 'kept'\n")
        self.assertEqual(list(kept["volumes"]), ["kept"])  # a configured volume still wins

    def test_engines_are_named_and_checked(self):
        names = [n for n in self.d.ENGINE_NAMES if n != "auto"]
        self.assertEqual([self.d.engine_named(n).label for n in names], names)
        self.assertEqual(self.d.engine_named("podman-rootless"), Engine("podman", rootless=True))
        for bad in ("auto", "nerdctl", "docker-wsl", "docker-desktop-rootless"):
            with self.assertRaises(self.d.DeploymentError, msg=bad):
                self.d.engine_named(bad)
        with self.assertRaises(self.d.DeploymentError):
            Engine("nerdctl")
        self.assertEqual(Engine("docker").host_address(), "127.0.0.1")
        self.assertEqual(Engine("docker", rootless=True).host_address(), self.d.ROOTLESS_HOST)

    def test_the_settings_take_every_engine_name(self):
        from wb_core.settings import SettingsError, resolve
        for name in self.d.ENGINE_NAMES:
            (self.folder / "workbench.toml").write_text(f"[core.deployment]\nengine = '{name}'\n", encoding="utf-8")
            self.assertEqual(resolve(wbconfig.load(self.folder)).core["deployment"]["engine"], name)
        (self.folder / "workbench.toml").write_text("[core.deployment]\nengine = 'docker-wsl'\n", encoding="utf-8")
        with self.assertRaises(SettingsError):
            resolve(wbconfig.load(self.folder))

    def test_the_cli_follows_the_config_and_finds_podman_without_docker(self):
        (self.folder / "workbench.toml").write_text("[core.deployment]\nengine = 'podman-rootless'\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.d.engine_cli(wbconfig.load(self.folder)), ["podman"])
            self.assertEqual(compose.engine_command(wbconfig.load(self.folder)), ["podman"])
            with mock.patch.object(wbconfig, "load", side_effect=ValueError("broken")), \
                    mock.patch.object(self.d.shutil, "which", side_effect={"docker": "/usr/bin/docker"}.get):
                self.assertEqual(self.d.engine_cli(), ["docker"])  # a config that does not load: the default
            with mock.patch.object(wbconfig, "load", return_value=wbconfig.load(self.folder.parent / "none")), \
                    mock.patch.object(self.d.shutil, "which", side_effect={"podman": "/usr/bin/podman"}.get):
                self.assertEqual(self.d.engine_cli(), ["podman"])  # auto, with Podman and no Docker
        with mock.patch.dict(os.environ, {"WB_ENGINE": "docker"}):
            self.assertEqual(self.d.engine_cli(wbconfig.load(self.folder)), ["docker"])  # the environment wins

    def test_detection_takes_a_rootless_name_at_its_word_and_asks_the_rest(self):
        found = {"docker": "/usr/bin/docker", "podman": "/usr/bin/podman"}
        answers = {}
        asked = []

        def ask(argv, timeout=20):
            asked.append(argv[0])
            return answers.get(argv[0])
        with mock.patch.object(self.d, "_ask", side_effect=ask), \
                mock.patch.object(self.d.shutil, "which", side_effect=found.get), \
                mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.d.detect_engine("docker-rootless"), Engine("docker", rootless=True))
            self.assertEqual(self.d.detect_engine("podman-rootless"), Engine("podman", rootless=True))
            self.assertEqual(asked, [])  # the name said it
            answers["docker"] = '{"SecurityOptions": ["name=seccomp"]}'
            self.assertEqual(self.d.detect_engine(), Engine("docker"))
            answers["docker"] = '{"SecurityOptions": ["name=seccomp", "name=rootless"]}'
            self.assertEqual(self.d.detect_engine(), Engine("docker", rootless=True))
            del answers["docker"]
            answers["podman"] = "true"
            self.assertEqual(self.d.detect_engine(), Engine("podman", rootless=True))
            with mock.patch.dict(os.environ, {"WB_ENGINE": "podman"}):
                answers["podman"] = "false"
                self.assertEqual(self.d.detect_engine("docker"), Engine("podman"))  # the environment wins

    def test_a_workstation_keeps_its_folders_and_a_server_takes_the_machines(self):
        workstation = Deployment()
        self.assertEqual(workstation.run_folder(self.folder), self.folder / "run")
        self.assertEqual((workstation.gpu_folder(), workstation.token_mode()), (None, 0o600))
        server = Deployment("server", "lab2")
        self.assertEqual(server.run_folder(self.folder), Path("/var/lib/wb-lab2/run"))
        self.assertEqual(server.releases(), Path("/opt/wb/lab2"))
        self.assertEqual(Deployment("server").releases(), Path("/opt/wb/releases"))
        self.assertEqual(server.lab_home(), Path("/var/lib/wb-host/lab2/lab"))
        self.assertEqual((server.gpu_folder(), server.token_mode()), (Path("/var/lib/wb-gpu"), 0o640))
        for bad in (dict(kind="laptop"), dict(instance="WB"), dict(instance="a_b"), dict(instance="x" * 32)):
            with self.assertRaises(self.d.DeploymentError, msg=bad):
                Deployment(**bad)
        with mock.patch.dict(os.environ, {"WB_KIND": "server", "WB_INSTANCE": "ci"}):
            found = self.d.named()
        self.assertEqual((found.kind, found.instance), ("server", "ci"))

    def test_settings_give_a_workstation_the_users_places_and_fill_a_servers(self):
        from wb_core.settings import resolve
        home = Path(tempfile.mkdtemp())
        own = home / ".config" / "wb"
        own.mkdir(parents=True)
        (own / "workbench.toml").write_text("", encoding="utf-8")
        checkout = home / "code" / "Workbench"
        checkout.mkdir(parents=True)
        with mock.patch("pathlib.Path.home", return_value=home), mock.patch.dict(os.environ, {"HOME": str(home)}), \
                mock.patch("wb_core.settings.CHECKOUT", checkout):
            for variable in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "WB_RUN", "WB_KIND", "WB_INSTANCE"):
                os.environ.pop(variable, None)
            runner = resolve(wbconfig.load(own)).runner
            # a lab that already stands beside the checkout stays where it is: an update never moves it
            (home / "code" / "Lab").mkdir()
            kept = resolve(wbconfig.load(own)).runner
            # until the machine has one in the deployment's place
            (home / ".local" / "share" / "wb" / "lab").mkdir(parents=True)
            moved = resolve(wbconfig.load(own)).runner
        self.assertEqual(kept["lab_home"], "../Lab")
        self.assertEqual(Path(moved["lab_home"]), home / ".local" / "share" / "wb" / "lab")
        self.assertEqual(Path(runner["lab_home"]), home / ".local" / "share" / "wb" / "lab")
        self.assertEqual(Path(runner["token_file"]), own / "run" / "host.token")
        self.assertIsNone(runner.get("lease_file"))
        (self.folder / "workbench.toml").write_text("[core.deployment]\nkind = 'server'\ninstance = 'lab2'\n",
                                                   encoding="utf-8")
        runner = resolve(wbconfig.load(self.folder)).runner
        self.assertEqual(Path(runner["lab_home"]).as_posix(), "/var/lib/wb-host/lab2/lab")
        self.assertEqual(Path(runner["lease_file"]).as_posix(), "/var/lib/wb-gpu/gpu.lock")
        self.assertEqual(Path(runner["token_file"]).as_posix(), "/var/lib/wb-lab2/run/host.token")
        # A config folder elsewhere (WB_CONFIG): the runner reads the token `wb up` made beside the compose file it
        # mounts, not the one in the user's own config folder (every host routine was refused with 401).
        (self.folder / "workbench.toml").write_text("", encoding="utf-8")
        runner = resolve(wbconfig.load(self.folder)).runner
        self.assertEqual(Path(runner["token_file"]), self.folder / "run" / "host.token")

    def test_a_user_without_a_folder_of_their_own_reaches_the_servers_from_their_home_too(self):
        home, system = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        with mock.patch("pathlib.Path.home", return_value=home), mock.patch.object(wbconfig, "SYSTEM_FOLDER", system), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WB_CONFIG", None)
            os.environ.pop("XDG_CONFIG_HOME", None)
            self.assertEqual(wbconfig.default_folder(), home / ".config" / "wb")  # no server config either
            (system / "workbench.toml").write_text("", encoding="utf-8")
            self.assertEqual(wbconfig.default_folder(), system)
            (home / ".config" / "wb").mkdir(parents=True)
            self.assertEqual(wbconfig.default_folder(), home / ".config" / "wb")  # their own wins

    def test_the_host_runner_hands_routines_the_deployment_and_takes_rootless_dockers_host(self):
        from wb_core.settings import resolve
        from wb_host.runner import Runner
        runner = Runner.__new__(Runner)  # the settings it holds are resolve()'s, as `wb host serve` gives them
        (self.folder / "workbench.toml").write_text("[core.deployment]\nkind = 'server'\ninstance = 'lab2'\n"
                                                   "engine = 'podman'\n", encoding="utf-8")
        runner.settings = resolve(wbconfig.load(self.folder))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runner.deployment_env(),
                             {"WB_INSTANCE": "lab2", "WB_KIND": "server", "WB_ENGINE": "podman"})
            (self.folder / "workbench.toml").write_text("", encoding="utf-8")
            runner.settings = resolve(wbconfig.load(self.folder))
            self.assertEqual(runner.deployment_env(), {"WB_INSTANCE": "wb", "WB_KIND": "workstation"})  # no engine named
        import inspect
        from wb_host import runner as runner_module
        self.assertIn("ROOTLESS_HOST", inspect.getsource(runner_module.HostServer.__init__))


if __name__ == "__main__":
    unittest.main()
