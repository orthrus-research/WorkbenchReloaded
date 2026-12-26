"""ci: a project's jobs, run by Workbench from clean trees, and the push gate over Workbench's own records.

A project is named in config, ``[modules.ci.projects.<name>]``::

    repo = '<the checkout>'               # under a configured root (only ever read); relative: projects_root
    config = "tools/checks.toml"          # its checks file in the tree, named outright (default: project.toml)
    jdk = "26"                            # JAVA_HOME for its jobs (default: [modules.ci] jdk)
    env = { KEY = "value" }               # more environment for every job
    python = ["tools/requirements.txt"]   # its jobs' {python}: an environment from these requirements files

``ci.run`` clones the project, and each repository its checks file names at the commit the project pins, into a work
folder, so no checkout is written. It runs the jobs there with the image's JDKs, a persistent Gradle home and the
project's Python environment as ``{python}``, and keeps the run records in Workbench's state. The Gradle home's
``init.d`` serves every build toolchain's rescue repository and substitutions, in the script ``toolchain.repo-init``
makes afresh for each run. ``ci.gate`` reads the records the way the actions push gate reads its own; the pre-push stub
``wb setup`` installs answers the gate on the host.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
from pathlib import Path

import orthrus_tools
from wb_core import filelock, requirements
from orthrus_tools import actions as engine
from wb_build.files import write_atomic
from wb_core.module import Context, EnvironmentProblem, ParamError

TOOLS_SRC = Path(orthrus_tools.__file__).resolve().parents[1]  # the import root that holds the engine
# Mounted checkouts belong to another user; reading them is all ci ever does.
GIT_SAFE = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
# What a project's steps get of this worker's environment: what any process needs to run, never Workbench's own
# (WB_TOKEN, WB_URL, WB_CONFIG, ...), so a project's build cannot act as the job that runs it. The rest of a step's
# environment is what ci.run gives it: the JDKs, the Gradle home, the pin cache, the project's own env.
STEP_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "HOSTNAME",
            "TMPDIR", "PYTHONDONTWRITEBYTECODE")
PROJECT_KEYS = {"repo", "config", "jdk", "env", "python", "gate",  # gate = false: pushes are only scrubbed
                "sandbox_hosts",  # more hosts its sandboxed runs may reach (ci.sandbox-run)
                "root"}  # the first commit of its new history: read by the pre-push guard (workspace.root_refusals)
REPOSITORY_SCRIPT = "workbench-repository.gradle"  # in the Gradle home's init.d: toolchain's rescue repository
COLD_SCRIPT = "workbench-cold.gradle"  # in the Gradle home's init.d: a cold run's builds use no build cache
COLD_INIT = b"""// Written by Workbench's ci module. A cold run (WB_COLD set) builds every task: no build cache is read or written.
if (System.getenv("WB_COLD")) {
    gradle.settingsEvaluated { settings ->
        settings.buildCache.local.enabled = false
        if (settings.buildCache.remote != null) settings.buildCache.remote.enabled = false
    }
}
"""
CACHE_SCRIPT = "workbench-build-cache.gradle"  # in the Gradle home's init.d: a clean commit's builds share a cache
CACHE_FOLDER = "workbench-build-cache"  # under the Gradle home's caches/
CACHE_PROPERTY = "-Dorg.gradle.caching=true"  # in GRADLE_OPTS: every build of a clean commit's run uses the cache
CACHE_INIT = b"""// Written by Workbench's ci module. A run whose tree is a clean commit (WB_BUILD_CACHE names the folder, and
// GRADLE_OPTS sets org.gradle.caching) reads and writes the local build cache there, in this Gradle home, so a task
// whose inputs an earlier commit already built (compileJava after a docs-only commit) takes its outputs from the
// cache. A working tree's run and a cold run (WB_COLD) use none.
def cacheFolder = System.getenv("WB_BUILD_CACHE")
if (cacheFolder && !System.getenv("WB_COLD")) {
    gradle.settingsEvaluated { settings ->
        settings.buildCache.local.enabled = true
        settings.buildCache.local.directory = new File(cacheFolder)
    }
}
"""


# ---------------------------------------------------------------------------------------------
# configuration and paths

def _state() -> Path:
    return Path(os.environ.get("WB_STATE_DIR") or "/var/lib/wb")


def _folder(ctx: Context, key: str, default: Path) -> Path:
    """A folder of ci's, else its default in Workbench's state. The Store, the records and the pin cache are folders
    under [paths] out, which the daemon gives this module as its ``store``, ``records`` and ``pin_cache`` (keys a
    config may not set). On the host (ci.host-run) a container path is
    translated back through the machine's roots, and a default is under the lab home's ``wb-state``, since the
    container's state is not the host's to write; the records must be reachable from both."""
    value = ctx.config.get(key)
    if ctx.machine != "host":
        return Path(value) if value else default
    if value:
        return _host_form(str(value))
    if key == "records":
        raise EnvironmentProblem("CI's records are nowhere, so a host check's pass would be kept where ci.run never "
                                 "looks; set [paths] out, the read-write root they are kept in (<out>/ci/records)")
    return _host_state(ctx) / default.relative_to(_state())


def _host_form(value: str) -> Path:
    """A configured path as this host names it: a container path under a root is translated back."""
    try:
        from wb.workspace import Workspace
        return Workspace().host_path(value)
    except Exception:  # noqa: BLE001 - no machine config (a test, a bare checkout): the path as given
        return Path(value)


def _host_state(ctx: Context) -> Path:
    """Where ci.host-run keeps what it makes for itself (clean trees, the host's Gradle home, Python environments):
    the lab home's ``wb-state``."""
    from wb_lab import machine
    return machine.home(ctx) / "wb-state"


def _records(ctx: Context, project: str) -> Path:
    return _folder(ctx, "records", _state() / "ci" / "records") / project


def _container(ctx: Context, value: str) -> Path:
    """A host path from config as this machine sees it (the container's mount, or the path itself natively)."""
    from wb_core.paths import PathError, PathMap
    from wb_core.settings import Root
    roots = [Root(**r) for r in ctx.spec.get("roots", [])]
    if not roots or ctx.machine == "host":
        return Path(value)
    try:
        return Path(PathMap(roots).resolve(value).container)
    except PathError as error:
        raise EnvironmentProblem(f"{value} is under no configured root ({error})") from None


def _project(ctx: Context, name: str) -> dict:
    projects = ctx.config.get("projects") or {}
    if name not in projects:
        raise ParamError(f"no project {name} in [modules.ci.projects] (have: {', '.join(sorted(projects)) or 'none'})")
    entry = dict(projects[name])
    unknown = sorted(set(entry) - PROJECT_KEYS)
    if unknown:
        raise EnvironmentProblem(f"modules.ci.projects.{name}: unknown key(s) {', '.join(unknown)} "
                                 f"(known: {', '.join(sorted(PROJECT_KEYS))})")
    if not entry.get("repo"):
        raise EnvironmentProblem(f"modules.ci.projects.{name}.repo is not set")
    entry["repo"] = _host_repo(ctx, name, str(entry["repo"]))
    entry["source"] = _container(ctx, entry["repo"])
    return entry


def _host_repo(ctx: Context, name: str, repo: str) -> str:
    """A project's checkout as the host names it. A relative ``repo`` (as a shared config writes it) is under the
    machine's ``[modules.ci] projects_root``."""
    import posixpath
    if repo.startswith("/"):
        return repo
    root = ctx.config.get("projects_root")
    if not root:
        raise EnvironmentProblem(f"modules.ci.projects.{name}.repo = {repo!r} is relative, and [modules.ci] "
                                 "projects_root is not set")
    return posixpath.join(str(root), repo)


# The signals whose numbers Linux and macOS share, for naming one where this Python's own table lacks it.
POSIX_SIGNALS = {1: "SIGHUP", 2: "SIGINT", 3: "SIGQUIT", 6: "SIGABRT", 9: "SIGKILL", 11: "SIGSEGV", 13: "SIGPIPE",
                 14: "SIGALRM", 15: "SIGTERM"}


def _signal_name(number: int) -> str | None:
    try:
        return signal.Signals(number).name
    except ValueError:
        return POSIX_SIGNALS.get(number)


def exit_text(code: int | None) -> str:
    """An exit code as a person reads it: a process ended by a signal (subprocess's -N) by the signal's name, any
    other in decimal."""
    if code is None:
        return "no exit code"
    if code < 0:
        name = _signal_name(-code)
        return f"ended by {name}" if name else f"ended by signal {-code}"
    return f"exit {code}"


def _git(ctx: Context, args: list[str], cwd: Path | None = None, check: bool = True) -> str:
    done = ctx.run(["git", *args], cwd=cwd, env=GIT_SAFE, log_output=False)
    if check and done.returncode != 0:
        said = done.stdout.strip()[-400:] or "no output"
        raise EnvironmentProblem(f"git {' '.join(args[:4])} failed ({exit_text(done.returncode)}): {said}")
    return done.stdout.strip()


def _git_dir(ctx: Context, checkout: Path) -> Path:
    """The git directory of a checkout. A linked worktree's ``.git`` file names its directory as the host wrote
    it (on Windows, a drive path the container cannot open), so that path is translated through the roots."""
    dot = checkout / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():
        line = dot.read_text(encoding="utf-8", errors="replace").strip()
        if line.startswith("gitdir:"):
            named = line.split(":", 1)[1].strip()
            path = Path(named)
            if not path.is_absolute() and not (len(named) > 1 and named[1] == ":"):
                return (checkout / path).resolve()
            return _container(ctx, named)
    raise ParamError(f"{checkout} is not a git checkout")


def _common_dir(git_dir: Path) -> Path:
    common = git_dir / "commondir"
    if common.is_file():
        return (git_dir / common.read_text(encoding="utf-8").strip()).resolve()
    return git_dir


def _resolve(ctx: Context, checkout: Path, commit: str) -> str:
    git_dir = _git_dir(ctx, checkout)
    return _git(ctx, ["--git-dir", str(git_dir), "rev-parse", "--verify", f"{commit}^{{commit}}"]).splitlines()[-1]


def _clone(ctx: Context, checkout: Path, target: Path, sha: str):
    """A clone that borrows the checkout's objects (writing nothing into them), at ``sha``."""
    common = _common_dir(_git_dir(ctx, checkout))
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    _git(ctx, ["clone", "--quiet", "--shared", "--no-checkout", str(common), str(target)])
    _git(ctx, ["-C", str(target), "checkout", "--quiet", "--detach", sha])


def _overlay_worktree(ctx: Context, checkout: Path, target: Path, excludes: list[str], settings: dict):
    """Makes the clone's working tree the tree the checkout's ``git add --all`` would commit, leaving it uncommitted
    over the clone's HEAD as it is in the checkout.

    The checkout's own git writes that tree, so its config, attributes and line-ending rules apply: a text file that
    autocrlf left with CRLF endings on disk is the LF blob the host would commit, and each file keeps the mode the
    host records, not the one a mounted folder reports. Copying the files instead would carry both into the clone.
    ``excludes`` and ``settings`` stand in for the host's excludes file and its system and global git config, which a
    container cannot read; the repository's own config still overrides them. Objects go only into the clone."""
    git_dir = _git_dir(ctx, checkout)
    private = target / ".git"
    exclude_file = private / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    with open(exclude_file, "a", encoding="utf-8") as handle:
        handle.write("\n".join(excludes) + "\n")
    env = {**GIT_SAFE, "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(checkout),
           "GIT_INDEX_FILE": str(private / "host-index"), "GIT_OBJECT_DIRECTORY": str(private / "objects")}
    if settings:  # the host's own layers, in place of the container's
        host_config = private / "host-config"
        host_config.write_text("", encoding="utf-8")
        for key, value in settings.items():
            _git(ctx, ["config", "--file", str(host_config), str(key), str(value).lower()
                       if isinstance(value, bool) else str(value)])
        env |= {"GIT_CONFIG_GLOBAL": str(host_config), "GIT_CONFIG_NOSYSTEM": "1"}

    def host_git(*args: str) -> str:
        done = ctx.run(["git", "-c", f"core.excludesFile={exclude_file.as_posix()}", "-c", "core.fsmonitor=false",
                        *args], env=env, log_output=False)
        if done.returncode != 0:
            raise EnvironmentProblem(f"git {args[0]} failed in {checkout}: {done.stdout.strip()[-400:]}")
        return done.stdout.strip()

    host_git("read-tree", "HEAD")
    host_git("add", "--all")
    tree = host_git("write-tree").splitlines()[-1].strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        raise EnvironmentProblem(f"git write-tree in {checkout} gave no tree: {tree[-200:]}")
    _git(ctx, ["-C", str(target), "read-tree", "--reset", "-u", tree])
    _git(ctx, ["-C", str(target), "reset", "--quiet"])


# ---------------------------------------------------------------------------------------------
# the job environment

def _jdk_env(ctx: Context, major: str) -> dict:
    jdks = dict(getattr(ctx, "_jdks", {}) or {})
    env = {}
    for key, home in jdks.items():
        if key.isdigit():
            env[f"JAVA_HOME_{key}_X64"] = home
    if major:
        if major not in jdks:
            raise EnvironmentProblem(requirements.jdk_missing(major, jdks))
        env["JAVA_HOME"] = jdks[major]
        env["PATH"] = os.pathsep.join([str(Path(jdks[major]) / "bin"), os.environ.get("PATH", "")])
    return env


def _gradle_home(ctx: Context) -> tuple[Path, dict]:
    """A Gradle home that survives the container, told where the image's JDKs are and never to fetch others, and
    serving toolchain's rescue repository; with what it serves this run."""
    home = _folder(ctx, "gradle_home", _state() / "cache" / "gradle")
    home.mkdir(parents=True, exist_ok=True)
    steps = _step_user()
    if steps and ctx.machine != "host":
        # Gradle runs as the step user, and it sets the modes of folders it keeps in its home (its daemon folder 700),
        # which only their owner may: a home shared by several users fails as soon as one user runs Gradle where
        # another made a folder. So each user of the pool has a home of its own, in which Gradle makes everything;
        # this process owns the home itself and writes what Gradle runs from it (gradle.properties, init.d), which
        # the step cannot change, nor, the home being sticky, rename or remove. The shared home is the steps'
        # read-only dependency cache (_read_only_cache).
        area = _steps_gradle_area(home)
        area.mkdir(exist_ok=True)
        os.chmod(area, 0o711)
        home = area / str(steps.uid)
        home.mkdir(exist_ok=True)
        os.chown(home, -1, steps.gid)
        os.chmod(home, 0o3770)
    jdks = sorted({v for k, v in (getattr(ctx, "_jdks", {}) or {}).items() if k[:1].isdigit()})
    lines = ["# written by Workbench's ci module", f"org.gradle.java.installations.paths={','.join(jdks)}",
             "org.gradle.java.installations.auto-detect=false", "org.gradle.java.installations.auto-download=false"]
    (home / "gradle.properties").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for name, script in ((COLD_SCRIPT, COLD_INIT), (CACHE_SCRIPT, CACHE_INIT)):
        target = home / "init.d" / name
        if not target.is_file() or target.read_bytes() != script:
            write_atomic(target, script)
    if steps and ctx.machine != "host":
        _close_to_steps(home / "init.d")
        _close_to_steps(home / "gradle.properties")
    if ctx.machine == "host":
        # toolchain.repo-init writes the rescue repository for builds in the container, which a host job cannot ask;
        # a host check's {gradle} builds on the set's Gradle and Store alone.
        (home / "init.d" / REPOSITORY_SCRIPT).unlink(missing_ok=True)
        return home, {"script": None, "versions": 0, "substitutions": 0, "host": True}
    return home, _serve_repository(ctx, home)


def _steps_gradle_area(shared: Path) -> Path:
    """Where the pool's users' Gradle homes are: beside the shared home (the entrypoint leaves their owners alone)."""
    return shared.parent / f"{shared.name}-steps"


def _read_only_cache(ctx: Context, home: Path) -> dict:
    """For Gradle in a user's own home: the shared home's dependency cache, read-only (Gradle reads what it has and
    downloads only the rest into the user's home), so a user's first build does not fetch everything again."""
    shared = _folder(ctx, "gradle_home", _state() / "cache" / "gradle")
    if home == shared or not (shared / "caches" / "modules-2").is_dir():
        return {}
    return {"GRADLE_RO_DEP_CACHE": str(shared / "caches")}


def _serve_repository(ctx: Context, home: Path) -> dict:
    """Gives every build of the run toolchain's rescue repository and substitutions: the init script
    ``toolchain.repo-init`` makes for builds in this container, from toolchain's config and the repository's receipts,
    asked afresh each run (inline, in this job's reservation, so it never queues) and kept in the Gradle home's
    ``init.d``, rewritten only when it changed. With nothing to serve, the home keeps none."""
    called = ctx.call_inline("toolchain.repo-init", machine="container")
    if called.get("outcome") != "ok":
        raise EnvironmentProblem(f"toolchain.repo-init ended {called.get('outcome')}: {called.get('summary')}")
    data = called.get("data") or {}
    target = home / "init.d" / REPOSITORY_SCRIPT
    if data.get("script"):
        script = data["script"].encode("utf-8")
        if not target.is_file() or target.read_bytes() != script:
            write_atomic(target, script)
    else:
        target.unlink(missing_ok=True)
    return {"script": data.get("sha256"), "versions": len(data.get("held") or []),
            "substitutions": len(data.get("substitutions") or {})}


def _python(ctx: Context, root: Path, requirements: list[str]) -> str:
    """The interpreter a project's jobs run under, which the jobs file names as ``{python}``: an environment built
    (once per set of requirements, by their SHA-256) from the requirements files the project's CI config lists, or
    Workbench's own interpreter when it lists none. Where an environment lives is Workbench's business, never the
    jobs file's, and nothing is written into the tree."""
    from wb_core.environments import python_from
    return python_from(ctx, [root / r for r in requirements], _folder(ctx, "python_cache", _state() / "cache" / "python"),
                       "the project's python requirements")


# ---------------------------------------------------------------------------------------------
# the actions engine

def _load(root: Path, entry: dict, records: Path) -> engine.Config:
    config = engine.load(root, Path(entry.get("config") or engine.PROJECT_FILE))
    config.runs = records
    return config


def _jobs_names(entry: dict) -> list[str]:
    """The file a commit's checks are in: the one the project entry names, else its project.toml."""
    if entry.get("config"):
        return [str(entry["config"]).replace("\\", "/")]
    return list(engine.config_names())


def _jobs_name(entry: dict) -> str:
    return " or ".join(_jobs_names(entry))


def _config_at(ctx: Context, entry: dict, records: Path, sha: str) -> engine.Config | None:
    """The engine's config from the jobs file in commit ``sha``; None when the commit has none. Status and the gate
    judge a commit by its own jobs file: the checkout's working tree may be on another branch, or older."""
    source = entry["source"]
    for name in _jobs_names(entry):
        # Not ctx.run: it merges git's stderr into the output, which here is the file itself.
        shown = subprocess.run(["git", "--git-dir", str(_git_dir(ctx, source)), "show", f"{sha}:{name}"],
                               env={**os.environ, **GIT_SAFE}, capture_output=True)
        if shown.returncode == 0:
            break
    else:
        return None
    copy = ctx.work / f"jobs-{sha[:12]}" / Path(name).name  # the file's own name says which kind it is
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(shown.stdout)
    try:
        config = engine.load(source, copy)
    except engine.ToolError as error:
        raise EnvironmentProblem(f"{_jobs_name(entry)} at {sha[:12]}: {error}") from None
    config.runs = records
    return config


def _step_user():
    """The user this job's checks' steps run as (wb_core.steps.StepUser: a user of the entrypoint's pool, this job's
    alone, with a group of its own and the common step group), when Workbench runs in its container, where it keeps
    the capabilities to start and stop them. None elsewhere (the host, a bare checkout, tests): steps run as this
    process does."""
    from wb_core import steps as step_users
    return step_users.user()


def _open_to_steps(checkout: Path, gid: int):
    """A clone the run's steps build in: its files and folders the step group's and writable by it, but for its
    ``.git``, which stays this process's and closed to them, since this process runs git in the tree afterwards (a
    config or hook a step wrote there would run as Workbench). Links are left as they are, never followed."""
    for folder, dirs, files in os.walk(checkout, followlinks=False):
        here = Path(folder)
        git = [d for d in dirs if d == ".git"]
        dirs[:] = [d for d in dirs if d != ".git" and not (here / d).is_symlink()]
        for path in [here, *(here / d for d in dirs), *(here / f for f in files if f != ".git")]:
            if path.is_symlink():
                continue
            os.chown(path, -1, gid)
            os.chmod(path, path.stat().st_mode | (0o2070 if path.is_dir() else 0o060))
        for name in [*git, *(f for f in files if f == ".git")]:  # a .git folder, or a worktree's .git file
            _close_to_steps(here / name)


def _close_to_steps(path: Path):
    """``path`` and what is under it, never the folder it is in: nothing the step group may write."""
    if not path.is_dir() or path.is_symlink():
        if path.exists() and not path.is_symlink():
            os.chmod(path, path.stat().st_mode & ~0o022)
        return
    for folder, dirs, files in os.walk(path, followlinks=False):
        here = Path(folder)
        for item in [here, *(here / d for d in dirs), *(here / f for f in files)]:
            if not item.is_symlink():
                os.chmod(item, item.stat().st_mode & ~0o022)


def _steps_run_folder(work: Path, steps) -> Path:
    """The folder ``{run_dir}`` names to a run's steps when they run as its step user: one in the run's own folder of
    the steps' area, its group's to write (2770), since the run's records folder stays Workbench's alone (a step that
    could write there could change its logs and summary, or leave a link for Workbench to follow). The engine copies
    what the steps leave in it into the records at the run's end (actions.keep_step_files); it goes with the tree."""
    from wb_core import steps as step_users
    return step_users.shared_folder(work / ".run", steps)


PIN_NAME = re.compile(r"[0-9a-f]{64}")


def _pin_view(pins: Path, view: Path, steps) -> Path:
    """The pin cache as a run's steps get it where they run as a user of their own: a folder of the run's that they
    may add to, with a link to each file the cache holds. The cache itself is Workbench's, which no step writes, so a
    tool that fetches a pin and keeps it writes here; what it added is taken into the cache at the run's end, once
    its bytes are its name's (_keep_pins)."""
    from wb_core import steps as step_users
    step_users.shared_folder(view, steps)
    with os.scandir(pins) as held:
        for entry in held:
            if PIN_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                try:
                    os.symlink(entry.path, view / entry.name)
                except FileExistsError:
                    pass
    return view


def _keep_pins(view: Path, pins: Path) -> list[str]:
    """Takes into the pin cache what a run's steps added to their view of it: each regular file named by a SHA-256
    that the cache lacks and whose bytes are that digest's; answers their names. A step wrote these, so nothing about
    them is taken on trust: a link, a pipe and bytes that are not the name's are passed over, and a file is read
    once, through the handle its kind was checked on, no further than its size then."""
    kept = []
    try:
        names = sorted(name for name in os.listdir(view) if PIN_NAME.fullmatch(name))
    except OSError:
        return kept
    for name in names:
        target, part = pins / name, pins / f".{name}.{os.getpid()}.part"
        if target.is_file():
            continue
        try:
            handle = os.open(view / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            status = os.fstat(handle)
            if not stat.S_ISREG(status.st_mode):
                continue
            digest, left = hashlib.sha256(), status.st_size
            with open(part, "wb") as stream:
                while left > 0:
                    chunk = os.read(handle, min(left, 1 << 20))
                    if not chunk:
                        break
                    digest.update(chunk)
                    stream.write(chunk)
                    left -= len(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if digest.hexdigest() == name:
                os.replace(part, target)
                kept.append(name)
        except OSError:
            pass
        finally:
            os.close(handle)
            part.unlink(missing_ok=True)
    return kept


def _remove_step_tree(path: Path, user: tuple[int, int] | None):
    """Removes a folder the run's steps wrote in: what this process may remove, then, as the step user, what a step
    kept to itself (a folder of its own made 700), then the rest."""
    shutil.rmtree(path, ignore_errors=True)
    if path.exists() and user is not None:
        subprocess.run([*engine.step_prefix(user), "rm", "-rf", "--", str(path)], capture_output=True, timeout=600)
        shutil.rmtree(path, ignore_errors=True)


def _engine(ctx: Context, root: Path, jobs_file: Path, options: dict, env: dict, python: str,
            names: tuple = STEP_ENV, identity: dict | None = None, step_user: tuple[int, int] | None = None,
            steps_run_dir: Path | None = None) -> dict:
    """The actions engine, as a library inside this job: its document, as ``actions run --json`` prints it. Nothing
    reaches it through this worker's environment: its steps start from ``names`` of that environment and ``env``, its
    ``{python}`` is ``python`` (the project's interpreter, which the steps still run under as processes of their own)
    and the set's identities come in ``identity``. Cancelling the job kills the running steps. ``step_user`` (uid, gid)
    runs every step as that user (in the container: see _step_user), and ``steps_run_dir`` is the folder ``{run_dir}``
    names to them (_steps_run_folder)."""
    from wb_core.module import Cancelled
    base = {key: value for key, value in os.environ.items() if key.upper() in names}
    environ = {**base, **GIT_SAFE, **env, "PYTHONPATH": str(TOOLS_SRC)}
    try:
        return engine.execute(root, options["targets"], config=jobs_file, environ=environ, python=python,
                              identity=identity or {}, stop=ctx.cancelled, step_user=step_user,
                              steps_run_dir=steps_run_dir,
                              **{k: v for k, v in options.items() if k != "targets"})
    except engine.Stopped:
        raise Cancelled() from None


def _jobs_copy(root: Path, entry: dict, records: Path, work: Path) -> Path:
    """The project's checks file, copied outside the tree under its own name: an edit inside the tree would change the
    very tree the run vouches for. The run records go where ``--runs`` says, not where the file does."""
    path = next(root / name for name in _jobs_names(entry) if (root / name).is_file())
    copy = work / path.name
    copy.write_bytes(path.read_bytes())
    return copy


def _failing_tails(ctx: Context, jobs: dict):
    for name, job in jobs.items():
        if job.get("status") != "failed":
            continue
        if job.get("error") and all(step.get("exitCode") in (0, None) for step in job.get("steps") or []):
            # Every step passed and the job still failed (an artifact no file matches, ...): say why.
            ctx.reason("job", name, str(job["error"]), "fix the job in the jobs file, then run its checks again")
            continue
        for step in job.get("steps") or []:
            if step.get("exitCode") not in (0, None) and step.get("log"):
                try:
                    lines = Path(step["log"]).read_text(encoding="utf-8", errors="replace").splitlines()[-4000:]
                except OSError:
                    continue
                ctx.log.warning(f"{name} / {step.get('name')} exited {step.get('exitCode')}:\n"
                                + "\n".join(lines[-25:]))
                ctx.reason("step", f"{name} / {step.get('name')}",
                           f"exited {step.get('exitCode')}: " + "\n".join(decisive(lines)),
                           f"read the step log: {ctx.host_path(step['log'])}")


_GRADLE_ERROR = re.compile(r"\.(java|kt|groovy|scala):\d+:\s*(error|e):|^e: |^\s*\S+ > .+ FAILED$")


def decisive(lines: list[str], limit: int = 20) -> list[str]:
    """The lines of a failed step's log that say why it failed, at most ``limit``: Gradle's "What went wrong"
    block with the compiler errors and failed tests before it, else the last Python traceback, else unittest's
    failure blocks, else the log's last lines. Gradle's closing advice (--stacktrace, --scan, BUILD FAILED) is what
    a log's last lines usually are, and says nothing about the failure."""
    wrong = [i for i, line in enumerate(lines) if line.strip() == "* What went wrong:"]
    if wrong:
        start = wrong[-1]
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith(("* Try:", "* Get more help",
                                                                                     "BUILD FAILED"))), len(lines))
        block = [line for line in lines[start + 1:end] if line.strip()]
        found = [line.strip() for line in lines[:start] if _GRADLE_ERROR.search(line)]
        return (found[:limit // 2] + block)[:limit]
    traceback = [i for i, line in enumerate(lines) if line.startswith("Traceback (most recent call last):")]
    if traceback:
        start = traceback[-1]
        end = next((i + 1 for i in range(start + 1, len(lines)) if lines[i] and not lines[i][0].isspace()),
                   len(lines))
        block = lines[start:end]
        return block if len(block) <= limit else block[:2] + ["  ..."] + block[-(limit - 3):]
    failures = [i for i, line in enumerate(lines) if line.startswith(("FAIL:", "ERROR:"))]
    if failures:
        start = failures[0]
        end = next((i for i in range(start, len(lines)) if lines[i].startswith("Ran ")), len(lines))
        return [line for line in lines[start:end] if line.strip() and set(line.strip()) - set("=-")][:limit]
    return lines[-12:]


# ---------------------------------------------------------------------------------------------
# commands

GRADLE_LAUNCHER = """import os, subprocess, sys
# Written by Workbench's ci for one run: the set's Gradle with the set's arguments. Its own streams are handed to
# Gradle by name: a child of a process with no console (pythonw on Windows) is given no handles otherwise.
args = {args!r}
streams = dict(stdin=sys.stdin if sys.stdin is not None else subprocess.DEVNULL,
               stdout=sys.stdout if sys.stdout is not None else subprocess.DEVNULL,
               stderr=sys.stderr if sys.stderr is not None else subprocess.STDOUT)
for stream in (sys.stdout, sys.stderr):
    if stream is not None:
        stream.flush()
sys.exit(subprocess.call([*args, *sys.argv[1:]], **streams))
"""


def _stand_ins(ctx: Context, work: Path, wanted: dict, revision: str = "") -> list[str]:
    """Gradle arguments for stand-ins: each project's files, as CI built them for the tree given (its build under the
    set ``revision`` when the Store keeps one), laid out in a folder at the paths its build left them (so set.base
    finds each by its glob) and named with -Pset.with.<name>."""
    import shutil as copier
    from wb_core import artifacts as store
    root = _store_root(ctx)
    args = []
    for name, tree in sorted((wanted or {}).items()):
        kept = store.find(root, name, str(tree), revision=revision)
        if not kept or not kept.get("artifacts"):
            raise EnvironmentProblem(f"the Store holds nothing of {name} built at tree {str(tree)[:12]}: run its checks "
                                     "first (wb check does, for --with)")
        folder = work / "stand-ins" / name
        for file_name, item in kept["artifacts"].items():
            target = folder / (item.get("from") or file_name).replace("\\", "/")
            target.parent.mkdir(parents=True, exist_ok=True)
            copier.copyfile(store.path_of(root, item["sha256"], file_name), target)
        args.append(f"-Pset.with.{name}={folder}")
        ctx.log.info(f"{name} stands in from tree {str(tree)[:12]}: {len(kept['artifacts'])} file(s)")
    return args


def _tools_wanted(config) -> dict[str, set[str]]:
    """Each project whose tree lends this config's checks files (tools = ['<project>:<glob>']), with its globs."""
    wanted: dict[str, set[str]] = {}
    for job in config.jobs.values():
        for item in job.get("tools") or []:
            project, glob = str(item).split(":", 1)
            wanted.setdefault(project, set()).add(glob)
    return wanted


def _tools_commits(ctx: Context, projects, lines: dict, revision: str = "") -> dict[str, str]:
    """The commit each project's files are lent from: its line's in the set (``lines``), else, for a project with no
    line, its branch in its home repository (origin's when it has a remote, never whatever its home checkout happens
    to have checked out), which the run's log names."""
    found = {}
    for project in sorted(projects):
        entry = _project(ctx, project)
        source = entry["source"]
        line = lines.get(project)
        if line:
            found[project] = _resolve(ctx, source, line["commit"])
            continue
        branch = str(entry.get("branch") or "main")
        git_dir = str(_git_dir(ctx, source))
        ref = next((r for r in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}", "HEAD")
                    if _git(ctx, ["--git-dir", git_dir, "rev-parse", "--verify", "-q", f"{r}^{{commit}}"],
                            check=False)), "HEAD")
        found[project] = _resolve(ctx, source, ref)
        ctx.log.info(f"tools: {project} has no line in the set {revision[:12] or '(none)'}; {ref} at "
                     f"{found[project][:12]}")
    return found


def _tools(ctx: Context, config, work: Path, revision: str) -> dict[str, str]:
    """Files a check reads from another project's tree (tools = ['<project>:<glob>']), exported at the commit the
    run's set names for that project (a project with no line: its branch in its home repository), into the folder beside the
    clone where its checkout would be, so the tools that look for a sibling checkout find them there. Returns each
    project with the commit its files came from."""
    import fnmatch
    import io
    import tarfile
    from wb_core import setfile
    wanted = _tools_wanted(config)
    if not wanted:
        return {}
    sets = _store_root(ctx).parent / "sets"
    revision = revision or setfile.read_head(sets) or ""
    try:
        lines = (setfile.read_export(sets, revision).get("projects") or {}) if revision else {}
    except setfile.SetError as error:
        raise EnvironmentProblem(f"tools: the set {revision[:12]} cannot be read: {error}") from None
    commits = _tools_commits(ctx, wanted, lines, revision)
    laid = {}
    for project, globs in sorted(wanted.items()):
        source = _project(ctx, project)["source"]
        sha = commits[project]
        git_dir = str(_git_dir(ctx, source))
        names = _git(ctx, ["--git-dir", git_dir, "ls-tree", "-r", "--name-only", sha]).splitlines()
        chosen = sorted(n for n in names if any(fnmatch.fnmatchcase(n, g) for g in globs))
        if not chosen:
            raise EnvironmentProblem(f"tools: nothing in {project} at {sha[:12]} matches {', '.join(sorted(globs))}")
        done = subprocess.run(["git", "--git-dir", git_dir, "archive", "--format=tar", sha, "--", *chosen],
                              env={**os.environ, **GIT_SAFE}, capture_output=True)
        if done.returncode != 0:
            raise EnvironmentProblem(f"tools: git archive of {project} at {sha[:12]} failed: "
                                     + done.stderr.decode(errors="replace")[-300:])
        target = work / source.name
        with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
            archive.extractall(target, filter="data")
        laid[project] = sha
        ctx.log.info(f"tools: {len(chosen)} file(s) of {project} at {sha[:12]} beside the clone ({target.name})")
    return laid


def _identity_of(config, doc: dict, tools: dict[str, str] | None = None) -> dict[str, str]:
    """WB_SET_IDENTITY, a digest of the set's platform and of the lines, holds and third entries the project uses
    (and, when its checks read another project's files, the commits those come from), WB_JDK_IDENTITY, a digest
    of the platform's JDK builds, and WB_USES_IDENTITY, a digest of the SHA-256 of each third entry the project's
    [uses] names and of each hold that applies to it ("" when there are none), for a project.toml config under the
    set ``doc``. The last two are what a pure check's key takes from the set."""
    import hashlib
    uses = set((config.data.get("uses") or {}).keys())
    me = config.settings.get("name")
    lines = {n: line for n, line in (doc.get("projects") or {}).items() if n in uses}
    thirds = {n: entry for n, entry in (doc.get("third") or {}).items() if n in uses}
    holds = {n: hold for n, hold in (doc.get("holds") or {}).items()
             if n.split(":")[0].split("@")[0] in uses or n.split("@")[-1] == me}
    platform = doc.get("platform") or {}

    def digest(value) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    # The bytes alone: a third entry's file (sha256) or files ({kind: sha256}), a hold's artifacts. A hold for another
    # consumer (<project>:<artifact>@<consumer>) is not this project's view, so it does not move its pure checks.
    used = {f"third {n}": {"sha256": entry.get("sha256"), "files": entry.get("files")} for n, entry in thirds.items()}
    used.update({f"hold {n}": {a: (art or {}).get("sha256") for a, art in ((hold or {}).get("artifacts") or {}).items()}
                 for n, hold in holds.items() if n.partition("@")[2] in ("", me)})
    parts = {"platform": platform, "lines": lines, "holds": holds, "third": thirds}
    if tools:  # left out when there are none, so a project that reads no other tree keeps the identity it had
        parts["tools"] = dict(sorted(tools.items()))
    return {"WB_SET_IDENTITY": digest(parts), "WB_JDK_IDENTITY": digest(platform.get("jdk") or {}),
            "WB_USES_IDENTITY": digest(used) if used else ""}


def _set_identity(ctx: Context, config, revision: str, tools: dict[str, str] | None = None) -> dict[str, str]:
    """For a project that builds from a set (project.toml): its identities under the set ``revision`` (_identity_of),
    ``tools`` being the commits its checks' tools files came from. Empty for a project whose named checks file is in
    the engine's own format (not a project.toml), or with no set revision."""
    from wb_core import setfile
    if config.path.name != engine.PROJECT_FILE or not revision:
        return {}
    try:
        doc = setfile.read_export(_store_root(ctx).parent / "sets", revision)
    except setfile.SetError:
        return {}
    return _identity_of(config, doc, tools)


def pass_keys(ctx: Context, config, tree: str, doc: dict, revision: str = "") -> tuple[str, dict[str, str]]:
    """The set identity of a project.toml config under the set ``doc``, and the key ({check: key}) each of its
    checks has on ``tree`` there: what a run against that set (ci.run for a container check, ci.host-run for a host
    check) files its pass records under."""
    from wb_core import passes
    tools = _tools_commits(ctx, _tools_wanted(config), doc.get("projects") or {}, revision)
    identity = _identity_of(config, doc, tools)["WB_SET_IDENTITY"]
    return identity, {check: passes.key(check, tree, identity) for check in config.jobs}


def _gradle_launcher(ctx: Context, work: Path, revision: str, extra: list | None = None) -> tuple[Path, str]:
    """The launcher {gradle} runs: the Gradle distribution the set's platform names, from the Store, with -Pset.dir
    (the run's export of the set), -Pset.store, -Pset.plugins, -Pset.exact=true and the platform's JDK builds as
    Gradle's only installations. Without that Gradle in the Store, the launcher says what fetches it."""
    from wb_core import setfile
    root = _store_root(ctx)
    sets = root.parent / "sets"
    launcher = work / "gradle-launcher.py"
    revision = revision or setfile.read_head(sets) or ""
    try:
        platform = setfile.read_export(sets, revision).get("platform") or {} if revision else {}
    except setfile.SetError:
        platform = {}
    version = str((platform.get("gradle") or {}).get("version") or "")
    found = sorted((root / "gradle" / version).glob("*/bin/gradle")) if version else []
    if not found:
        why = (f"no Gradle {version} in the Store for set {revision[:12]}: wb run store.platform" if version
               else "no set revision for this run: wb work sync, or name one with set=<revision>")
        launcher.write_text(f"import sys\nsys.exit('{{gradle}}: {why}')\n", encoding="utf-8")
        return launcher, "", ""
    jdks = []
    for major, jdk in sorted((platform.get("jdk") or {}).items()):
        jdks += [str(p) for p in sorted((root / "jdks" / str(jdk.get("build")) / "linux").glob("*")) if p.is_dir()]
    # Through sh: a distribution unpacked from a zip may carry no execute bit on bin/gradle.
    args = ["sh", str(found[0]), f"-Pset.dir={sets / revision}", f"-Pset.store={root}",
            f"-Pset.plugins={(root / 'plugins').resolve().as_uri()}",
            "-Pset.exact=true", "-Porg.gradle.java.installations.auto-detect=false",
            "-Porg.gradle.java.installations.auto-download=false"]
    if jdks:
        args.append(f"-Porg.gradle.java.installations.paths={','.join(jdks)}")
    args += list(extra or [])
    launcher.write_text(GRADLE_LAUNCHER.format(args=args), encoding="utf-8")
    # The same values for a ./gradlew a step script starts: Gradle reads org.gradle.project.* system properties from
    # GRADLE_OPTS as the build's properties, so that build resolves the same set, Store and JDKs.
    opts = " ".join("-Dorg.gradle.project." + a[2:] for a in args if a.startswith("-P") and " " not in a)
    return launcher, revision, opts


def _checkout(ctx: Context, project: str, entry: dict, commit: str, checkout, work: Path) -> dict:
    """The clean tree a run tests, under ``work``: the project cloned at ``commit`` (with its working tree laid over it
    for commit=worktree) and each repository its jobs file pins, at its pin. Returns the clone's root, the commit,
    the engine's config with the run records' folder and the pinned commits."""
    source = entry["source"]
    tree_source = Path(checkout) if checkout else source  # whose working tree commit=worktree runs
    if checkout:
        if commit != "worktree":
            raise ParamError("checkout names a working tree to run; give it with commit=worktree")
        same = _common_dir(_git_dir(ctx, tree_source)).resolve() == _common_dir(_git_dir(ctx, source)).resolve()
        if not same:
            raise ParamError(f"{checkout} is not a checkout of {project}'s repository")
    records = _records(ctx, project)
    records.mkdir(parents=True, exist_ok=True)
    root = work / source.name
    worktree = commit == "worktree"
    sha = _resolve(ctx, tree_source, "HEAD" if worktree else commit)
    ctx.progress("clone", msg=f"{project} at {sha[:12]}" + (" with its working tree" if worktree else ""))
    _clone(ctx, source, root, sha)
    if worktree:
        if ctx.machine == "host":  # the host's git reads its own excludes and config
            _overlay_worktree(ctx, tree_source, root, [], {})
        else:
            _overlay_worktree(ctx, tree_source, root, list(ctx.config.get("excludes") or []),
                              dict(ctx.config.get("git_config") or {}))
    if not any((root / name).is_file() for name in _jobs_names(entry)):
        raise ParamError(f"{project} {sha[:12]} has no {_jobs_name(entry)}, so there are no jobs to run"
                         + ("" if commit != "HEAD" else "; that is the checkout's HEAD, so name another with "
                            "commit=<sha or branch>"))
    config = _load(root, entry, records)
    pinned = {}
    for repository in config.repositories[1:]:
        relative = os.path.relpath(repository.path, root)
        other = (source / relative).resolve()
        at = "HEAD"
        if repository.pin_file:
            try:
                lock = json.loads((root / repository.pin_file).read_text(encoding="utf-8"))
                pin = engine.pin_value(lock, repository.pin_key)
            except (OSError, ValueError, KeyError, TypeError):
                raise EnvironmentProblem(f"{repository.pin_file} names no {repository.name} commit") from None
            at = str(pin)
        other_sha = _resolve(ctx, other, at)
        ctx.progress("clone", msg=f"{repository.name} at {other_sha[:12]}")
        _clone(ctx, other, (root / relative).resolve(), other_sha)
        pinned[repository.name] = other_sha
    return {"root": root, "commit": sha, "worktree": worktree, "config": config, "pinned": pinned,
            "records": records}


def _environment(ctx: Context, entry: dict, config, root: Path, work: Path, set: str, stand_ins: dict | None,
                 cold: bool, clean: bool = False) -> dict:
    """What a run's steps get: the JDKs, the Gradle home, the pin cache, the {gradle} launcher on the set, the files
    another project's tree lends its checks, the set's identities and the project's env; and {python}. A ``clean``
    run (its tree a commit, not a working tree, against no stand-in) gets the Gradle home's build cache."""
    major = str(entry["jdk"] if "jdk" in entry else ctx.config.get("jdk", "26"))  # "": no JAVA_HOME
    pins = _folder(ctx, "pin_cache", _state() / "cache" / "pins")
    pins.mkdir(parents=True, exist_ok=True)
    gradle_home, served = _gradle_home(ctx)
    from wb_core import setfile
    head = set or (setfile.read_head(_store_root(ctx).parent / "sets") or "" if stand_ins else "")
    launcher, set_revision, gradle_opts = _gradle_launcher(ctx, work, set, _stand_ins(ctx, work, stand_ins or {}, head))
    # The revision the run's set identity and tools are read from: the one {gradle} builds against, else the one asked
    # for, else the head wb last exported (as set.land and set.reach read it, so their keys are this run's).
    revision = set_revision or set or setfile.read_head(_store_root(ctx).parent / "sets") or ""
    set_revision = set_revision or revision
    tools = _tools(ctx, config, work, revision)
    identities = _set_identity(ctx, config, revision, tools)
    identity = {"set": identities.get("WB_SET_IDENTITY", ""), "jdk": identities.get("WB_JDK_IDENTITY", ""),
                "uses": identities.get("WB_USES_IDENTITY", ""),
                # a pure check's key covers the files it reads from another project, as laid out here
                "tools": {p: str(work / _project(ctx, p)["source"].name) for p in tools}}
    env = {**_jdk_env(ctx, major), "GRADLE_USER_HOME": str(gradle_home), **_read_only_cache(ctx, gradle_home),
           "WB_PIN_CACHE": str(pins),
           "WB_GRADLE": str(launcher), **({"GRADLE_OPTS": gradle_opts} if gradle_opts else {}),
           **{k: str(v) for k, v in (entry.get("env") or {}).items()}, **({"WB_COLD": "1"} if cold else {})}
    if clean and not cold and not stand_ins:
        # The Gradle property switches the cache on (setting it from an init script is deprecated in Gradle 9);
        # the init script points it at the folder.
        env["WB_BUILD_CACHE"] = str(gradle_home / "caches" / CACHE_FOLDER)
        env["GRADLE_OPTS"] = " ".join(filter(None, [env.get("GRADLE_OPTS"), CACHE_PROPERTY]))
    python = _python(ctx, root, [str(r) for r in entry.get("python") or config.data.get("project", {}).get("python")
                                 or []])
    return {"env": env, "python": python, "served": served, "set": set_revision, "tools": tools,
            "identity": identity}


def _engine_options(ctx: Context, targets: list[str], run_id: str, records: Path, if_needed: bool,
                    keep_going: bool, dry_run: bool, cold: bool = False) -> dict:
    """What the engine is asked: the targets and the run's options. It runs inside this job's reservation: the job
    id names its run, and its budget is what the scheduler holds for the job, not the machine. Cold: every job runs,
    none vouched for by an earlier pass or its input cache, and no build cache is read."""
    return {"targets": list(targets), "run_id": run_id, "runs": records,
            "memory": float(ctx.reservation["mem_gb"]) if ctx.reservation.get("mem_gb") else None,
            "no_cache": cold, "if_needed": if_needed and not cold, "keep_going": keep_going, "dry_run": dry_run}


def _options_text(options: dict) -> str:
    flags = [name.replace("_", "-") for name in ("no_cache", "if_needed", "keep_going", "dry_run") if options[name]]
    return " ".join([*options["targets"], *(f"--{flag}" for flag in flags)])


def _container_targets(ctx: Context, config, targets: list[str]) -> list[str]:
    """The targets a container run is given: as asked, unless they take in host checks (``on = "host"`` or
    ``gpu = true``; ``all`` names every check), which only ci.host-run runs. Then the container checks they take in,
    by name, and a log line naming the host checks left out; nothing else left is refused."""
    try:
        ordered = engine.resolve(config, targets)
    except engine.ToolError:
        return targets  # the engine says what is wrong with them
    host = [name for name in ordered if engine.on_host(config.jobs[name])]
    if not host:
        return targets
    rest = [name for name in ordered if name not in host]
    needing = [name for name in rest if set(config.jobs[name].get("needs") or []) & set(host)]
    if needing:
        raise ParamError(f"{', '.join(needing)} need(s) {', '.join(host)}, which run(s) on the host; a container "
                         "check cannot wait for a host check")
    if not rest:
        raise ParamError(f"{', '.join(host)} run(s) on the host, not in the container: wb check {' '.join(host)} "
                         "runs them there (ci.host-run)")
    ctx.log.info(f"left to the host: {', '.join(host)} (wb check {' '.join(host)} runs them there)")
    return rest


def run(ctx: Context, project: str, commit: str, if_needed: bool, keep_going: bool, keep: bool, dry_run: bool,
        checks: list | None = None, checkout=None, cold: bool = False,
        set: str = "", stand_ins: dict | None = None):
    entry = _project(ctx, project)
    names = [str(name) for name in checks or []]  # empty: the gate list
    steps = _step_user()
    step_user = steps.engine_user if steps else None
    if steps:
        # The clean trees a run's steps build in, and their home, live in the steps' area, never in Workbench's state;
        # the folders above them are passed through only, and the run's own are its group's, no other run's.
        from wb_core import steps as step_users
        trees, homes = step_users.passage(steps.area / "trees", steps), step_users.passage(steps.area / "homes", steps)
        work, home = trees / f"{project}-{ctx.job}", homes / f"{project}-{ctx.job}"
        pin_view = homes / f"{project}-{ctx.job}.pins"
    else:
        work, home, pin_view = _folder(ctx, "workdir", _state() / "ci" / "trees") / f"{project}-{ctx.job}", None, None
    try:
        tree = _checkout(ctx, project, entry, commit, checkout, work)
        if steps:
            # the run's folder: this process's, its steps' group may pass and read (2750), no other run may enter
            os.chown(work, -1, steps.gid)
            os.chmod(work, 0o2750)
            for checkout_folder in [p for p in work.iterdir() if p.is_dir() and (p / ".git").exists()]:
                _open_to_steps(checkout_folder, steps.gid)
            home.mkdir(parents=True, exist_ok=True)
            os.chown(home, -1, steps.gid)
            os.chmod(home, 0o2770)
        steps_run = _steps_run_folder(work, steps) if steps else None
        root, sha, worktree, config, pinned = (tree[k] for k in ("root", "commit", "worktree", "config", "pinned"))
        records = tree["records"]
        jobs_file = _jobs_copy(root, entry, records, work)
        prepared = _environment(ctx, entry, config, root, work, set, stand_ins, cold, clean=not worktree)
        served, set_revision, tools = prepared["served"], prepared["set"], prepared["tools"]
        if stand_ins:
            # Against stand-in bytes a run vouches for nothing: its records go one level down, where the gate, which
            # reads <records>/<run>/summary.json, never counts them, and its step logs stay readable.
            records = records / "stand-ins"
            records.mkdir(parents=True, exist_ok=True)
        targets = names or [config.workflow]
        targets = _container_targets(ctx, config, targets)
        # Against stand-ins an earlier run's summary may be of other stand-ins' bytes: every job runs, so what it
        # builds is kept under these stand-ins' key.
        options = _engine_options(ctx, targets, ctx.job, records, if_needed and not stand_ins, keep_going, dry_run,
                                  cold)
        ctx.progress("jobs", msg=_options_text(options))
        step_env = {**prepared["env"], **({"HOME": str(home)} if home else {})}
        pins = Path(prepared["env"]["WB_PIN_CACHE"])
        if pin_view is not None:
            # the cache is Workbench's: the steps, another user here, get a view of it that they may add to
            step_env["WB_PIN_CACHE"] = str(_pin_view(pins, pin_view, steps))
        document = _engine(ctx, root, jobs_file, options, step_env, prepared["python"],
                           identity=prepared["identity"], step_user=step_user, steps_run_dir=steps_run)
        if pin_view is not None:
            for name in _keep_pins(pin_view, pins):
                ctx.log.info(f"pin cache: kept {name}, which a step fetched")
        _failing_tails(ctx, (document.get("result") or {}).get("jobs") or {})
        for message in document.get("messages") or []:
            if message.get("level") == "warn":  # what the engine left out of the records, and the like
                ctx.log.warning(str(message.get("text")))
        # The tree the run vouches for: the engine's record of it, or, when every check had passed already and the
        # engine ran nothing, the clone's.
        tested = (document.get("result") or {}).get("trees") or {}
        own_tree = tested.get(config.tested[0].name) if tested else (
            None if stand_ins or dry_run else engine.working_tree(root, records, {**os.environ, **GIT_SAFE}))
    finally:
        if not keep:
            _remove_step_tree(work, step_user)
            if home is not None:
                _remove_step_tree(home, step_user)
            if pin_view is not None:
                _remove_step_tree(pin_view, step_user)
    result = document.get("result") or {}
    status = document.get("status")
    jobs_done = result.get("jobs") or {}
    for name, job in jobs_done.items():
        seconds = sum(step.get("seconds") or 0 for step in job.get("steps") or [])
        if seconds:
            ctx.measure("job_seconds", round(seconds, 1), "s", job=name)
    run_id = result.get("runId")
    if run_id and (records / run_id).is_dir():
        ctx.output("run", records / run_id)
    # Built against stand-ins, the files are kept under the tree and the stand-ins' keys (artifacts.built_key), where a
    # launch with the same stand-ins finds them and nothing that reads the line's build does. Each build is kept under
    # the set identity it ran under too, so a tree whose bytes depend on the set has each set's files.
    identity = prepared["identity"].get("set") or ""
    stored = {} if result.get("treesChanged") else _store_artifacts(ctx, project, sha, result.get("trees") or {},
                                                                    records, run_id, jobs_done, stand_ins or None,
                                                                    identity, set_revision)
    failed = [n for n, j in jobs_done.items() if j.get("status") == "failed"]
    passed = [n for n, j in jobs_done.items() if j.get("status") == "passed"]
    trees = result.get("trees") or {}
    recorded = {} if result.get("treesChanged") or stand_ins or dry_run or not own_tree else _record_passes(
        ctx, project, sha, own_tree, config, prepared["identity"].get("set") or "", set_revision, jobs_done,
        list(result.get("alreadyPassed") or []), run_id)
    _conclude(ctx, project, sha, document, jobs_done, passed)
    return {"project": project, "commit": sha, "worktree": worktree, "pinned": pinned, "run": run_id,
            "trees": trees, "passed": passed, "failed": failed, "repository": served, "stored": stored,
            "engine": result, "set": set_revision, "identity": identity, "stand_ins": dict(stand_ins or {}),
            "tools": tools,
            "passes": recorded.get("passes", {}), "gate": recorded.get("gate")}


def _record_passes(ctx: Context, project: str, sha: str, tree: str, config, identity: str, revision: str,
                   jobs_done: dict, already: list, run_id: str | None, host: bool = False) -> dict:
    """Writes the Store's pass record of each check that passed (or had passed for these trees already, which the
    engine read from CI's run summaries) under its key, and the tree's gate record once every gate check has one
    under this set identity. A run records the checks that are its own to run: ci.run the container checks, ci.host-run
    (``host``) the host checks, so a gate that lists both has its record only when both runs have passed. Only for a
    project.toml project: one whose named checks file is in the engine's own format is judged by its run summaries."""
    from wb_core import passes, setfile
    if config.path.name != engine.PROJECT_FILE:
        return {}
    root = _store_root(ctx)
    try:
        platform = setfile.read_export(root.parent / "sets", revision).get("platform") or {} if revision else {}
    except setfile.SetError:
        platform = {}
    jdks = {str(major): str((jdk or {}).get("build") or "") for major, jdk in (platform.get("jdk") or {}).items()}
    written, unwritten = {}, []
    for name in [*[n for n, j in jobs_done.items() if j.get("status") == "passed"], *already]:
        if name in written or name not in config.jobs or engine.on_host(config.jobs[name]) != host:
            continue
        job = jobs_done.get(name) or {}
        digest = passes.key(name, tree, identity)
        record = {"commit": sha, "set": revision, "identity": identity, "job": ctx.job,
                  "run": job.get("cached") or (run_id if name in jobs_done else None),
                  "artifacts": {f: {"sha256": item["sha256"], "file": f} for f, item in (job.get("artifacts") or {}).items()},
                  "jdks": jdks, "runner": "host" if host else os.environ.get("WB_IMAGE_DIGEST") or ""}
        if name not in jobs_done:
            record["vouched_by"] = "an earlier run's summary in CI's records"
        try:
            passes.write(root, project, tree, name, digest, record)
        except (OSError, passes.PassError) as error:
            ctx.reason("store", name, f"no pass record written: {error}", None)
            unwritten.append(name)
            continue
        written[name] = digest
    required = config.required()
    keys = {check: passes.key(check, tree, identity) for check in required}
    gate = None
    if passes.passed(root, project, tree, keys) == set(required):
        passes.write_gate(root, project, tree, {"commit": sha, "set": revision, "identity": identity,
                                                "checks": keys, "job": ctx.job})
        gate = str(tree)
        ctx.log.info(f"{project} tree {tree[:12]}: every gate check has passed under set {revision[:12] or '(none)'}"
                     "; the gate record is in the Store")
    return {"passes": written, "gate": gate, "unwritten": unwritten}


def _conclude(ctx: Context, project: str, sha: str, document: dict, jobs_done: dict, passed: list):
    """The run's outcome from the engine's document: a failed job is a finding, a refusal a usage or environment
    problem, else a summary of what passed."""
    status = document.get("status")
    failed = [n for n, j in jobs_done.items() if j.get("status") == "failed"]
    if status == "finding" or failed:
        ctx.finding(f"{project}: {', '.join(failed) or 'a job'} failed at {sha[:12]}")
    elif status == "usage":
        raise ParamError(document.get("summary") or "; ".join(m.get("text", "") for m in document.get("messages") or [])
                         or "the actions engine refused the arguments")
    elif status == "environment":
        raise EnvironmentProblem(document.get("summary") or "the actions engine could not run")
    else:
        ctx.summary(f"{project} at {sha[:12]}: {len(passed)} job(s) passed"
                    + (f", {len(jobs_done) - len(passed)} skipped" if len(jobs_done) > len(passed) else "")
                    + ("" if jobs_done else f" ({document.get('summary') or 'nothing to run'})"))


def _store_artifacts(ctx: Context, project: str, sha: str, trees: dict, records: Path, run_id: str | None,
                     jobs_done: dict, against: dict | None = None, identity: str = "", revision: str = "") -> dict:
    """Keeps what each passed producing job built (its ``artifacts``) in the Store, by SHA-256 and under the
    project's tree (and the set ``identity`` the run had, under set ``revision``), and in the pin cache. The copy
    comes from the run record, which the engine wrote after the job passed and its trees held still; a run whose
    trees moved records no pass and keeps nothing."""
    from wb_core import artifacts as store, filelock
    tree = next(iter(trees.values()), None)  # the project's own tree comes first
    if not run_id or not tree:
        return {}
    root = _folder(ctx, "store", _state() / "store")
    pins = _folder(ctx, "pin_cache", _state() / "cache" / "pins")
    kept = {}
    for name, job in jobs_done.items():
        if job.get("status") != "passed" or job.get("cached"):
            continue
        for file_name, item in (job.get("artifacts") or {}).items():
            source = records / run_id / name / "artifacts" / file_name
            try:
                store.put(root, source, item["sha256"], pins)
            except (OSError, store.StoreError) as error:
                ctx.reason("store", file_name, f"not kept: {error}", None)
                continue
            kept[file_name] = {"sha256": item["sha256"], "bytes": item.get("bytes"), "job": name, "run": run_id,
                               "from": item.get("from")}  # where in the tree the build left it
    for file_name, item in kept.items():
        if project == "set" and file_name.startswith("set-plugins-") and file_name.endswith(".zip"):
            placed = _store_plugins(root, store.path_of(root, item["sha256"], file_name))
            ctx.log.info(f"the Set's plugins from {file_name}: {placed} file(s) added to the Store's plugins folder")
    if kept:
        try:
            # merged with what another run of the tree records at once
            store.record(root, project, tree, sha, kept, against, identity, revision)
        except (OSError, store.StoreError, filelock.LockTimeout) as error:
            ctx.reason("store", f"{project} {tree[:12]}", f"the index was not written: {error}",
                       "run the check again once the Store's index entry is readable")
            return {}
        ctx.log.info(f"kept {len(kept)} artifact(s) of {project} tree {tree[:12]}"
                     + (f" built against {', '.join(f'{n} {k[:12]}' for n, k in sorted(against.items()))}"
                        if against else "") + " in the Store: "
                     + ", ".join(f"{n} {k['sha256'][:12]}" for n, k in kept.items()))
    return kept


# ---------------------------------------------------------------------------------------------
# the Store's own commands

def _store_root(ctx: Context) -> Path:
    return _folder(ctx, "store", _state() / "store")


def store_verify(ctx: Context, project: str, commit: str = "", again: bool = False):
    """Rebuilds what the Store keeps for a project cold, at the commit it was built from and against the set it was
    built under (while that set's export is kept), and records whether the bytes came out the same as the build
    under the set identity the rebuild ran under. By default every tree not yet verified; ``commit`` picks one,
    ``again`` redoes them."""
    from wb_core import artifacts as store
    _project(ctx, project)
    root = _store_root(ctx)
    chosen = store.entries(root, project)
    if commit:
        chosen = [e for e in chosen if any(c.startswith(commit) for c in e.get("commits") or [])]
        if not chosen:
            raise ParamError(f"the Store keeps nothing of {project} built at {commit}")
    elif not again:
        chosen = [e for e in chosen if not e.get("verified")]
    verdicts, failed = [], []
    for entry in chosen:
        built_at = entry["commits"][0]
        jobs = sorted({item["job"] for item in entry["artifacts"].values()})
        built_under = _built_under(root, entry)
        ctx.progress("rebuild", msg=f"{project} tree {entry['tree'][:12]} at {built_at[:12]}: {', '.join(jobs)}"
                     + (f" against set {built_under[:12]}" if built_under else ""))
        envelope = ctx.call("ci.run", project=project, commit=built_at, checks=jobs, cold=True, if_needed=False,
                            **({"stand_ins": entry["against"]} if entry.get("against") else {}),
                            **({"set": built_under} if built_under else {}))
        ran = ((envelope.get("data") or {}).get("engine") or {}).get("jobs") or {}
        # Compared with the build under the set identity the rebuild ran under: a file whose bytes depend on the set
        # is another set's file under another identity, not a rebuild that came out different.
        identity = str((envelope.get("data") or {}).get("identity") or "")
        under = store.find(root, project, store.key_of(entry), identity) or entry
        differ = []
        for name, item in under["artifacts"].items():
            rebuilt = ((ran.get(item["job"]) or {}).get("artifacts") or {}).get(name) or {}
            if rebuilt.get("sha256") != item["sha256"]:
                differ.append({"name": name, "kept": item["sha256"], "rebuilt": rebuilt.get("sha256")})
        complete = envelope.get("outcome") == "ok" and all(
            (ran.get(job) or {}).get("status") == "passed" for job in jobs)
        verdict = {"job": envelope.get("job"), "commit": built_at, "reproduced": complete and not differ,
                   "differ": differ, **({"identity": identity} if identity else {}),
                   **({"set": built_under} if built_under else {}),
                   **({} if complete else {"rebuild": envelope.get("outcome") or "failed"})}
        store.note_verified(root, project, store.key_of(entry), verdict)
        verdicts.append({"tree": entry["tree"], **verdict})
        if not verdict["reproduced"]:
            failed.append(entry["tree"])
            what = (", ".join(f"{d['name']} {d['kept'][:12]} -> {(d['rebuilt'] or 'nothing')[:12]}" for d in differ)
                    or f"the rebuild ended {verdict.get('rebuild')}")
            ctx.reason("store", f"{project} {entry['tree'][:12]}", f"did not rebuild to its bytes: {what}",
                       f"wb job {envelope.get('job')}")
    if failed:
        ctx.finding(f"{project}: {len(failed)} of {len(chosen)} tree(s) did not rebuild to the Store's bytes")
    else:
        ctx.summary(f"{project}: {len(chosen)} tree(s) rebuilt cold to the Store's bytes"
                    if chosen else f"{project}: nothing in the Store waits for a rebuild")
    return {"project": project, "verified": verdicts}


def _built_under(root: Path, entry: dict) -> str:
    """The set revision an index entry's first build ran under, when the Store still has its export; else "" (the
    rebuild runs against the head, as it did before builds were kept by identity)."""
    from wb_core import artifacts as store, setfile
    first = next(iter(entry.get("artifacts", {}).values()), {}).get("identity") or ""
    build = store.build_of(entry, first) if first else None
    for revision in (build[1].get("sets") or []) if build else []:
        try:
            setfile.read_export(root.parent / "sets", revision)
        except setfile.SetError:
            continue
        return revision
    return ""


def store_export(ctx: Context, to: str, project: str = "", commit: str = ""):
    """Copies what the Store keeps (one project's, or its tree at one commit) and every seeded file into a folder
    laid out as a Store, for a backup or another machine's ``store.import``."""
    from wb_core import artifacts as store
    root = _store_root(ctx)
    trees = None
    if commit:
        if not project:
            raise ParamError("commit names a build of one project; give project too")
        trees = {e["tree"] for e in store.entries(root, project)
                 if any(c.startswith(commit) for c in e.get("commits") or [])}
        if not trees:
            raise ParamError(f"the Store keeps nothing of {project} built at {commit}")
    try:
        counts = store.export(root, Path(to), project or None, trees)
    except store.StoreError as error:
        raise EnvironmentProblem(str(error)) from None
    ctx.summary(f"exported {counts['entries']} build(s), {counts['files']} file(s) and {counts['seeded']} seeded "
                f"file(s) to {ctx.host_path(to)}")
    return counts


def store_import(ctx: Context, source: str):
    """Takes a folder ``store.export`` wrote into the Store, every file re-hashed first."""
    from wb_core import artifacts as store
    try:
        counts = store.import_from(_store_root(ctx), Path(source),
                                   _folder(ctx, "pin_cache", _state() / "cache" / "pins"))
    except store.StoreError as error:
        raise EnvironmentProblem(str(error)) from None
    ctx.summary(f"imported {counts['files']} file(s) and {counts['seeded']} new seeded file(s)")
    return counts


def _store_plugins(root: Path, packed: Path) -> int:
    """Unpacks the Set's plugins (a Maven folder its logic check packed, one version per logic id) into the Store's
    plugins folder. A file is written once and never replaced; Maven's metadata files are left out, since a build asks
    for an exact version and every landed logic id stays resolvable."""
    import zipfile
    target = root / "plugins"
    placed = 0
    with zipfile.ZipFile(packed) as archive:
        for info in archive.infolist():
            name = info.filename
            if info.is_dir() or Path(name).name.startswith("maven-metadata"):
                continue
            path = (target / name).resolve()
            if not path.is_relative_to(target.resolve()):
                raise EnvironmentProblem(f"{packed.name}: {name} would be written outside the plugins folder")
            data = archive.read(info)
            if path.is_file():
                held = path.read_bytes()
                if held == data:
                    continue
                if held:  # whole bytes of another build: a logic id's files are never replaced
                    raise EnvironmentProblem(f"the Store's plugins folder holds other bytes at {name}; a logic id's "
                                             "files are never replaced")
                with filelock.healing(path):  # left empty by a crash: no file, so it is written again
                    if path.is_file() and not path.read_bytes():
                        filelock.set_aside(path)
                    if not path.is_file():
                        filelock.write_whole(path, data)
                        placed += 1
                continue
            filelock.write_whole(path, data)
            placed += 1
    return placed


def gate(ctx: Context, project: str, refs: list, refs_file=None):
    """The push gate: every required job must have passed on each pushed commit's tree (with the trees it pins),
    in Workbench's records. ``refs`` (or the lines of ``refs_file``) are git's pre-push lines:
    <local ref> <local sha> <remote ref> <remote sha>."""
    entry = _project(ctx, project)
    records = _records(ctx, project)
    lines = [str(r) for r in refs]
    if refs_file:
        lines += [line for line in Path(refs_file).read_text(encoding="utf-8").splitlines() if line.strip()]
    os.environ.update(GIT_SAFE)  # the engine's own git calls read the mounted checkouts too
    refused: list[dict] = []
    required: dict[str, None] = {}  # in order, across the pushed commits' own jobs files
    for line in lines:
        fields = engine.push_line(line)
        if fields is None:
            refused.append(engine.unread_line(line))
            continue
        if set(fields[1]) == {"0"}:  # a deleted ref has nothing to check
            continue
        config = _config_at(ctx, entry, records, fields[1])
        if config is None:
            refused.append({"ref": fields[0], "commit": fields[1], "own_fix": True,
                            "reason": f"it has no {_jobs_name(entry)}, so Workbench has no jobs to check it by: "
                                      "merge the CI setup into this branch and push again, or ask the owner whether "
                                      f"{project} should be gated"})
            continue
        refused += engine.gate_check(config, config.names[0], [line])
        required |= dict.fromkeys(config.required())
    if refused:
        for item in refused:
            ctx.log.warning(f"{item['ref']} {item['commit'][:12]}: {item['reason']}")
        ctx.finding(f"{len(refused)} ref(s) refused: {refused[0]['reason']}" + (
            "" if refused[0].get("own_fix") else f"; run `wb run ci.run project={project}` on the commit, then push "
                                                 "again"))
    elif required:
        ctx.summary(f"{project}: every pushed commit has passed {', '.join(required)}")
    else:
        ctx.summary(f"{project}: nothing pushed to check")
    return {"project": project, "refused": refused, "required": list(required)}


def status(ctx: Context, project: str, commit: str = "HEAD", checkout=None):
    """What ``commit`` has passed. It is resolved in ``checkout`` when one is given (a linked worktree of the project's
    repository: its HEAD is the caller's, not the registered checkout's), else in the registered checkout, and the
    answer says which HEAD it read."""
    entry = _project(ctx, project)
    records = _records(ctx, project)
    source = entry["source"]
    where = source
    if checkout:
        where = Path(checkout)
        same = _common_dir(_git_dir(ctx, where)).resolve() == _common_dir(_git_dir(ctx, source)).resolve()
        if not same:
            raise ParamError(f"{checkout} is not a checkout of {project}'s repository")
    sha = _resolve(ctx, where, commit)
    shown = ctx.host_path(where)
    read = f"{commit} of {shown} is {sha[:12]}" if commit != sha else f"{sha[:12]} (in {shown})"
    config = _config_at(ctx, entry, records, sha)
    if config is None:
        raise ParamError(f"{project} {sha[:12]} has no {_jobs_name(entry)}, so Workbench has no jobs to check it by")
    tree = _git(ctx, ["--git-dir", str(_git_dir(ctx, source)), "rev-parse", f"{sha}^{{tree}}"])
    passed = engine.passed_jobs(records, config.names) if records.is_dir() else {}
    done = set()
    for key, jobs in passed.items():
        if key and key[0] == tree:
            done |= jobs
    required = config.required()
    missing = [j for j in required if j not in done]
    if missing:
        ctx.finding(f"{read}: {project} has not passed {', '.join(missing)}")
    else:
        ctx.summary(f"{read}: {project} has passed every check of its gate list")
    return {"project": project, "commit": sha, "checkout": shown, "tree": tree, "passed": sorted(done),
            "missing": missing}


