"""``wb up``: the compose file is generated from the config folder (spec S9), so the published port, the
mounts and the secrets can never drift from the config.

- The API is published on 127.0.0.1 only; anything wider is refused (D3).
- A fresh token is written at every ``wb up`` to ``run/token`` (user-only) and mounted read-only (D14).
- Roots become bind mounts (``ro`` or ``rw``). The config folder, its shared layers and every secret are mounted
  under one private folder, /run/wb (PRIVATE), which the entrypoint gives to Workbench's user alone: a check's steps
  run as a user of their own and cannot reach a token, a secret or the config through it.
- State lives in a named volume (D22).
- The image carries no Workbench code. The code the container runs is mounted read-only at /opt/wb/release: the
  release in service (or the one wb deploy starts), whose first start copies it into the state volume, else this
  checkout, read in place (image/code.sh). So the image is rebuilt only when its own inputs change
  (``image_inputs``); its label records their digest, which wb deploy compares.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import secrets as pysecrets
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import config as wbconfig

DEFAULT_PORT = 7377
HOST_PORT = 7378  # wb-host's, unless [runner] port says otherwise
STATE = "/var/lib/wb"
# The folders Workbench itself writes under [paths] out, as container paths: the entrypoint gives each to Workbench's
# user. The old [modules.toolchain] pin_cache is still one of them for this release (see wbconfig.OLD_FOLDER_KEYS).
OWNED_FOLDERS = ("pin_cache", "records", "store")
RELEASE_MOUNT = "/opt/wb/release"  # the code the container runs, read-only (image/code.sh)
# What only Workbench may read, under one folder the entrypoint makes 700 (image/entrypoint.sh): the config folder,
# its shared layers and the secrets. Mounted files keep the drive's modes (on a Windows drive, everyone may read
# them), so the folder above them is what keeps a check's steps out.
PRIVATE = "/run/wb"
CONFIG_MOUNT = f"{PRIVATE}/config"
LAYERS_MOUNT = f"{PRIVATE}/layers"
SECRETS_MOUNT = f"{PRIVATE}/secrets"
INPUTS_LABEL = "cc.orthrus.wb.inputs"  # the digest of the inputs an image was built from


class ComposeError(Exception):
    pass


def repo_root() -> Path | None:
    explicit = os.environ.get("WB_REPO")
    if explicit:
        return Path(explicit)
    candidate = Path(__file__).resolve().parents[3]
    return candidate if (candidate / "image" / "Dockerfile").exists() else None


@dataclass
class Code:
    """The Workbench code a container runs: a host folder, mounted read-only at RELEASE_MOUNT."""
    host: Path
    release: str = ""  # its release name, copied into the state volume at first start; "" for a checkout
    commit: str = ""   # a checkout's commit (a release names its own in RELEASE.json)


def code_source(config: wbconfig.Config, release: Path | None = None) -> Code | None:
    """What the container should run: ``release`` (wb deploy names the one it starts), else the release in service,
    else this checkout read in place (a machine with no release yet), else None (only an image with code inside
    could start)."""
    if release is None:
        from . import releases
        try:
            release = releases.serving(config)
        except (OSError, RuntimeError):
            release = None
    if release is not None:
        return Code(Path(release), Path(release).name)
    root = repo_root()
    if root is None or not (root / "core" / "wb_core").is_dir():
        return None
    from wb_core.identity import source_commit
    return Code(root, "", source_commit(root) or "")


def restrict(path: Path):
    """Makes a file readable by the current user only."""
    if os.name == "nt":
        user = os.environ.get("USERNAME") or getpass.getuser()
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                       capture_output=True, check=False)
    else:
        os.chmod(path, 0o600)


def write_secret_file(path: Path, value: str, mode: int = 0o600):
    """Writes a secret file the current user alone may read, or (``mode`` 0o640, a server's token) its group too."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    path.write_text(value, encoding="ascii")
    if mode == 0o600:
        restrict(path)
    else:
        os.chmod(path, mode)


def ensure_host_token(run: Path, mode: int = 0o600) -> Path:
    path = run / "host.token"
    if not path.exists():
        write_secret_file(path, pysecrets.token_urlsafe(32), mode=mode)
    return path


def owned_dirs(config: wbconfig.Config) -> list[str]:
    """The folders of OWNED_FOLDERS inside an rw root or the state volume: never a root itself, and nothing under a
    ro root. A folder made on the host, or by root, does not belong to the user Workbench runs as, so a job could not
    write there; the entrypoint, still root, makes each one and gives it and its contents to that user (WB_OWNED_DIRS)."""
    writable, readonly = [PurePosixPath(STATE)], []
    for name, root in wbconfig.roots(config).items():
        mount = PurePosixPath(wbconfig.root_mount(name, root))
        (writable if root.get("mode", "ro") == "rw" else readonly).append(mount)
    owned = []
    folders = wbconfig.folders(config, container=True)
    for value in [folders.get(key) for key in OWNED_FOLDERS] + [config.get("modules.toolchain.pin_cache")]:
        if not isinstance(value, str) or not value.startswith("/"):
            continue  # empty: the default under the state volume, which the entrypoint already owns
        path = PurePosixPath(value)
        if ".." in path.parts or any(path.is_relative_to(base) for base in readonly):
            continue
        if any(path != base and path.is_relative_to(base) for base in writable) and str(path) not in owned:
            owned.append(str(path))
    return owned


def _deployment(config: wbconfig.Config, given=None):
    """The deployment to generate for: ``given`` itself, a wb.platform Profile's engine (the deployment the config
    describes, on that engine), else the config's deployment on this machine's engine."""
    from . import deployment as deployments
    if given is None:
        return deployments.of(config)
    if isinstance(given, deployments.Deployment):
        return given
    found = deployments.describe(config)
    return deployments.Deployment(found.kind, found.instance, deployments.Engine(given.docker), os=given.os)


def generate(config: wbconfig.Config, run: Path, profile=None, warnings: list | None = None,
             code: Code | None = None, deployment=None) -> dict:
    """The compose document for this machine's deployment (wb.deployment: its kind, instance and engine; a wb.platform
    Profile, as ``profile``, stands for the default deployment on that engine). A configured secret whose file is
    missing is left out with a warning: the commands that need it show as inactive, the rest of Workbench runs.
    ``code`` is mounted read-only for the entrypoint to run (``code_source``). The default deployment (no
    [core.deployment]) is generated exactly as before the setting existed."""
    warnings = warnings if warnings is not None else []
    deployment = _deployment(config, deployment or profile)
    engine = deployment.engine.path  # a host path as the engine names it (an engine in WSL: /mnt/<drive>/...)

    core = config.table("core")
    api = core.get("api", {}) if isinstance(core.get("api"), dict) else {}
    port = int(api.get("port", DEFAULT_PORT))
    publish = api.get("publish", "127.0.0.1")
    if publish not in ("127.0.0.1", "localhost", "::1"):
        raise ComposeError(f"core.api.publish = {publish!r}: Workbench is published on loopback only (D3)")
    host_port = int(config.get("runner.port") or HOST_PORT)
    image = (core.get("image") or {}).get("name", "wb-core:dev")
    volume = deployment.volume((core.get("image") or {}).get("volume", ""))
    volumes = [f"{volume}:{STATE}"]
    if config.folder:
        volumes.append(f"{engine(config.folder)}:{CONFIG_MOUNT}:ro")
    layer_mounts = [f"{LAYERS_MOUNT}/{index}" for index in range(len(config.layers))]
    for layer, mount in zip(config.layers, layer_mounts):
        volumes.append(f"{engine(layer)}:{mount}:ro")
    for name, root in wbconfig.roots(config).items():
        host = os.path.expanduser(root["host"])
        container = wbconfig.root_mount(name, root)
        mode = root.get("mode", "ro")
        if mode not in ("ro", "rw"):
            raise ComposeError(f"paths.roots.{name}.mode must be ro or rw")
        if not Path(host).exists():
            raise ComposeError(f"paths.roots.{name}.host {host} does not exist")
        volumes.append(f"{engine(host)}:{container}:{mode}")
    if code is not None:
        volumes.append(f"{engine(code.host)}:{RELEASE_MOUNT}:ro")
    secrets = {"wb_token": {"file": engine(run / "token")}}
    service_secrets = ["wb_token"]
    host_token = run / "host.token"
    if host_token.exists():
        secrets["wb_host_token"] = {"file": engine(host_token)}
        service_secrets.append("wb_host_token")
    for name, entry in (config.table("secrets") or {}).items():
        host = Path(os.path.expanduser(entry["host"]))
        if not host.exists():
            warnings.append(f"secret {name}: {host} does not exist; left out (commands that need it are inactive)")
            continue
        secrets[name] = {"file": engine(host)}
        service_secrets.append(name)
    service = {
        "image": image,
        "restart": "unless-stopped",
        "init": True,
        "volumes": volumes,
        "secrets": [{"source": name, "target": f"{SECRETS_MOUNT}/{name}"} for name in service_secrets],
        "environment": {"WB_CONFIG": CONFIG_MOUNT, "WB_IN_CONTAINER": "1",
                        "WB_HOST_URL": f"http://{deployment.engine.host_address()}:{host_port}",
                        "WB_SECRETS_DIR": SECRETS_MOUNT,
                        "WB_CONFIG_LAYERS": ":".join(layer_mounts)},  # the container's own path separator
        "stop_grace_period": "2m",
        "labels": {"cc.orthrus.wb.profile": f"{deployment.os}/{deployment.engine.flavour}"},
    }
    if not deployment.standard:
        # Only a machine that sets [core.deployment] gets these: the default one is generated as before.
        service["labels"]["cc.orthrus.wb.deployment"] = deployment.label
        service["environment"]["WB_INSTANCE"] = deployment.instance
    if code is not None:
        service["environment"]["WB_RELEASE"] = code.release
        if code.commit:
            service["environment"]["WB_SOURCE_COMMIT"] = code.commit
    owned = owned_dirs(config)
    if owned:
        service["environment"]["WB_OWNED_DIRS"] = ":".join(owned)  # the container's own path separator
    if deployment.os == "linux" and hasattr(os, "getuid"):
        # Bind-mounted roots belong to this user; the image's entrypoint runs Workbench as the uid that is them inside
        # the container (image/entrypoint.sh), which rootless Docker maps to container root.
        uid, gid = deployment.engine.run_as(os.getuid(), os.getgid())
        service["environment"]["WB_UID"] = str(uid)
        service["environment"]["WB_GID"] = str(gid)
    if deployment.engine.cli == "podman" and deployment.engine.rootless:
        # keep-id: the user is the same uid inside, so the roots stay theirs; the entrypoint still starts as root.
        service["userns_mode"] = "keep-id"
        service["user"] = "0:0"
    if deployment.engine.host_networking:
        # A native Linux engine, or one in WSL whose mirrored networking shares Windows' loopback: share the
        # host's network and listen on its loopback only. Nothing is published, and wb-host stays on 127.0.0.1 too.
        service["network_mode"] = "host"
        service["environment"]["WB_API_LISTEN"] = "127.0.0.1"
        service["environment"]["WB_API_PORT"] = str(port)
    else:
        # A network of the engine's own: publish on the host's loopback only. Docker Desktop names the host's
        # loopback host.docker.internal; rootless Docker reaches it at RootlessKit's address.
        service["ports"] = [f"127.0.0.1:{port}:{port}"]
        if deployment.engine.flavour == "desktop":
            service["extra_hosts"] = ["host.docker.internal:host-gateway"]
    return {"name": deployment.instance, "services": {"wb": service}, "volumes": {volume: {}}, "secrets": secrets}


def write(config: wbconfig.Config, warnings: list | None = None, release: Path | None = None,
          deployment=None) -> tuple[Path, int]:
    deployment = _deployment(config, deployment)
    run = wbconfig.run_folder(config)
    run.mkdir(parents=True, exist_ok=True)
    write_secret_file(run / "token", pysecrets.token_urlsafe(32), mode=deployment.token_mode())
    # The host runner's token is made here, not only by `wb host serve`: the compose file mounts it only if it is
    # there, so a core started before its runner had none, and every host routine was refused with 401.
    ensure_host_token(run, mode=deployment.token_mode())
    document = generate(config, run, warnings=warnings, code=code_source(config, release), deployment=deployment)
    service = document["services"]["wb"]
    if service.get("network_mode") == "host":
        if service["environment"].get("WB_API_LISTEN") != "127.0.0.1":
            raise ComposeError("host networking must listen on 127.0.0.1 only")
        port = int(service["environment"]["WB_API_PORT"])
    else:
        port = int(service["ports"][0].split(":")[1])
        for mapping in service["ports"]:
            if not mapping.startswith(("127.0.0.1:", "[::1]:")):
                raise ComposeError(f"refusing to publish {mapping}: loopback only")
    path = run / "compose.generated.yaml"
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")  # JSON is valid YAML
    (run / "endpoint.json").write_text(json.dumps({"url": f"http://127.0.0.1:{port}"}), encoding="utf-8")
    return path, port


def docker(*args: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    from . import deployment as deployments
    return subprocess.run([*deployments.engine_cli(), *args], check=check, text=True, capture_output=capture)


def check_engine(given=None):
    """Refuses an engine the container could not reach wb-host from. One in WSL needs mirrored networking, without
    which the distro's 127.0.0.1 is not Windows' and the host runner is out of reach; rootless Docker reaches the
    host's loopback only when RootlessKit allows it. ``given``: a wb.deployment Deployment or a wb.platform
    Profile (default: this machine's)."""
    from . import deployment as deployments
    from . import platform
    if given is None:
        engine = deployments.detect_engine()
    elif isinstance(given, deployments.Deployment):
        engine = given.engine
    else:
        engine = deployments.Engine(given.docker)
    if engine.flavour == "wsl":
        mode = platform.wsl_networking()
        if mode != "mirrored":
            raise ComposeError(f"the engine runs in WSL with {mode or 'unknown'} networking; Workbench needs mirrored "
                               "networking there (networkingMode=mirrored under [wsl2] in .wslconfig, then wsl "
                               "--shutdown) so that the container and wb-host share one loopback")
    if engine.cli == "docker" and engine.rootless and \
            os.environ.get("DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK", "").lower() != "false":
        raise ComposeError("the engine is rootless Docker, whose containers reach the host's loopback (where wb-host "
                           "listens) only when RootlessKit allows it: set DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_"
                           "LOOPBACK=false for dockerd (systemctl --user edit docker) and in this environment, then "
                           "restart it; or use Docker as root, or Podman")


def up(config: wbconfig.Config, wait: float = 90, release: Path | None = None) -> dict:
    """Starts the container on ``release`` (default: the release in service, else this checkout) and waits until
    it answers."""
    deployment = _deployment(config)
    check_engine(deployment)
    warnings: list[str] = []
    path, port = write(config, warnings, release, deployment)
    for warning in warnings:
        print(f"wb: {warning}", file=sys.stderr)
    subprocess.run([*deployment.engine.compose(), "-f", deployment.engine.path(path), "up", "-d", "--remove-orphans"],
                   check=True, text=True)
    from .client import Client, WbError
    client = Client()
    deadline = time.time() + wait
    last = None
    while time.time() < deadline:
        try:
            return client.health()
        except WbError as error:
            last = error
            time.sleep(1)
    raise ComposeError(f"Workbench did not answer within {wait:.0f} s: {last}")


def down(config: wbconfig.Config):
    path = wbconfig.run_folder(config) / "compose.generated.yaml"
    if path.exists():
        engine = _deployment(config).engine
        subprocess.run([*engine.compose(), "-f", engine.path(path), "down"], check=True, text=True)


def image_inputs(root: Path) -> list[Path]:
    """The files an image is built from, relative to ``root`` (a checkout or a release): the image folder (the
    Dockerfile, the entrypoint and code script, the pinned package, JDK and tool lists), every other source a COPY or
    ADD in the Dockerfile names, and .dockerignore. The image installs no Python requirements; a requirements file it
    ever copies is one of those sources. Workbench's own code is not an input: it runs from a release."""
    found: set[Path] = set()

    def add(path: Path):
        if path.is_dir():
            found.update(p.relative_to(root) for p in path.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        elif path.is_file():
            found.add(path.relative_to(root))

    add(root / "image")
    add(root / ".dockerignore")
    dockerfile = root / "image" / "Dockerfile"
    text = dockerfile.read_text(encoding="utf-8") if dockerfile.is_file() else ""
    for line in text.replace("\\\n", " ").splitlines():
        words = line.split()
        if not words or words[0].upper() not in ("COPY", "ADD") or any(w.startswith("--from") for w in words[1:]):
            continue  # not a copy, or one from another stage of this file
        for source in [w for w in words[1:-1] if not w.startswith("--")]:
            for path in (root.glob(source) if any(c in source for c in "*?[") else [root / source]):
                add(path)
    return sorted(found, key=lambda p: p.as_posix())


def inputs_digest(root: Path, tools: list[str] | None = None) -> str:
    """SHA-256 over the image's inputs (each path and its bytes, as Docker copies them) and the tools built in."""
    digest = hashlib.sha256()
    for relative in image_inputs(root):
        digest.update(relative.as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256((root / relative).read_bytes()).hexdigest().encode("ascii") + b"\n")
    digest.update(("tools=" + ",".join(sorted(tools or []))).encode("utf-8"))
    return digest.hexdigest()


def image_label(tag: str) -> str | None:
    """The inputs digest the image ``tag`` was built from: None when there is no such image, "" when it records
    none (an image from before the label)."""
    from . import platform
    from . import deployment as deployments
    done = subprocess.run([*deployments.engine_cli(), "image", "inspect", "--format", "{{json .Config.Labels}}", tag],
                          capture_output=True, text=True)
    if done.returncode != 0:
        return None
    try:
        labels = json.loads(done.stdout.strip() or "null") or {}
    except ValueError:
        labels = {}
    return str(labels.get(INPUTS_LABEL) or "")


def build_reason(tag: str, digest: str, label: str | None) -> str | None:
    """Why the image must be built, or None when the image ``tag`` was built from these inputs (``label``, from
    ``image_label``)."""
    if label is None:
        return f"there is no image {tag}"
    if not label:
        return f"the image {tag} records no inputs digest (it was built with Workbench's code inside)"
    if label != digest:
        return f"the image's inputs changed (built from {label[:12]}, now {digest[:12]})"
    return None


def build(tag: str = "wb-core:dev", tools: list[str] | None = None, root: Path | None = None) -> int:
    """Builds the image from ``root`` (default: this checkout), labelled with its inputs' digest; ``tools`` names
    optional tools image/pins.toml pins ([tool.<name>]) to build in."""
    root = root or repo_root()
    if root is None:
        raise ComposeError("wb build needs a Workbench checkout (set WB_REPO)")
    tools = list(tools or [])
    if tools:
        import tomllib
        pinned = tomllib.loads((root / "image" / "pins.toml").read_text(encoding="utf-8")).get("tool") or {}
        unknown = [name for name in tools if name not in pinned]
        if unknown:
            raise ComposeError(f"[core.image] tools names {unknown[0]}, which image/pins.toml does not pin "
                               f"(pinned: {', '.join(sorted(pinned)) or 'none'})")
    from . import platform
    dockerfile = platform.engine_path(root / "image" / "Dockerfile")
    from . import deployment as deployments
    command = [*deployments.engine_cli(), "build", "-f", dockerfile, "-t", tag]
    if tools:
        command += ["--build-arg", "TOOLS=" + ",".join(tools)]
    command += ["--label", f"{INPUTS_LABEL}={inputs_digest(root, tools)}"]
    return subprocess.run([*command, platform.engine_path(root)]).returncode


if __name__ == "__main__":  # pragma: no cover
    print(json.dumps(generate(wbconfig.load(), wbconfig.default_folder() / "run"), indent=2))
    sys.exit(0)
