"""ci.sandbox-run: a commit from a source Workbench does not trust (a pull request from a fork) checked in a throwaway
container, by the checks of a base commit, with nothing of Workbench's within its reach.

ci.run's steps run in Workbench's worker, which reads the machine's config and secrets and writes the Store and CI's
records. A check is the project's own code, so a commit from outside run there could forge a pass or read a key. This
command keeps every trusted step for itself and gives the commit's code only a container that holds nothing:

- The checks come from ``base``: its checks file (project.toml) is read from the base commit and
  given to the engine. The commit's own jobs file is never read, so changing it cannot narrow what it is judged by.
- The commit is fetched into a mirror of the project's remote that only this command writes; no checkout of the
  person's is touched. It is cloned plainly into a work folder, and the tree the verdict names is read there, by this
  command, before anything runs.
- The container mounts the clone (copied into a volume of the run's own, as its home is one), the base's jobs file
  (read-only), an output folder and Workbench's release (read-only, for the engine), and nothing else: no state,
  config, secrets, Store or records. The volumes are removed with the run. It runs as
  nobody, with every capability dropped, no new privileges, a read-only root, memory, CPU and process limits, and a
  hard time limit.
- Its network is an internal one of its own, with an isolated gateway: this machine has no address on it, and a
  network that came out with one is refused. The one way out is an egress proxy on that network (egress.py) that
  allows only ``[modules.ci] sandbox_hosts`` and the project's own ``sandbox_hosts`` by name, and refuses an address that is not public once resolved, so
  neither the daemon, the host runner nor the local network answers.
- The verdict is the engine's document, read strictly (size, shape, only the base's checks) and held against the
  container's exit code. It is kept in the controller's own folder by tree and base, never in the Store or CI's
  records, so a landing and the push gate never count it.
- Host checks never run here. One the base's gate lists is answered from the Store instead: the pass record a host
  run (ci.host-run, on a machine that trusts the project) wrote for this very tree, under any set identity, as a push
  is judged. Without one the check is not passed, and the verdict says where to run it. That pass is the one
  judgement here not made by the base's jobs file: the host run read the check's steps from the commit's own
  project.toml, so it says the check of that name passed as the commit defines it. Somebody with this machine chose
  to run that commit natively, and a review reads what it changes, as below. A check that builds with ``{gradle}`` gets the set's inputs, read-only under /set:
  this machine's set revision (the head it last exported, never one the commit names), its Gradle and platform
  JDKs and the set's plugins from the Store, and a Store of the run's own holding only the files the base's
  [uses] reads, each checked against its SHA-256. Nothing is fetched into or written to the Store; the rescue
  repository and the pin cache are not given, as on the host.
- docker is this machine's engine as wb.deployment finds it: Docker (as root or rootless) or Podman, whose CLIs take
  the same arguments here. The daemon's image is found by the deployment's instance (WB_INSTANCE), its compose project.

The commit's code can still make its own checks pass by changing the build: the verdict says what the base's checks
reported on that tree, and a review reads the change."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from wb_core.module import Context, EnvironmentProblem, ParamError

from . import commands as ci

RELEASE = Path(__file__).resolve().parents[3]  # the release this job runs from: mounted read-only for the engine
INNER = "/opt/wb/release/modules/ci/wb_ci/sandbox_inner.py"
INNER_PATH = "/opt/wb/release/modules/tools/src"  # the import root of the actions engine the inner script runs
EGRESS = "/opt/wb/release/modules/ci/wb_ci/egress.py"
PROXY_PORT = 3128
NOBODY = "65534:65534"
COMMIT_ID = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
DOCUMENT_LIMIT = 8 * 1024 * 1024  # a document larger than this is no verdict
JOB_STATUSES = {"passed", "failed", "skipped"}
DEFAULT_IMAGE = "wb-core:dev"


# ---------------------------------------------------------------------------------------------
# what the run is: pure, so the tests can read it

def mount_source(path: Path) -> str:
    """A host folder as the engine names it in a mount: its absolute path."""
    return str(Path(path).absolute())


def dns_label(job: str) -> str:
    """The job's id as a DNS label (lowercase letters, digits and hyphens), for the names of the run's docker objects.
    The proxy's container name is the host name the run's tools are given as their proxy, and a job's id carries an
    underscore and capitals: some HTTP clients refuse such a host (CleanroomGradle's, preparing Minecraft, did,
    so its download failed without ever reaching the proxy) while Gradle's own took it."""
    label = re.sub(r"[^a-z0-9-]+", "-", job.lower()).strip("-")
    return label[:40].rstrip("-") or "run"  # wb-sandbox-proxy- and the label stay within a label's 63 characters


def volume_names(tag: str) -> tuple[str, str]:
    """The run's two volumes: its tree and its home."""
    return f"wb-sandbox-tree-{tag}", f"wb-sandbox-home-{tag}"


def populate_args(*, image: str, clone: Path, tree_volume: str, home_volume: str, out: Path) -> list[str]:
    """``docker run`` arguments for the step that fills the run's volumes: the clone copied into the tree volume, links
    as links, and both volumes and the (empty) output folder given to nobody. It runs as root only to change owners,
    with no network and no capability but those, and sees the clone read-only. The tree and home are volumes, not
    folders of this machine: nobody owns them, so a build can set the modes it sets (Gradle 700 on its daemon folder)
    without this machine's folders being given away, and a volume on the engine's own disk is faster to build in. The
    output folder stays this machine's, which reads it, and is given to nobody for the run to write it."""
    return ["run", "--rm", "--network", "none", "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "CHOWN",
            "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER", "--security-opt", "no-new-privileges",
            "--no-healthcheck", "--mount", f"type=bind,source={mount_source(clone)},target=/src,readonly",
            "--mount", f"type=volume,source={tree_volume},target=/tree",
            "--mount", f"type=volume,source={home_volume},target=/home",
            "--mount", f"type=bind,source={mount_source(out)},target=/out",
            "--entrypoint", "sh", image, "-c",
            f"cp -a /src/. /tree/ && chown -hR {NOBODY} /tree /home && (chown {NOBODY} /out 2>/dev/null || true)"]


def container_args(*, name: str, network: str, image: str, release: Path, tree_volume: str, project_dir: str,
                   jobs: Path, out: Path, home_volume: str, proxy: str, jdk: str, memory_gb: int, cpus: int,
                   targets: list[str], requirements: list[str], keep_going: bool,
                   set_inputs: "SetInputs | None" = None,
                   lent: list | None = None) -> list[str]:
    """``docker run`` arguments for the run's container: the five mounts and nothing more (its tree and home volumes,
    the base's jobs file and the release read-only, the output folder), as nobody, with every capability dropped, no
    new privileges, a read-only root and limits, on the run's internal network, reaching out only through ``proxy``.
    The image's healthcheck asks for the daemon, which is not here: it is switched off. ``set_inputs``, for a
    check that builds on the set ({gradle}, or a base with [uses]), adds the set's inputs under /set, every one
    read-only, and their environment. ``lent``: (host folder, container path) of the files another project's tree
    lends the checks, beside the tree, read-only."""
    proxy_url = f"http://{proxy}:{PROXY_PORT}"
    java_options = (f"-Dhttp.proxyHost={proxy} -Dhttp.proxyPort={PROXY_PORT} -Dhttps.proxyHost={proxy} "
                    f"-Dhttps.proxyPort={PROXY_PORT} -Dhttp.nonProxyHosts=localhost|127.0.0.1")
    env = {"HOME": "/sandbox/home", "GRADLE_USER_HOME": "/sandbox/home/gradle", "HTTP_PROXY": proxy_url,
           "HTTPS_PROXY": proxy_url, "http_proxy": proxy_url, "https_proxy": proxy_url,
           "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1", "JAVA_TOOL_OPTIONS": java_options,
           "PYTHONDONTWRITEBYTECODE": "1", "WB_SANDBOX": "1", "PYTHONPATH": INNER_PATH}
    if jdk:
        env["JAVA_HOME"] = f"/opt/jdk/{jdk}"
        env["PATH"] = f"/opt/jdk/{jdk}/bin:/opt/tools/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    args = ["run", "--rm", "--name", name, "--network", network, "--no-healthcheck", "--user", NOBODY, "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:rw,exec,size=2g",
            "--pids-limit", "4096", "--memory", f"{memory_gb}g", "--memory-swap", f"{memory_gb}g",
            "--cpus", str(cpus), "--workdir", f"/work/{project_dir}",
            "--mount", f"type=volume,source={tree_volume},target=/work/{project_dir}",
            "--mount", f"type=bind,source={mount_source(jobs.parent)},target=/jobs,readonly",
            "--mount", f"type=bind,source={mount_source(out)},target=/out",
            "--mount", f"type=volume,source={home_volume},target=/sandbox/home",
            "--mount", f"type=bind,source={mount_source(release)},target=/opt/wb/release,readonly"]
    if set_inputs is not None:
        for source, target in set_inputs.mounts:
            args += ["--mount", f"type=bind,source={mount_source(source)},target={target},readonly"]
        env.update(set_inputs.env)
    for source, target in lent or []:
        args += ["--mount", f"type=bind,source={mount_source(source)},target={target},readonly"]
    for key, value in env.items():
        args += ["--env", f"{key}={value}"]
    args += ["--entrypoint", "python3", image, INNER, "--root", f"/work/{project_dir}", "--config",
             f"/jobs/{jobs.name}", "--out", "/out", "--memory", str(memory_gb)]
    for target in targets:
        args += ["--target", target]
    for name_ in requirements:
        args += ["--requirements", name_]
    if keep_going:
        args.append("--keep-going")
    return args


def network_args(network: str) -> list[str]:
    """``docker network create`` arguments for the run's network: internal (no way out but the proxy) and with an
    isolated gateway, so this machine has no address on it. An internal network still gives the host its gateway
    address, through which a run could reach whatever this machine listens on beyond loopback."""
    return ["network", "create", "--internal", "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated", network]


def network_gateway(ipam_json: str) -> str:
    """The gateway addresses ``docker network inspect --format '{{json .IPAM.Config}}'`` names, joined; empty when the
    network has none. JSON, because the plain template prints an unset address as "invalid IP" on newer engines.
    Output that is not that list is taken as a gateway, so a run never starts on a network it cannot read."""
    try:
        configs = json.loads(ipam_json or "null")
    except ValueError:
        return f"unreadable ({ipam_json.strip()[:80]!r})"
    if not isinstance(configs, list):
        return f"unreadable ({ipam_json.strip()[:80]!r})"
    return ", ".join(str(c.get("Gateway")) for c in configs if isinstance(c, dict) and c.get("Gateway"))


def proxy_args(*, name: str, image: str, release: Path, hosts: list[str]) -> list[str]:
    """``docker run`` arguments for the run's egress proxy: on the default bridge (the internal network is connected
    after), as nobody, with nothing mounted but the release."""
    return ["run", "--detach", "--name", name, "--network", "bridge", "--no-healthcheck", "--user", NOBODY, "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--read-only", "--pids-limit", "256", "--memory", "256m",
            "--mount", f"type=bind,source={mount_source(release)},target=/opt/wb/release,readonly",
            "--entrypoint", "python3", image, EGRESS, "--port", str(PROXY_PORT), "--hosts", ",".join(hosts)]


def read_document(path: Path, targets: list[str]) -> dict:
    """The verdict from the container's document, read as untrusted input: a bounded JSON object whose jobs are judged
    only for ``targets``. Returns {"status", "checks": {target: status}, "summary"}; a target the document does not
    report is "missing". A link in its place is refused unread: the folder is the container's to write."""
    if path.is_symlink():
        return {"status": "invalid", "checks": {t: "missing" for t in targets},
                "summary": "the document is a link, which is not followed"}
    if not path.is_file():
        return {"status": "missing", "checks": {t: "missing" for t in targets},
                "summary": "the container left no document"}
    size = path.stat().st_size
    if size > DOCUMENT_LIMIT:
        return {"status": "invalid", "checks": {t: "missing" for t in targets},
                "summary": f"the document is {size} bytes, over the {DOCUMENT_LIMIT} a verdict may take"}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return {"status": "invalid", "checks": {t: "missing" for t in targets},
                "summary": f"the document is not JSON: {error}"[:300]}
    if not isinstance(document, dict):
        return {"status": "invalid", "checks": {t: "missing" for t in targets}, "summary": "the document is no object"}
    status = document.get("status")
    status = status if status in ("ok", "finding", "usage", "environment") else "invalid"
    result = document.get("result") if isinstance(document.get("result"), dict) else {}
    jobs = result.get("jobs") if isinstance(result.get("jobs"), dict) else {}
    checks = {}
    for target in targets:
        job = jobs.get(target)
        value = job.get("status") if isinstance(job, dict) else None
        checks[target] = value if value in JOB_STATUSES else "missing"
    summary = document.get("summary")
    return {"status": status, "checks": checks, "summary": str(summary)[:300] if isinstance(summary, str) else ""}


def judge(document: dict, exit_code: int | None, timed_out: bool) -> tuple[bool, list[str]]:
    """Whether the run passed, and the checks that did not: every target passed, the document says ok and the
    container exited 0. The worse of the document and the exit code wins."""
    failed = [name for name, status in document["checks"].items() if status != "passed"]
    passed = not timed_out and exit_code == 0 and document["status"] == "ok" and not failed
    return passed, failed


def host_pass(store: Path, project: str, tree: str, check: str) -> str | None:
    """The job that recorded a host check's pass on ``tree``, from the Store's pass records (ci.host-run writes them),
    under any set identity, as a push is judged; a landing asks again under the set's own. None when no host run
    recorded one. A sandbox never runs a check natively, so this is how a gate's host check is answered for a commit:
    by what a machine that trusts the project ran on the very same tree."""
    from wb_core import passes
    folder = store / passes.PASSES / project / tree
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        key = path.name[len(check) + 1:-len(".json")]
        if not (path.name.startswith(f"{check}.") and path.name.endswith(".json") and key and "." not in key):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("runner") == "host":
            return str(record.get("job") or path.stem)
    return None


def refused_hosts(log: str) -> list[str]:
    """The hosts the egress proxy refused, from its JSON lines (anything else on its stdout is ignored)."""
    found: dict[str, None] = {}
    for line in log.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("verdict") == "refused" and record.get("host"):
            found[f"{record['host']}:{record.get('port')}"] = None
    return list(found)


LOG_FILE_LIMIT = 64 * 1024 * 1024  # a log larger than this is cut to its last part
LOG_TOTAL_LIMIT = 256 * 1024 * 1024  # what one run's logs may take in all


def copy_logs(source: Path, target: Path, file_limit: int = LOG_FILE_LIMIT, total_limit: int = LOG_TOTAL_LIMIT) -> dict:
    """Copies the run's logs out of the container's output folder as untrusted files: regular files only (a link is
    skipped, never followed, so a step cannot have a file of this machine's copied out as its log), each cut to its
    last ``file_limit`` bytes, and nothing more once ``total_limit`` is reached. Returns what was copied and skipped.
    Folders and files are taken in name order, so which logs the limit keeps does not depend on the filesystem's own
    listing order (by name on NTFS, by hash on ext4)."""
    copied, skipped, total = 0, [], 0
    for folder, dirs, files in os.walk(source, followlinks=False):
        here = Path(folder)
        dirs[:] = sorted(d for d in dirs if not (here / d).is_symlink())
        for name in sorted(files):
            path = here / name
            relative = path.relative_to(source)
            if path.is_symlink() or not path.is_file():
                skipped.append(f"{relative.as_posix()} (not a regular file)")
                continue
            size = path.stat().st_size
            take = min(size, file_limit)
            if total + take > total_limit:
                skipped.append(f"{relative.as_posix()} (over the logs' limit)")
                continue
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "rb") as handle:
                if size > take:
                    handle.seek(size - take)
                destination.write_bytes(handle.read(take))
            copied += 1
            total += take
    return {"copied": copied, "skipped": skipped, "bytes": total}


# ---------------------------------------------------------------------------------------------
# a check that builds with {gradle}: the set's inputs, read-only

SHA256 = re.compile(r"^[0-9a-f]{64}$")
PLAIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
SET_ROOT = "/set"


@dataclass
class SetInputs:
    """What a {gradle} check is given: (host folder, container path) mounts, all read-only, and their environment."""
    revision: str
    mounts: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    files: list = field(default_factory=list)  # (what, sha256, file) the run's Store holds


def set_files(doc: dict, uses: dict, consumer: str) -> list[tuple[str, str, str]]:
    """The Store files a project's build reads through the set (what, sha256, file): for each entry of its [uses], a
    line's artifacts (the ones it names, else all), a hold for this consumer in a line's place, and a third entry: one
    kept as a file by its name, one with module notation by the SHA-256 of each of its files with no name ("": the run
    takes the file the Store keeps under it, if any; else Gradle fetches it through the proxy). Nothing else the Store
    keeps is given to a sandboxed run: not another project's artifacts, not CI's records."""
    projects, third, holds = doc.get("projects") or {}, doc.get("third") or {}, doc.get("holds") or {}
    found: dict[str, tuple[str, str, str]] = {}

    def add(what: str, item):
        if not isinstance(item, dict):
            return
        sha, file = str(item.get("sha256") or ""), str(item.get("file") or "")
        if SHA256.match(sha) and PLAIN_NAME.match(file):
            found[f"{sha}/{file}"] = (what, sha, file)

    for name, spec in (uses or {}).items():
        if name in projects:
            artifacts = (projects[name] or {}).get("artifacts") or {}
            wanted = spec.get("artifacts") if isinstance(spec, dict) and spec.get("artifacts") else list(artifacts)
            for artifact in wanted:
                item = artifacts.get(artifact)
                for key in (f"{name}:{artifact}@{consumer}", f"{name}:{artifact}"):
                    held = ((holds.get(key) or {}).get("artifacts") or {}).get(artifact)
                    if held:
                        item = held
                        break
                add(f"{name} {artifact}", item)
        elif name in third and not (third[name] or {}).get("module"):
            add(name, third[name])
        elif name in third:
            for sha in ((third[name] or {}).get("files") or {}).values():
                if SHA256.match(str(sha)):
                    found.setdefault(f"{sha}/", (name, str(sha), ""))
    return sorted(found.values())


def launcher_args(gradle: str, jdks: list[str]) -> list[str]:
    """{gradle} in the container: the set's Gradle with the set's arguments, every path one of the run's /set mounts."""
    args = ["sh", gradle, f"-Pset.dir={SET_ROOT}/export", f"-Pset.store={SET_ROOT}/store",
            f"-Pset.plugins=file://{SET_ROOT}/store/plugins", "-Pset.exact=true",
            "-Porg.gradle.java.installations.auto-detect=false", "-Porg.gradle.java.installations.auto-download=false"]
    if jdks:
        args.append(f"-Porg.gradle.java.installations.paths={','.join(jdks)}")
    return args


def _copy_checked(source: Path, target: Path, sha256: str):
    """Copies a Store file into the run's Store, refusing bytes that are not its SHA-256."""
    digest = hashlib.sha256()
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(source, "rb") as reading, open(target, "wb") as writing:
        for chunk in iter(lambda: reading.read(1 << 20), b""):
            digest.update(chunk)
            writing.write(chunk)
    if digest.hexdigest() != sha256:
        target.unlink(missing_ok=True)
        raise EnvironmentProblem(f"the Store's {source} is not its SHA-256 {sha256[:12]}: run wb run store.verify")


def prepare_set_inputs(*, store: Path, sets: Path, revision: str, uses: dict, consumer: str, work: Path,
                       jobs_dir: Path) -> SetInputs:
    """The set's inputs for a {gradle} check: the set revision's export, its Gradle distribution and platform JDKs
    and the set's plugins from the Store, and a Store of the run's own holding only the files the base's [uses] reads,
    each copied and checked against its SHA-256. All of it is mounted read-only; the launcher {gradle} runs is written
    beside the base's jobs file. ``revision`` is this machine's (the head it last exported, or the one asked for),
    never one a commit names, and nothing is fetched into the Store: what it does not hold, the run does not get."""
    from wb_core import setfile
    try:
        doc = setfile.read_export(sets, revision)
    except setfile.SetError as error:
        raise EnvironmentProblem(f"{error}; export the set (wb work sync) before a {{gradle}} check runs sandboxed") \
            from None
    platform = doc.get("platform") or {}
    version = str((platform.get("gradle") or {}).get("version") or "")
    distributions = sorted(p for p in (store / "gradle" / version).glob("*") if (p / "bin" / "gradle").is_file()) \
        if version else []
    if not distributions:
        raise EnvironmentProblem(f"no Gradle {version or '(none named)'} in the Store for set {revision[:12]}: "
                                 "wb run store.platform")
    inputs = SetInputs(revision=revision)
    inputs.mounts.append((sets / revision, f"{SET_ROOT}/export"))
    inputs.mounts.append((distributions[0], f"{SET_ROOT}/gradle"))
    jdks = []
    for major, jdk in sorted((platform.get("jdk") or {}).items()):
        build = str((jdk or {}).get("build") or "")
        for unpacked in sorted(p for p in (store / "jdks" / build / "linux").glob("*") if (p / "bin").is_dir()):
            target = f"{SET_ROOT}/jdks/{dns_label(build)}-{unpacked.name}"
            inputs.mounts.append((unpacked, target))
            jdks.append(target)
    own = work / "set-store"
    (own / "files").mkdir(parents=True, exist_ok=True)
    (own / "plugins").mkdir(parents=True, exist_ok=True)  # where the set's plugins are mounted
    for what, sha, file in set_files(doc, uses, consumer):
        if not file:  # a module's file: the one the Store keeps under its SHA-256, else none (Gradle fetches it)
            under = sorted(f.name for f in (store / "files" / sha).glob("*") if f.is_file() and PLAIN_NAME.match(f.name))
            if len(under) != 1:
                continue
            file = under[0]
        kept = store / "files" / sha / file
        if not kept.is_file():
            raise EnvironmentProblem(f"the Store has no {file} ({what}, {sha[:12]}) for set {revision[:12]}: "
                                     "wb work sync")
        _copy_checked(kept, own / "files" / sha / file, sha)
        inputs.files.append((what, sha, file))
    inputs.mounts.insert(0, (own, f"{SET_ROOT}/store"))
    if (store / "plugins").is_dir():
        inputs.mounts.append((store / "plugins", f"{SET_ROOT}/store/plugins"))
    args = launcher_args(f"{SET_ROOT}/gradle/bin/gradle", jdks)
    launcher = jobs_dir / "gradle-launcher.py"
    launcher.write_text(ci.GRADLE_LAUNCHER.format(args=args), encoding="utf-8")
    # The same values for a ./gradlew a step script starts, as ci.run gives them.
    opts = " ".join("-Dorg.gradle.project." + a[2:] for a in args if a.startswith("-P") and " " not in a)
    inputs.env = {"WB_GRADLE": f"/jobs/{launcher.name}", "GRADLE_OPTS": opts}
    return inputs


def uses_gradle(config, targets: list[str]) -> list[str]:
    """The targets whose steps name ``{gradle}``: they build on the Set's Gradle and the Store. The engine has already
    written ``{gradle}`` as ``{python} {env.WB_GRADLE}`` when it loaded the jobs file, so that is what is looked for
    (a jobs file read some other way may still carry the word itself)."""
    named = []
    for target in targets:
        job = config.jobs.get(target) or {}
        steps = json.dumps(job.get("steps") or [])
        if "{env.WB_GRADLE}" in steps or "{gradle}" in steps:
            named.append(target)
    return named


# ---------------------------------------------------------------------------------------------
# the run

def _docker_command() -> list[str]:
    """The CLI of this machine's engine (wb.deployment: docker or podman, which take the same arguments here)."""
    from wb import deployment
    return deployment.engine_cli()


def _run_docker(args: list[str], timeout: float | None) -> subprocess.CompletedProcess:
    command = _docker_command()
    try:
        return subprocess.run([*command, *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        # The command is checked here, not as the module's requirement: that one is read in the daemon's container,
        # which never has this machine's docker.
        raise EnvironmentProblem(f"{command[0]} is not on this machine's PATH, and the sandbox runs docker through it "
                                 f"({' '.join(command)}); install the engine, or name it with WB_ENGINE") from None


def _docker(ctx: Context, args: list[str], timeout: float | None = 120, check: bool = True) -> subprocess.CompletedProcess:
    """A docker command of this machine's engine; a failure names its exit code."""
    done = _run_docker(args, timeout)
    if check and done.returncode != 0:
        said = (done.stderr or done.stdout or "").strip()[-400:]
        raise EnvironmentProblem(f"docker {' '.join(args[:2])} failed ({ci.exit_text(done.returncode)})"
                                 + (f": {said}" if said else ", with no output"))
    return done


def _image(ctx: Context) -> str:
    """The image the sandbox runs: [modules.ci] sandbox_image, else the one Workbench's daemon runs."""
    configured = str(ctx.config.get("sandbox_image") or "")
    if configured:
        return configured
    instance = os.environ.get("WB_INSTANCE") or "wb"  # the deployment's: its compose project
    done = _docker(ctx, ["ps", "--filter", f"label=com.docker.compose.project={instance}", "--filter",
                         "label=com.docker.compose.service=wb", "--format", "{{.Image}}"], check=False)
    image = next((line.strip() for line in (done.stdout or "").splitlines() if line.strip()), "")
    if image:
        return image
    if _docker(ctx, ["image", "inspect", DEFAULT_IMAGE], check=False).returncode == 0:
        return DEFAULT_IMAGE
    raise EnvironmentProblem("no image to run the sandbox in: the daemon is not running and [modules.ci] "
                             "sandbox_image names none; start Workbench (wb up) or set sandbox_image")


def _isolated_env(empty_config: Path) -> dict:
    """git's environment for the clone of an untrusted tree: no system or global config, so no filter, hook path or
    other command this machine's config defines can be started by what the tree's .gitattributes name (Git for
    Windows' system config defines the LFS filter, for one). The mirror's fetch keeps the machine's config: it needs
    its TLS and proxy settings, and it checks nothing out."""
    empty_config.parent.mkdir(parents=True, exist_ok=True)
    empty_config.write_text("", encoding="utf-8")
    return {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(empty_config), "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1"}


def _git(ctx: Context, args: list[str], check: bool = True, env: dict | None = None) -> str:
    """git, for the sandbox's mirror and clone; a failure names its exit code."""
    done = subprocess.run(["git", *args], capture_output=True, text=True,
                          env={**os.environ, **ci.GIT_SAFE, **(env or {})})
    if check and done.returncode != 0:
        said = (done.stderr or done.stdout or "").strip()[-400:]
        raise EnvironmentProblem(f"git {args[0] if args[0] != '--git-dir' else args[2]} failed "
                                 f"({ci.exit_text(done.returncode)})" + (f": {said}" if said else ", with no output"))
    return done.stdout.strip()


MISSING_PATH = ("does not exist in", "exists on disk, but not in")  # what git says of a path not in a commit


def read_base_file(mirror: Path, commit: str, path: str, tries: int = 3, run=None) -> bytes | None:
    """The bytes of ``path`` in ``commit``, or None when git says the commit has no such path. Any other failure is
    tried again (a session out of resources has git end at once now and then) and then raised as the machine's
    problem with git's own words: before, every failure read as "the base has no jobs file"."""
    run = run or subprocess.run
    said = ""
    for attempt in range(tries):
        shown = run(["git", "--git-dir", str(mirror), "show", f"{commit}:{path}"], capture_output=True,
                    env={**os.environ, **ci.GIT_SAFE})
        if shown.returncode == 0:
            return shown.stdout
        said = (shown.stderr or b"").decode("utf-8", "replace").strip()
        if any(phrase in said for phrase in MISSING_PATH):
            return None
        if attempt + 1 < tries:
            time.sleep(1 + attempt)
    raise EnvironmentProblem(f"git show {commit[:12]}:{path} failed {tries} times "
                             f"({ci.exit_text(shown.returncode)}): {said[-300:] or 'no output'}")


def _remote(ctx: Context, entry: dict, url: str) -> str:
    if url:
        return url
    found = _git(ctx, ["--git-dir", str(ci._git_dir(ctx, entry["source"])), "remote", "get-url", "origin"],
                 check=False)
    if not found:
        raise ParamError("the project's checkout has no origin remote; give the remote with url=")
    return found


def _fetch(ctx: Context, mirror: Path, url: str, what: str, into: str):
    """Fetches ``what`` (a ref, a branch name or a commit id) of ``url`` into the mirror as ``into``."""
    if COMMIT_ID.match(what):
        source = what
    elif what.startswith("refs/"):
        source = what
    else:
        source = f"refs/heads/{what}"
    _git(ctx, ["--git-dir", str(mirror), "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", url,
               f"+{source}:{into}"])


def _remove(folder: Path):
    """Removes a work folder whole: git keeps its objects read-only, which a plain removal leaves behind on Windows."""
    import stat

    def again(function, path, _error):
        try:
            os.chmod(path, stat.S_IWRITE)
            function(path)
        except OSError:
            pass

    if folder.exists():
        shutil.rmtree(folder, onexc=again)


def _verdict_path(root: Path, project: str, tree: str, base: str, job: str) -> Path:
    return root / "verdicts" / project / tree / f"{base[:12]}.{job}.json"


def sandbox_run(ctx: Context, project: str, commit: str, base: str, fetch: str = "", url: str = "",
                checks: list | None = None, keep_going: bool = False, memory_gb: int = 8, cpus: int = 4,
                minutes: int = 90, keep: bool = False, set: str = ""):
    commit, base, fetch = str(commit).strip().lower(), str(base).strip(), str(fetch).strip()
    set = str(set or "").strip().lower()
    if set and not COMMIT_ID.match(set):
        raise ParamError(f"set must be a full set revision, not {set[:80]!r}")
    if not COMMIT_ID.match(commit):
        raise ParamError(f"commit must be a full commit id (40 or 64 hex digits), not {commit[:80]!r}: the verdict is "
                         "bound to exactly the commit it names")
    if not (COMMIT_ID.match(base.lower()) or REF.match(base)) or ".." in base:
        raise ParamError(f"base {base[:80]!r} is neither a branch nor a full commit id")
    if fetch and (not REF.match(fetch) or ".." in fetch):
        raise ParamError(f"fetch {fetch[:80]!r} is not a ref")
    if memory_gb < 1 or cpus < 1 or minutes < 1:
        raise ParamError("memory_gb, cpus and minutes must each be at least 1")
    entry = ci._project(ctx, project)
    hosts = list(dict.fromkeys([*(str(h) for h in ctx.config.get("sandbox_hosts") or []),
                                *(str(h) for h in entry.get("sandbox_hosts") or [])]))
    remote = _remote(ctx, entry, str(url or ""))
    root = ci._folder(ctx, "sandbox_root", ci._state() / "ci" / "sandbox")
    mirror = root / "mirrors" / f"{project}.git"
    work = root / "work" / f"{project}-{ctx.job}"
    image = _image(ctx)
    if not (RELEASE / "modules" / "tools" / "src").is_dir():
        raise EnvironmentProblem(f"{RELEASE} holds no actions engine (modules/tools/src) to mount into the sandbox")
    tag = re.sub(r"[^A-Za-z0-9_.-]", "-", ctx.job)  # refs and the logs folder, by the job's own id
    name = dns_label(ctx.job)  # the run's docker objects: the proxy's name is a host name inside the run
    network, proxy, box = f"wb-sandbox-{name}", f"wb-sandbox-proxy-{name}", f"wb-sandbox-run-{name}"
    tree_volume, home_volume = volume_names(name)
    head_ref, base_ref = f"refs/sandbox/{tag}/head", f"refs/sandbox/{tag}/base"
    started = time.time()
    timed_out, exit_code, proxy_log = False, None, ""
    try:
        # 1. the commit and the base, into a mirror only this command writes
        if not (mirror / "HEAD").is_file():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            _git(ctx, ["init", "--quiet", "--bare", str(mirror)])
        ctx.progress("fetch", msg=f"{project} {commit[:12]} and base {base} from its remote")
        _fetch(ctx, mirror, remote, fetch or commit, head_ref)
        _fetch(ctx, mirror, remote, base, base_ref)
        if _git(ctx, ["--git-dir", str(mirror), "cat-file", "-t", commit], check=False) != "commit":
            raise ParamError(f"{commit[:12]} is not a commit the remote gave for {fetch or commit}")
        head_sha = _git(ctx, ["--git-dir", str(mirror), "rev-parse", "--verify", f"{head_ref}^{{commit}}"])
        if head_sha != commit:
            # What was asked for is one commit: a ref that moved on since names another, which nobody asked to run.
            raise ParamError(f"{fetch} is at {head_sha[:12]} now, not {commit[:12]}: the commit moved on; ask again "
                             "for the commit it is at")
        base_sha = _git(ctx, ["--git-dir", str(mirror), "rev-parse", "--verify", f"{base_ref}^{{commit}}"])
        tree = _git(ctx, ["--git-dir", str(mirror), "rev-parse", "--verify", f"{commit}^{{tree}}"])
        # 2. the base's jobs file, never the commit's
        for jobs_name in ci._jobs_names(entry):
            shown = read_base_file(mirror, base_sha, jobs_name)
            if shown is not None:
                break
        else:
            raise ParamError(f"base {base_sha[:12]} has no {ci._jobs_name(entry)}, so there are no checks to judge "
                             "the commit by")
        jobs = work / "jobs" / Path(jobs_name).name
        jobs.parent.mkdir(parents=True, exist_ok=True)
        jobs.write_bytes(shown)
        # 3. a plain clone of the commit (no objects borrowed from anywhere the container cannot see)
        project_dir = entry["source"].name
        clone = work / "tree" / project_dir
        clone.parent.mkdir(parents=True, exist_ok=True)
        # The tree is untrusted from here on: git runs with no system or global config, so nothing this machine's
        # config defines (a filter, a hook path) can be started by what the tree's .gitattributes name.
        isolated = _isolated_env(work / "git-empty-config")
        _git(ctx, ["init", "--quiet", "--template=", str(clone)], env=isolated)
        # The committed bytes, as a Linux checkout has them: this host's line-ending conversion (Git for Windows
        # converts to CRLF by default) would hand the container scripts it cannot run. .gitattributes still applies.
        _git(ctx, ["-C", str(clone), "config", "core.autocrlf", "false"], env=isolated)
        _git(ctx, ["-C", str(clone), "fetch", "--quiet", "--no-tags", str(mirror), f"{head_ref}:refs/sandbox/head"],
             env=isolated)
        _git(ctx, ["-C", str(clone), "checkout", "--quiet", "--detach", commit], env=isolated)
        if _git(ctx, ["-C", str(clone), "rev-parse", "HEAD^{tree}"], env=isolated) != tree:
            raise EnvironmentProblem(f"the clone of {commit[:12]} is not tree {tree[:12]}")
        try:
            config = ci.engine.load(clone, jobs)
        except ci.engine.ToolError as error:
            raise ParamError(f"{jobs_name} at base {base_sha[:12]}: {error}") from None
        targets = [str(c) for c in checks] if checks else config.required()
        unknown = [t for t in targets if t not in config.jobs]
        if unknown:
            raise ParamError(f"base {base_sha[:12]} has no check {', '.join(unknown)} (has: {', '.join(config.jobs)})")
        # The container's memory: what was asked, or more when a check the base declares needs more (its `memory`,
        # in GB, as ci.run schedules it, and 2 more for the engine and its interpreter); a check killed for memory would
        # read as the commit's failure. The engine inside is given the same as its budget (container_args), so checks
        # whose memory adds up to more run one after another, never side by side past the limit.
        host = [t for t in targets if ci.engine.on_host(config.jobs[t])]
        if host and checks:
            raise ParamError(f"{', '.join(host)} run(s) on the host, which a sandboxed run never does")
        # The gate's host checks are not run here either: each is answered below by the pass a host run recorded for
        # this tree, and one without a pass is not passed.
        targets = [t for t in targets if t not in host]
        if not targets:
            raise ParamError(f"the gate of base {base_sha[:12]} lists only host checks ({', '.join(host)}), which a "
                             "sandboxed run never runs, so there is nothing for it to run")
        declared = max((float((config.jobs[t] or {}).get("memory") or 0) for t in targets), default=0.0)
        memory_gb = max(int(memory_gb), math.ceil(declared) + 2 if declared else 0)
        set_inputs = None
        # As ci.run gives every check the set (its launcher's GRADLE_OPTS name the Store, which a step's own tools read
        # too): a base that builds with {gradle} or names what it uses from the set.
        if uses_gradle(config, targets) or config.data.get("uses"):
            # The set's Gradle, JDKs, plugins and the Store files the base's [uses] reads, read-only, on this machine's
            # set revision: what the base builds against, never what the commit's own files would ask for.
            from wb_core import setfile
            store = ci._store_root(ctx)
            sets = store.parent / "sets"
            revision = set or setfile.read_head(sets) or ""
            if not revision:
                raise EnvironmentProblem("no set revision exported on this machine for a check on the set: wb work sync")
            ctx.progress("set", msg=f"set {revision[:12]}: its Gradle, JDKs and the Store files {project} uses")
            set_inputs = prepare_set_inputs(store=store, sets=sets, revision=revision,
                                            uses=dict(config.data.get("uses") or {}), consumer=project, work=work,
                                            jobs_dir=jobs.parent)
        # The files another project's tree lends the checks (tools = ['<project>:<glob>']), as ci.run lays them: at the
        # commit this machine's set names for that project, beside the clone, here mounted read-only beside the tree.
        lent_commits = ci._tools(ctx, config, clone.parent, set_inputs.revision if set_inputs else (set or ""))
        lent = [(clone.parent / ci._project(ctx, name)["source"].name, f"/work/{ci._project(ctx, name)['source'].name}")
                for name in sorted(lent_commits)]
        requirements = [str(r) for r in entry.get("python") or config.data.get("project", {}).get("python") or []]
        jdk = str(entry["jdk"] if "jdk" in entry else ctx.config.get("jdk", "26"))
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        # 4. the run's tree and home, as volumes of its own (the tree's id was read from the clone above)
        ctx.progress("volumes", msg=f"the tree of {commit[:12]} into {tree_volume}")
        for volume in (tree_volume, home_volume):
            _docker(ctx, ["volume", "create", volume])
        _docker(ctx, populate_args(image=image, clone=clone, tree_volume=tree_volume, home_volume=home_volume,
                                   out=out), timeout=1800)
        # 5. the run's internal network and its one way out
        ctx.progress("network", msg=f"internal network {network}, egress through {len(hosts)} host entries")
        _docker(ctx, network_args(network))
        gateway = network_gateway(_docker(ctx, ["network", "inspect", network, "--format",
                                                "{{json .IPAM.Config}}"]).stdout)
        if gateway:
            # An engine that ignored the gateway mode would give this machine an address the run could reach.
            raise EnvironmentProblem(f"the run's network {network} has a gateway, {gateway}, so this machine would be "
                                     "within the run's reach; the engine must support gateway_mode_ipv4=isolated "
                                     "(Docker Engine 28 or later)")
        _docker(ctx, proxy_args(name=proxy, image=image, release=RELEASE, hosts=hosts))
        _docker(ctx, ["network", "connect", network, proxy])
        deadline = time.time() + 20
        while True:
            logs = _docker(ctx, ["logs", proxy], check=False)
            if "egress: listening" in (logs.stdout or ""):
                break
            if time.time() > deadline:
                raise EnvironmentProblem(f"the egress proxy did not start: {(logs.stdout + logs.stderr)[-400:]}")
            time.sleep(0.3)
        # 6. the checks, in the container
        ctx.progress("checks", msg=f"{' '.join(targets)} on {commit[:12]} by base {base_sha[:12]}'s {jobs_name}")
        args = container_args(name=box, network=network, image=image, release=RELEASE, tree_volume=tree_volume,
                              project_dir=project_dir, jobs=jobs, out=out, home_volume=home_volume, proxy=proxy, jdk=jdk,
                              memory_gb=int(memory_gb), cpus=int(cpus), targets=targets, requirements=requirements,
                              keep_going=bool(keep_going), set_inputs=set_inputs, lent=lent)
        try:
            done = _run_docker(args, int(minutes) * 60)
            exit_code = done.returncode
            ctx.log.info(f"sandbox container exited {exit_code}")
            for line in (done.stdout or "").splitlines()[-200:]:
                ctx.log.info(line)
        except subprocess.TimeoutExpired:
            timed_out = True
            _docker(ctx, ["kill", box], check=False)
        proxy_log = _docker(ctx, ["logs", proxy], check=False).stdout or ""
        document = read_document(out / "document.json", targets)
    finally:
        for args in (["rm", "--force", box], ["rm", "--force", proxy], ["network", "rm", network],
                     ["volume", "rm", "--force", tree_volume, home_volume]):
            _docker(ctx, args, check=False)
        if (mirror / "HEAD").is_file():
            for ref in (head_ref, base_ref):
                _git(ctx, ["--git-dir", str(mirror), "update-ref", "-d", ref], check=False)
    passed, failed = judge(document, exit_code, timed_out)
    vouched = {name: host_pass(ci._store_root(ctx), project, tree, name) for name in host}
    for name, job in vouched.items():
        document["checks"][name] = "passed" if job else "missing"
        ctx.log.info(f"{name} runs on the host: " + (f"passed on tree {tree[:12]} in {job}" if job else
                                                      f"no host run has passed it on tree {tree[:12]}"))
    lacking = [name for name, job in vouched.items() if not job]
    passed, failed = passed and not lacking, failed + lacking
    refused = refused_hosts(proxy_log)
    required = config.required()
    # A run narrowed to some checks says so: its pass is not the gate list's, and the GitHub side must not read it as one.
    covers_gate = all(name in targets or name in vouched for name in required)  # (``set`` is the parameter here)
    verdict = {"project": project, "commit": commit, "tree": tree, "base": base_sha, "base_ref": base,
               "jobs_file": jobs_name, "checks": document["checks"], "passed": passed,
               "required": required, "covers_gate": covers_gate, "host": vouched,
               "document": document["status"], "exit_code": exit_code, "timed_out": timed_out,
               "refused_hosts": refused, "image": image, "job": ctx.job, "started": round(started),
               "set": set_inputs.revision if set_inputs else "",
               "set_files": [{"what": w, "sha256": s, "file": f} for w, s, f in set_inputs.files] if set_inputs else [],
               "tools": lent_commits, "seconds": round(time.time() - started, 1)}
    target = _verdict_path(root, project, tree, base_sha, ctx.job)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(verdict, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    ctx.output("verdict", target)
    logs = root / "runs" / project / tag
    runs = work / "out" / "runs"
    if runs.is_dir() and not runs.is_symlink():
        copied = copy_logs(runs, logs)
        for item in copied["skipped"][:20]:
            ctx.log.warning(f"log not kept: {item}")
        if copied["copied"]:
            ctx.output("logs", logs)
    if not keep:
        _remove(work)
    for host_port in refused:
        ctx.reason("egress", host_port, "the sandbox's egress proxy refused it",
                   "add the host to [modules.ci] sandbox_hosts if the build needs it")
    if timed_out:
        ctx.finding(f"{project} {commit[:12]}: the sandbox ran out of its {minutes} minutes")
    elif not passed:
        ran = [name for name in failed if name not in lacking]
        said = ([f"{', '.join(ran) or document['summary'] or 'the run'} did not pass in the sandbox"]
                if ran or not lacking or document["status"] != "ok" or exit_code != 0 else [])
        if lacking:
            said.append(f"{', '.join(lacking)} run(s) on the host and no host run has passed on tree {tree[:12]}: "
                        f"wb check in a worktree at {commit[:12]}, on this machine, where {project} is trusted")
        ctx.finding(f"{project} {commit[:12]} by base {base_sha[:12]}: " + "; ".join(said))
    else:
        ctx.summary(f"{project} {commit[:12]} by base {base_sha[:12]}: {', '.join(targets)} passed in the sandbox"
                    + (f", {', '.join(vouched)} on the host (a recorded pass of the same tree)" if vouched else "")
                    + ("" if covers_gate else f" (not the whole gate list: {', '.join(required)})"))
    return {"project": project, "commit": commit, "tree": tree, "base": base_sha, "checks": document["checks"],
            "passed": [n for n, s in document["checks"].items() if s == "passed"], "failed": failed,
            "verdict": str(target), "refused_hosts": refused, "timed_out": timed_out, "covers_gate": covers_gate,
            "set": set_inputs.revision if set_inputs else "",
            "required": required}
