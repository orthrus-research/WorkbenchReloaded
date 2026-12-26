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
# user.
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
    os.chmod(path, 0o600)


def write_secret_file(path: Path, value: str, mode: int = 0o600):
    """Writes a secret no one else can read while it is written: made with ``mode`` (0o640 on a server, where the
    folder's group is Workbench's clients), never wider."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode & 0o640)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(value)
    os.chmod(path, mode & 0o640)  # past the umask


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
    for value in [folders.get(key) for key in OWNED_FOLDERS]:
        if not isinstance(value, str) or not value.startswith("/"):
            continue  # empty: the default under the state volume, which the entrypoint already owns
        path = PurePosixPath(value)
        if ".." in path.parts or any(path.is_relative_to(base) for base in readonly):
            continue
        if any(path != base and path.is_relative_to(base) for base in writable) and str(path) not in owned:
            owned.append(str(path))
    return owned


def generate(config: wbconfig.Config, run: Path, deployment=None, warnings: list | None = None,
             code: Code | None = None) -> dict:
    """The compose document for this machine's deployment (wb.deployment: its kind, instance and engine). A configured
    secret whose file is missing is left out with a warning: the commands that need it show as inactive, the rest of
    Workbench runs. ``code`` is mounted read-only for the entrypoint to run (``code_source``)."""
    warnings = warnings if warnings is not None else []
    from . import deployment as deployments
    deployment = deployment or deployments.of(config)
    engine = deployment.engine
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
        volumes.append(f"{config.folder}:{CONFIG_MOUNT}:ro")
    layer_mounts = [f"{LAYERS_MOUNT}/{index}" for index in range(len(config.layers))]
    for layer, mount in zip(config.layers, layer_mounts):
        volumes.append(f"{layer}:{mount}:ro")
    for name, root in wbconfig.roots(config).items():
        host = os.path.expanduser(root["host"])
        container = wbconfig.root_mount(name, root)
        mode = root.get("mode", "ro")
        if mode not in ("ro", "rw"):
            raise ComposeError(f"paths.roots.{name}.mode must be ro or rw")
        if not Path(host).exists():
            raise ComposeError(f"paths.roots.{name}.host {host} does not exist")
        volumes.append(f"{host}:{container}:{mode}")
    if code is not None:
        volumes.append(f"{code.host}:{RELEASE_MOUNT}:ro")
    secrets = {"wb_token": {"file": str(run / "token")}}
    service_secrets = ["wb_token"]
    host_token = run / "host.token"
    if host_token.exists():
        secrets["wb_host_token"] = {"file": str(host_token)}
        service_secrets.append("wb_host_token")
    for name, entry in (config.table("secrets") or {}).items():
        host = Path(os.path.expanduser(entry["host"]))
        if not host.exists():
            warnings.append(f"secret {name}: {host} does not exist; left out (commands that need it are inactive)")
            continue
        secrets[name] = {"file": str(host)}
        service_secrets.append(name)
    service = {
        "image": image,
        # A server's unit runs the container in the foreground and restarts it; elsewhere the engine does.
        "restart": "no" if deployment.server else "unless-stopped",
        "init": True,
        "volumes": volumes,
        "secrets": [{"source": name, "target": f"{SECRETS_MOUNT}/{name}"} for name in service_secrets],
        "environment": {"WB_CONFIG": CONFIG_MOUNT, "WB_IN_CONTAINER": "1",
                        "WB_HOST_URL": f"http://{engine.host_address()}:{host_port}",
                        "WB_SECRETS_DIR": SECRETS_MOUNT, "WB_INSTANCE": deployment.instance,
                        "WB_CONFIG_LAYERS": ":".join(layer_mounts)},  # the container's own path separator
        "stop_grace_period": "2m",
        "labels": {"cc.orthrus.wb.deployment": deployment.label},
    }
    if code is not None:
        service["environment"]["WB_RELEASE"] = code.release
        if code.commit:
            service["environment"]["WB_SOURCE_COMMIT"] = code.commit
    owned = owned_dirs(config)
    if owned:
        service["environment"]["WB_OWNED_DIRS"] = ":".join(owned)  # the container's own path separator
    # Bind-mounted roots belong to whoever provisioned Workbench; the entrypoint runs Workbench as the uid that is
    # them inside the container (image/entrypoint.sh), which a rootless engine maps differently.
    uid, gid = engine.run_as(os.getuid(), os.getgid())
    service["environment"]["WB_UID"] = str(uid)
    service["environment"]["WB_GID"] = str(gid)
    if engine.name == "podman" and engine.rootless:
        # keep-id: the user is the same uid inside, so the roots stay theirs; the entrypoint still starts as root.
        service["userns_mode"] = "keep-id"
        service["user"] = "0:0"
    if engine.host_networking:
        # The host's own network, listening on its loopback only: nothing is published, and wb-host stays on
        # 127.0.0.1 too.
        service["network_mode"] = "host"
        service["environment"]["WB_API_LISTEN"] = "127.0.0.1"
        service["environment"]["WB_API_PORT"] = str(port)
    else:
        # A network of the engine's own: publish on the host's loopback only, and name the host for the container.
        service["ports"] = [f"127.0.0.1:{port}:{port}"]
        if engine.name == "docker-desktop":
            service["extra_hosts"] = ["host.docker.internal:host-gateway"]
    return {"name": deployment.instance, "services": {"wb": service}, "volumes": {volume: {}}, "secrets": secrets}


def write(config: wbconfig.Config, warnings: list | None = None, release: Path | None = None,
          deployment=None) -> tuple[Path, int]:
    from . import deployment as deployments
    deployment = deployment or deployments.of(config)
    run = wbconfig.run_folder(config)
    run.mkdir(parents=True, exist_ok=True)
    write_secret_file(run / "token", pysecrets.token_urlsafe(32), mode=deployment.token_mode())
    # The core makes the host runner's token, so it is mounted whichever starts first; on a server the runner is a
    # user of its own, who reads the run folder (the wb group) but cannot write in it.
    ensure_host_token(run, mode=deployment.token_mode())
    document = generate(config, run, deployment, warnings=warnings, code=code_source(config, release))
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


def engine_command(config: wbconfig.Config | None = None) -> list[str]:
    """The CLI of this machine's engine: the one [core.deployment] engine names, else the one on PATH. Nothing is
    asked of the engine; only ``up`` needs to know how it runs (rootless or not)."""
    from . import deployment as deployments
    return deployments.engine_cli(config)


def check_engine(deployment, config=None):
    """Refuses a deployment the container could not reach wb-host from, before anything starts, and one whose engine
    has never run end to end unless the machine's config allows it (wb.deployment.untested)."""
    from . import deployment as deployments
    if config is not None:
        for part in deployments.refuse_untested(config, deployment, "wb up"):
            print(f"wb: untested: {part}", file=sys.stderr)
    engine = deployment.engine
    if engine.name == "docker" and engine.rootless and \
            os.environ.get("DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK", "").lower() != "false":
        raise ComposeError("the engine is rootless Docker, whose containers reach the host's loopback (where wb-host "
                           "listens) only when RootlessKit allows it: set DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_"
                           "LOOPBACK=false for dockerd (systemctl --user edit docker) and in this environment, then "
                           "restart it; or use Docker as root, or Podman")


def up(config: wbconfig.Config, wait: float = 90, release: Path | None = None, foreground: bool = False) -> dict:
    """Starts the container on ``release`` (default: the release in service, else this checkout) and waits until
    it answers. ``foreground`` (a server's unit): runs the engine's compose attached, in place of this process, so
    systemd supervises the container itself."""
    from . import deployment as deployments
    if not foreground and deployments.describe(config).server:
        # A server's container is its unit's: start the unit, which runs wb up --foreground, and wait for it.
        found = deployments.describe(config)
        subprocess.run(found.systemctl("start", "wb-core"), check=True, text=True)
        return _wait_for_health(wait)
    deployment = deployments.of(config)
    try:
        check_engine(deployment, config)
    except deployments.DeploymentError as error:
        raise ComposeError(str(error)) from None
    warnings: list[str] = []
    path, port = write(config, warnings, release, deployment)
    for warning in warnings:
        print(f"wb: {warning}", file=sys.stderr)
    compose = [*deployment.engine.compose, "-f", str(path), "up", "--remove-orphans"]
    if foreground:
        sys.stdout.flush()
        os.execvp(compose[0], [*compose, "--abort-on-container-exit"])
    subprocess.run([*compose, "-d"], check=True, text=True)
    return _wait_for_health(wait)


def _wait_for_health(wait: float) -> dict:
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
    from . import deployment as deployments
    found = deployments.describe(config)
    if found.server:  # its unit stops it; a compose down beside it would be restarted by systemd
        subprocess.run(found.systemctl("stop", "wb-core"), check=True, text=True)
        return
    path = wbconfig.run_folder(config) / "compose.generated.yaml"
    if path.exists():
        subprocess.run([*engine_command(config), "compose", "-f", str(path), "down"], check=True, text=True)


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
    done = subprocess.run([*engine_command(), "image", "inspect", "--format", "{{json .Config.Labels}}", tag],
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
    command = [*engine_command(), "build", "-f", str(root / "image" / "Dockerfile"), "-t", tag]
    if tools:
        command += ["--build-arg", "TOOLS=" + ",".join(tools)]
    command += ["--label", f"{INPUTS_LABEL}={inputs_digest(root, tools)}"]
    return subprocess.run([*command, str(root)]).returncode


if __name__ == "__main__":  # pragma: no cover
    print(json.dumps(generate(wbconfig.load(), wbconfig.run_folder()), indent=2))
    sys.exit(0)
