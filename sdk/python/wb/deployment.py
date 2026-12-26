"""What kind of Linux machine Workbench is deployed on, so the rest of Workbench never asks the OS itself.

A deployment has three parts:

- ``kind``: ``workstation`` (one developer at a desktop: the user's own folders and ``systemd --user`` units, game
  sessions on the desktop's display) or ``server`` (a shared or headless machine: /etc, /var/lib and /opt, system
  units, game sessions on a headless display of their own, one GPU lease for every user).
- ``instance``: the name that keeps two Workbenches on one machine apart: the compose project, the state volume
  (``<instance>-state``), the unit instances and the server's folders.
- ``engine``: the container engine and how its containers reach this machine:

  | engine            | the core's network                  | reaches wb-host at          | runs Workbench as     |
  |-------------------|-------------------------------------|-----------------------------|-----------------------|
  | docker            | the host's (``network_mode: host``) | 127.0.0.1                   | the provisioning user |
  | docker, rootless  | its own; port published on loopback | 10.0.2.2 (RootlessKit host) | container root = user |
  | podman            | the host's (``network_mode: host``) | 127.0.0.1                   | the user (keep-id)    |
  | docker-desktop    | a VM's; port published on loopback  | host.docker.internal        | 1000                  |

  A rootless engine maps container root to the user who runs it, so Workbench runs as root there (still dropping every
  capability but those that start and stop a step user, as image/entrypoint.sh does) and the step users' uids fall in
  the user's subordinate range. Rootless Docker reaches the host's loopback only when RootlessKit allows it
  (``DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK=false``); compose.check_engine says so.

  Only Docker as root has run end to end. The rootless rows and Podman follow the engines' documentation and are
  not yet run: 10.0.2.2 is the host address RootlessKit's slirp4netns network documents, assumed, not observed.
  Neither has a server's system units (wb_host.units: the core, a headless Xorg or Xvfb display and the host
  runner), which pass ``systemd-analyze verify`` but have never been installed. ``untested`` names what a deployment
  would use of these, and ``wb up`` and ``wb host install --yes`` refuse it, saying which part has not run, unless
  the machine's config says ``[core.deployment] untested = true``. tests/test_linux_smoke.py runs the tested path
  (Docker as root, a workstation) end to end.

The kind and instance come from ``[core.deployment]`` (``WB_KIND`` and ``WB_INSTANCE`` win); the engine is found by
asking the CLIs, unless ``[core.deployment] engine`` or ``WB_ENGINE`` names one (ENGINE_NAMES). A plain name
(``docker``, ``podman``) still asks that engine whether it runs rootless; ``docker-rootless`` and
``podman-rootless`` say so themselves, and nothing is asked.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

KINDS = ("workstation", "server")
ENGINES = ("docker", "podman", "docker-desktop")
# What [core.deployment] engine and WB_ENGINE may say: an engine, or one said to run rootless.
ENGINE_NAMES = ("auto", "docker", "docker-rootless", "docker-desktop", "podman", "podman-rootless")
INSTANCE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
DEFAULT_INSTANCE = "wb"
ROOTLESS_HOST = "10.0.2.2"  # the host as RootlessKit's slirp4netns network documents it (not yet run)
# The parts of a deployment that follow documentation only and have never run on a machine, with what is assumed.
UNTESTED = {
    "docker-rootless": "rootless Docker (its 10.0.2.2 host address and RootlessKit's loopback are assumed, not seen)",
    "podman": "Podman (host networking and keep-id follow its documentation)",
    "podman-rootless": "rootless Podman (host networking and keep-id follow its documentation)",
    "docker-desktop": "Docker Desktop on Linux (its VM network and host.docker.internal)",
    "server": "a server's system units (wb-core, wb-display and wb-host@<instance>: verified, never installed)",
    "xorg": "a headless Xorg display on the GPU for a server's sessions",
    "xvfb": "a headless Xvfb display for a server's sessions",
}
SERVER_CONFIG = Path("/etc/wb")
GPU_FOLDER = Path("/var/lib/wb-gpu")  # the server's one GPU lease and lanes, shared by every GPU user


class DeploymentError(Exception):
    pass


@dataclass(frozen=True)
class Engine:
    name: str              # docker | podman | docker-desktop
    rootless: bool = False

    def __post_init__(self):
        if self.name not in ENGINES:
            raise DeploymentError(f"unknown engine {self.name!r} (known: {', '.join(ENGINES)})")

    @property
    def label(self) -> str:
        return f"{self.name}{'-rootless' if self.rootless else ''}"

    @property
    def command(self) -> list[str]:
        """The engine's CLI."""
        return ["podman"] if self.name == "podman" else ["docker"]

    @property
    def compose(self) -> list[str]:
        return [*self.command, "compose"]

    @property
    def host_networking(self) -> bool:
        """Whether the core shares the host's network, so one loopback serves it, wb-host and every client. Rootless
        Docker's daemon lives in RootlessKit's namespace, whose "host" network is not the machine's."""
        if self.name == "docker-desktop":
            return False
        return not (self.name == "docker" and self.rootless)

    def host_address(self) -> str:
        """Where the core reaches wb-host, which listens on the host's loopback."""
        if self.host_networking:
            return "127.0.0.1"
        return "host.docker.internal" if self.name == "docker-desktop" else ROOTLESS_HOST

    def run_as(self, uid: int, gid: int) -> tuple[int, int]:
        """The uid and gid the entrypoint runs Workbench as, so that what it writes in a bind-mounted root is the
        provisioning user's. Rootless Docker maps that user to container root."""
        if self.name == "docker" and self.rootless:
            return 0, 0
        if self.name == "docker-desktop":
            return 1000, 1000
        return uid, gid


@dataclass(frozen=True)
class Deployment:
    kind: str = "workstation"
    instance: str = DEFAULT_INSTANCE
    engine: Engine = Engine("docker")

    def __post_init__(self):
        if self.kind not in KINDS:
            raise DeploymentError(f"[core.deployment] kind = {self.kind!r}: one of {', '.join(KINDS)}")
        if not INSTANCE.match(self.instance):
            raise DeploymentError(f"[core.deployment] instance = {self.instance!r}: lower-case letters, digits and "
                                  "-, starting with a letter, at most 31")

    @property
    def server(self) -> bool:
        return self.kind == "server"

    @property
    def label(self) -> str:
        """What the compose file records of it (cc.orthrus.wb.deployment)."""
        return f"{self.kind}/{self.instance}/{self.engine.label}"

    def volume(self, configured: str = "") -> str:
        return configured or f"{self.instance}-state"

    @property
    def scope(self) -> list[str]:
        """systemctl's scope for this deployment's units."""
        return [] if self.server else ["--user"]

    def unit(self, name: str) -> str:
        """A unit's name: the server's are instances of a template (wb-core@<instance>.service)."""
        return f"{name}@{self.instance}.service" if self.server else f"{name}.service"

    def systemctl(self, action: str, part: str) -> list[str]:
        """The systemctl command that does ``action`` to one of this deployment's units (wb-core, wb-host)."""
        return ["systemctl", *self.scope, action, self.unit(part)]

    def unit_file(self, part: str) -> Path:
        """Where the unit of ``part`` is installed: the user's units on a workstation, the system's on a server."""
        if self.server:
            return Path("/etc/systemd/system") / self.unit(part)
        return _xdg("XDG_CONFIG_HOME", ".config") / "systemd" / "user" / self.unit(part)

    def state_home(self) -> Path:
        """Where the server keeps what is not in the engine's volume: /var/lib/wb-<instance>."""
        return Path(f"/var/lib/wb-{self.instance}")

    def run_folder(self, config_folder: Path) -> Path:
        """The token, the compose file, the endpoint and the deploy records."""
        explicit = os.environ.get("WB_RUN")
        if explicit:
            return Path(explicit)
        return self.state_home() / "run" if self.server else Path(config_folder) / "run"

    def releases(self) -> Path:
        if self.server:
            return Path("/opt/wb/releases") if self.instance == DEFAULT_INSTANCE else Path(f"/opt/wb/{self.instance}")
        return _xdg("XDG_DATA_HOME", ".local/share") / "wb" / "releases"

    def lab_home(self) -> Path:
        if self.server:
            return Path(f"/var/lib/wb-host/{self.instance}/lab")
        return _xdg("XDG_DATA_HOME", ".local/share") / "wb" / "lab"

    def gpu_folder(self) -> Path | None:
        """The GPU lease's folder when the machine shares it (a server); None: under the lab home."""
        return GPU_FOLDER if self.server else None

    def token_mode(self) -> int:
        """The token's mode: the user's alone on a workstation; on a server the ``wb`` group's clients read it too."""
        return 0o640 if self.server else 0o600


def _xdg(variable: str, fallback: str) -> Path:
    value = os.environ.get(variable)
    return Path(value) if value else Path.home() / fallback


def _ask(argv: list[str], timeout: float = 20) -> str | None:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def engine_named(name: str) -> Engine:
    """The engine a [core.deployment] engine value names (not auto), asking it nothing: rootless only when the name
    says so."""
    if name == "auto" or name not in ENGINE_NAMES:
        raise DeploymentError(f"engine {name!r}: one of {', '.join(ENGINE_NAMES)}")
    rootless = name.endswith("-rootless")
    return Engine(name.removesuffix("-rootless"), rootless)


def detect_engine(name: str = "auto") -> Engine:
    """The engine named (``WB_ENGINE`` wins), else the one this machine has: docker if its CLI answers, else podman.
    Rootless is asked of the engine itself, unless the name says it."""
    name = os.environ.get("WB_ENGINE") or name or "auto"
    if name not in ENGINE_NAMES:
        raise DeploymentError(f"engine {name!r}: one of {', '.join(ENGINE_NAMES)}")
    if name.endswith("-rootless"):
        return engine_named(name)
    if name in ("auto", "docker", "docker-desktop") and (name != "auto" or shutil.which("docker")):
        info = _ask(["docker", "info", "--format", "{{json .}}"])
        try:
            found = json.loads(info) if info else {}
        except ValueError:
            found = {}
        found = found if isinstance(found, dict) else {}
        if "Docker Desktop" in str(found.get("OperatingSystem", "")):
            return Engine("docker-desktop")
        rootless = any("rootless" in str(option) for option in found.get("SecurityOptions") or [])
        if name != "auto" or found:
            return Engine("docker", rootless)
    if name in ("auto", "podman") and (name != "auto" or shutil.which("podman")):
        answer = _ask(["podman", "info", "--format", "{{.Host.Security.Rootless}}"])
        return Engine("podman", (answer or "").lower() == "true")
    if name == "auto":
        raise DeploymentError("no container engine answers here: install Docker or Podman, or name one with "
                              "[core.deployment] engine")
    return Engine(name)


def named(kind: str = "workstation", instance: str = DEFAULT_INSTANCE, engine: Engine | None = None) -> Deployment:
    """The deployment of a kind and an instance as config names them; WB_KIND and WB_INSTANCE win."""
    return Deployment(os.environ.get("WB_KIND") or kind or "workstation",
                      os.environ.get("WB_INSTANCE") or instance or DEFAULT_INSTANCE, engine or Engine("docker"))


def untested(deployment: "Deployment", headless: str | None = None) -> list[str]:
    """What of ``deployment`` has never run end to end (UNTESTED), in the order it is used; empty for Docker as root
    on a workstation. ``headless`` is a server's display (``[runner] headless``)."""
    found = []
    if deployment.engine.label in UNTESTED:
        found.append(UNTESTED[deployment.engine.label])
    if deployment.server:
        found.append(UNTESTED["server"])
        if headless in UNTESTED:
            found.append(UNTESTED[headless])
    return found


def refuse_untested(config, deployment: "Deployment", action: str, headless: str | None = None):
    """Raises DeploymentError naming what of the deployment has not run, unless [core.deployment] untested = true;
    returns the list (for a warning) when the machine opted in."""
    found = untested(deployment, headless)
    if found and _table(config).get("untested") is not True:
        raise DeploymentError(
            f"{action} would use what has never run end to end: {'; '.join(found)}. Only Docker as root on a "
            "workstation is tested. Set [core.deployment] untested = true in this machine's config to run it "
            "anyway, and report what you see; or use Docker as root")
    return found


def _table(config) -> dict:
    core = (getattr(config, "values", None) or {}).get("core") or {}
    return core.get("deployment") or {}


def engine_cli(config=None) -> list[str]:
    """The engine's CLI without asking the engine anything: the one WB_ENGINE or [core.deployment] engine names (the
    config read here when none is given), else docker's when it is on PATH, else podman's. For what only runs the
    CLI (the sandbox, an image build and inspect, a backup), whose arguments the two take alike; rootless or not,
    the CLI is the same."""
    name = os.environ.get("WB_ENGINE")
    if not name:
        if config is None:
            from . import config as wbconfig
            try:
                config = wbconfig.load()
            except Exception:  # noqa: BLE001 - a config that does not load names no engine; the default stands
                config = None
        name = str(_table(config).get("engine") or "auto")
    if name != "auto":
        return engine_named(name).command
    return ["docker"] if shutil.which("docker") or not shutil.which("podman") else ["podman"]


def of(config, engine: Engine | None = None) -> Deployment:
    """The deployment a config folder describes; the environment's WB_KIND, WB_INSTANCE and WB_ENGINE win. The engine
    is asked for only when ``engine`` is not given."""
    table = _table(config)
    return named(table.get("kind") or "workstation", table.get("instance") or DEFAULT_INSTANCE,
                 engine or detect_engine(str(table.get("engine") or "auto")))


def describe(config) -> Deployment:
    """``of`` without asking the engine anything: for what needs the kind, the instance and the folders only."""
    return of(config, engine=Engine("docker"))
