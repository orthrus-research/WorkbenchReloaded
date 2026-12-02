"""What a machine is deployed as, so the rest of Workbench never asks the OS itself: a kind, an instance and a
container engine.

- ``kind``: ``workstation`` (one developer's desktop: the config folder's run/, the user's releases, wb-host in the
  desktop session) or ``server`` (a shared or headless Linux machine: /var/lib/wb-<instance>/run, /opt/wb/releases,
  /var/lib/wb-host/<instance>/lab and one GPU lease for every user in /var/lib/wb-gpu). Units and lifecycle for a
  server are not this module's yet: it decides the folders.
- ``instance``: the name that keeps two Workbenches on one machine apart: the compose project, the state volume
  (``<instance>-state``) and a server's folders. The default, ``wb``, is what every machine had before.
- ``engine``: the container engine and how its containers reach this machine. It is wb.platform's docker flavour
  (``desktop``: an engine in a VM; ``native``: one on this kernel; ``wsl``: on Windows, one in a WSL distro) with
  the CLI that drives it and whether it runs rootless:

  | engine                     | the core's network                   | reaches wb-host at    | Workbench runs as     |
  |----------------------------|--------------------------------------|-----------------------|-----------------------|
  | docker (native or wsl)     | the host's (``network_mode: host``)  | 127.0.0.1             | the provisioning user |
  | docker-desktop             | a VM's; published on loopback        | host.docker.internal  | the provisioning user |
  | docker-rootless            | RootlessKit's; published on loopback | 10.0.2.2              | container root (the user) |
  | podman, podman-rootless    | the host's (``network_mode: host``)  | 127.0.0.1             | the user (keep-id when rootless) |

  Docker as root, on Windows (Desktop or in WSL) and on Linux, has run. Rootless Docker and Podman follow the
  engines' documentation and have not: 10.0.2.2 is RootlessKit's documented address for the host, assumed, and
  rootless Docker reaches the host's loopback only when RootlessKit allows it
  (``DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK=false``), which compose.check_engine says.

A machine that sets no ``[core.deployment]`` is the default deployment, a workstation named ``wb`` on the engine
wb.platform finds, and is generated exactly as before: nothing this module adds appears for it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import platform

KINDS = ("workstation", "server")
ENGINE_NAMES = ("auto", "docker", "docker-rootless", "docker-desktop", "docker-wsl", "podman", "podman-rootless")
FLAVOURS = ("desktop", "native", "wsl")
INSTANCE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
DEFAULT_INSTANCE = "wb"
ROOTLESS_HOST = "10.0.2.2"  # the host as RootlessKit's slirp4netns network documents it (not yet run)
GPU_FOLDER = Path("/var/lib/wb-gpu")  # a server's one GPU lease and lanes, shared by every GPU user


class DeploymentError(Exception):
    pass


@dataclass(frozen=True)
class Engine:
    flavour: str = "native"   # desktop | native | wsl (wb.platform's docker flavours)
    cli: str = "docker"       # docker | podman
    rootless: bool = False

    def __post_init__(self):
        if self.flavour not in FLAVOURS:
            raise DeploymentError(f"engine flavour {self.flavour!r}: one of {', '.join(FLAVOURS)}")
        if self.cli not in ("docker", "podman"):
            raise DeploymentError(f"engine {self.cli!r}: docker or podman")
        if self.flavour != "native" and (self.cli != "docker" or self.rootless):
            raise DeploymentError(f"a {self.flavour} engine is Docker as root")

    @property
    def name(self) -> str:
        """The engine as [core.deployment] engine names it."""
        if self.flavour != "native":
            return f"docker-{self.flavour}"
        return f"{self.cli}{'-rootless' if self.rootless else ''}"

    @property
    def host_networking(self) -> bool:
        """Whether the core shares the host's network, so one loopback serves it, wb-host and every client. Rootless
        Docker's daemon lives in RootlessKit's namespace, whose "host" network is not the machine's."""
        if self.flavour == "desktop":
            return False
        return not (self.cli == "docker" and self.rootless)

    def host_address(self) -> str:
        """Where the core reaches wb-host, which listens on the host's loopback."""
        if self.flavour == "desktop":
            return "host.docker.internal"
        return "127.0.0.1" if self.host_networking else ROOTLESS_HOST

    def command(self) -> list[str]:
        """The engine's CLI: docker (in the WSL distro through wsl.exe for an engine there) or podman."""
        if self.cli == "podman":
            return ["podman"]
        return platform.docker_command(self.flavour)

    def compose(self) -> list[str]:
        return [*self.command(), "compose"]

    def path(self, path) -> str:
        """A host path as the engine's CLI names it (an engine in WSL: /mnt/<drive>/...)."""
        return platform.engine_path(path, self.flavour)

    def run_as(self, uid: int, gid: int) -> tuple[int, int]:
        """The uid and gid the entrypoint runs Workbench as, so what it writes in a bind-mounted root is the
        provisioning user's: rootless Docker maps that user to container root."""
        return (0, 0) if self.cli == "docker" and self.rootless else (uid, gid)


def engine_named(name: str) -> Engine:
    """The engine a [core.deployment] engine value names (not auto)."""
    table = {"docker": Engine(), "docker-rootless": Engine(rootless=True), "docker-desktop": Engine("desktop"),
             "docker-wsl": Engine("wsl"), "podman": Engine(cli="podman"),
             "podman-rootless": Engine(cli="podman", rootless=True)}
    if name not in table:
        raise DeploymentError(f"engine {name!r}: one of {', '.join(ENGINE_NAMES)}")
    return table[name]


@dataclass(frozen=True)
class Deployment:
    kind: str = "workstation"
    instance: str = DEFAULT_INSTANCE
    engine: Engine = field(default_factory=Engine)
    os: str = field(default_factory=platform.os_name)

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
    def standard(self) -> bool:
        """The deployment every machine had before this setting: a workstation named wb on Docker as root, generated
        with nothing this module adds."""
        return (self.kind, self.instance, self.engine.cli, self.engine.rootless) == \
            ("workstation", DEFAULT_INSTANCE, "docker", False)

    @property
    def label(self) -> str:
        return f"{self.kind}/{self.instance}/{self.engine.name}"

    def volume(self, configured: str = "") -> str:
        return configured or f"{self.instance}-state"

    def run_folder(self, config_folder: Path) -> Path:
        """The token, the compose file, the endpoint and the deploy records."""
        explicit = os.environ.get("WB_RUN")
        if explicit:
            return Path(explicit)
        return Path(f"/var/lib/wb-{self.instance}/run") if self.server else Path(config_folder) / "run"

    def releases(self) -> Path | None:
        """A server's releases folder; None: the workstation's own default."""
        if not self.server:
            return None
        return Path("/opt/wb/releases") if self.instance == DEFAULT_INSTANCE else Path(f"/opt/wb/{self.instance}")

    def lab_home(self) -> Path | None:
        """A server's lab home; None: the workstation's own default."""
        return Path(f"/var/lib/wb-host/{self.instance}/lab") if self.server else None

    def gpu_folder(self) -> Path | None:
        """The GPU lease's folder when the machine shares it (a server); None: under the lab home."""
        return GPU_FOLDER if self.server else None

    def token_mode(self) -> int:
        """The token's mode: the user's alone on a workstation; on a server the wb group's clients read it too."""
        return 0o640 if self.server else 0o600


def _ask(argv: list[str], timeout: float = 20) -> str | None:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def detect_engine(name: str = "auto") -> Engine:
    """The engine named (WB_ENGINE wins), else this machine's: wb.platform's docker flavour, and on Linux, whether a
    native Docker runs rootless, or Podman where Docker does not answer."""
    name = os.environ.get("WB_ENGINE") or name or "auto"
    if name != "auto":
        return engine_named(name)
    flavour = platform.profile().docker  # through profile(), which tests and callers may stand in for
    if flavour != "native":
        return Engine(flavour)
    info = _ask(["docker", "info", "--format", "{{json .SecurityOptions}}"]) if shutil.which("docker") else None
    if info is not None:
        try:
            options = json.loads(info) or []
        except ValueError:
            options = []
        return Engine(rootless=any("rootless" in str(option) for option in options))
    if shutil.which("podman"):
        return Engine(cli="podman", rootless=(_ask(["podman", "info", "--format",
                                                    "{{.Host.Security.Rootless}}"]) or "").lower() == "true")
    return Engine()


def named(kind: str = "workstation", instance: str = DEFAULT_INSTANCE, engine: Engine | None = None) -> Deployment:
    """The deployment of a kind and an instance as config names them; WB_KIND and WB_INSTANCE win."""
    return Deployment(os.environ.get("WB_KIND") or kind or "workstation",
                      os.environ.get("WB_INSTANCE") or instance or DEFAULT_INSTANCE, engine or Engine())


def _table(config) -> dict:
    core = (getattr(config, "values", None) or {}).get("core") or {}
    return core.get("deployment") or {}


def of(config, engine: Engine | None = None) -> Deployment:
    """The deployment a config describes, asking the engine what it is unless ``engine`` is given."""
    table = _table(config)
    return named(table.get("kind") or "workstation", table.get("instance") or DEFAULT_INSTANCE,
                 engine or detect_engine(str(table.get("engine") or "auto")))


def describe(config) -> Deployment:
    """``of`` without asking the engine anything: for what needs the kind, the instance and the folders only."""
    return of(config, engine=Engine())


def engine_cli(config=None) -> list[str]:
    """The engine's CLI without asking the engine anything: the one WB_ENGINE or [core.deployment] engine names (the
    config read here when none is given), else wb.platform's docker command, or podman on a Linux machine that has
    it and no docker. For what only runs the CLI (the sandbox, an image build and inspect, a backup); rootless or
    not, the CLI is the same."""
    named_engine = os.environ.get("WB_ENGINE")
    if not named_engine:
        if config is None:
            from . import config as wbconfig
            try:
                config = wbconfig.load()
            except Exception:  # noqa: BLE001 - a config that does not load names no engine; the default stands
                config = None
        named_engine = str(_table(config).get("engine") or "auto")
    if named_engine != "auto":
        return engine_named(named_engine).command()
    if platform.os_name() == "linux" and not shutil.which("docker") and shutil.which("podman"):
        return ["podman"]
    return platform.docker_command()
