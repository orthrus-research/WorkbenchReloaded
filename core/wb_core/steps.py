"""The step user: who a project's own code runs as when Workbench runs in its container.

The image's entrypoint makes a user of their own for a project's code (WB_STEP_UID, WB_STEP_GID) and an area they may
write (WB_STEPS_DIR), keeps for Workbench only the capabilities to start a process as that user and to stop it, and
puts Workbench's uid in the step group, so it can make folders the step user writes in. Anything a project brings with
it (its checks' steps, the packages its requirements name, the builds and servers its commands start) runs as that
user through ``command``, with no capabilities and no way to gain one. The rule every caller keeps: nothing Workbench
itself executes is writable by the step user.

Off the container (the host, a bare checkout, the tests) there is no step user, and everything runs as before.
The actions engine (modules/tools) carries the same prefix for its steps; a test holds the two the same."""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from .module import EnvironmentProblem

# What a step user's process inherits of this one's environment: nothing that names Workbench, its tokens or its state.
PASSED = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
          "http_proxy", "https_proxy", "no_proxy")
UMASK = "umask 002; exec \"$@\""  # what the step user makes in a shared folder stays the step group's to write


@dataclass(frozen=True)
class StepUser:
    uid: int
    gid: int
    area: Path


def user() -> StepUser | None:
    """The step user the entrypoint set up, or None where there is none (only a POSIX container has one)."""
    uid, gid, area = (os.environ.get(k) for k in ("WB_STEP_UID", "WB_STEP_GID", "WB_STEPS_DIR"))
    if os.name != "posix" or not (uid and gid and area):
        return None
    return StepUser(int(uid), int(gid), Path(area))


def prefix(step: StepUser) -> list[str]:
    """What a command is started through to run as ``step``: setpriv drops to that user with no supplementary groups,
    no capabilities and no_new_privs, then a shell sets umask 002 and execs the command. Like the engine's
    step_prefix, plus the umask (the engine sets its own)."""
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        raise EnvironmentProblem("a project's code is to run as the step user, and setpriv is not on PATH")
    if step.uid <= 0 or step.gid <= 0:
        raise EnvironmentProblem(f"the step user is never root: uid {step.uid}, gid {step.gid}")
    return [setpriv, f"--reuid={step.uid}", f"--regid={step.gid}", "--clear-groups", "--inh-caps=-all",
            "--ambient-caps=-all", "--no-new-privs", "--", "sh", "-c", UMASK, "sh"]


def command(args: list, step: StepUser | None) -> list[str]:
    """``args`` as the step user runs them, or unchanged with no step user."""
    args = [str(a) for a in args]
    return [*prefix(step), *args] if step is not None else args


def environment(home: Path, extra: dict | None = None, base: dict | None = None) -> dict:
    """A step user's whole environment: the few variables ``PASSED`` of this process's, a HOME and TMPDIR of its own,
    and ``extra``. Nothing else of Workbench's reaches it (WB_TOKEN, WB_URL, WB_STATE_DIR and the rest)."""
    source = os.environ if base is None else base
    env = {k: v for k, v in source.items() if k in PASSED}
    env.update({"HOME": str(home), "TMPDIR": str(home / "tmp")})
    env.update({str(k): str(v) for k, v in (extra or {}).items()})
    return env


def shared_folder(path: Path, step: StepUser) -> Path:
    """``path`` made (or made over) as a folder Workbench owns and the step group may write in: setgid, mode 2770, so
    what either makes in it stays the group's."""
    path.mkdir(parents=True, exist_ok=True)
    os.chown(path, -1, step.gid)
    os.chmod(path, 0o2770)
    return path


def work_folder(job: str, name: str, step: StepUser) -> Path:
    """A folder of this job's in the steps' area, which the step user may write: ``<area>/jobs/<job>/<name>``."""
    jobs = shared_folder(step.area / "jobs", step)
    return shared_folder(shared_folder(jobs / job, step) / name, step)


def open_to_steps(root: Path, step: StepUser):
    """Every folder and file under ``root`` (Workbench's) given to the step group and made writable by it, links left
    as they are and never followed: a copy a project's code is to work in (a server folder, a tree). A ``.git`` stays
    Workbench's and closed to steps, as ci.run's trees keep theirs: Workbench runs git there, and a config or hook a
    step wrote would run as Workbench."""
    for folder, dirs, files in os.walk(root, followlinks=False):
        here = Path(folder)
        dirs[:] = [d for d in dirs if d != ".git" and not (here / d).is_symlink()]
        for path in [here, *(here / d for d in dirs), *(here / f for f in files if f != ".git")]:
            if path.is_symlink():
                continue
            os.chown(path, -1, step.gid)
            os.chmod(path, path.stat().st_mode | (0o2070 if path.is_dir() else 0o060))


def remove(path: Path, step: StepUser | None, run=None):
    """Removes a folder the step user wrote in. The step user's files may sit in folders only it may write (a build
    can make one 700), so what this process cannot remove the step user removes, through ``run(args)``."""
    if not path.exists() and not path.is_symlink():
        return

    def again(function, target, _error):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            function(target)
        except OSError:
            pass

    shutil.rmtree(path, onexc=again)
    if path.exists() and step is not None and run is not None:
        run(command(["rm", "-rf", "--", str(path)], step))
        shutil.rmtree(path, ignore_errors=True)


def take_over(built: Path, final: Path):
    """``built`` (a folder the step user made) copied to ``final`` as this process's own, links as links, and nothing
    in it writable by anyone else: the step user can read and run what is there, never change it."""
    shutil.copytree(built, final, symlinks=True)
    for folder, dirs, files in os.walk(final, followlinks=False):
        here = Path(folder)
        for path in [here, *(here / d for d in dirs), *(here / f for f in files)]:
            if path.is_symlink():
                continue
            mode = path.stat().st_mode
            os.chmod(path, (mode & ~0o7022) | (0o755 if path.is_dir() else 0))
