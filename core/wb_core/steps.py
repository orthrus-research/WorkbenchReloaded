"""The step user: who a project's own code runs as when Workbench runs in its container.

The image's entrypoint makes a pool of users for a project's code (WB_STEP_UIDS, each with a group of its own of the
same number), a common step group (WB_STEP_GID) that the shared Gradle home belongs to, and an area they may write in
(WB_STEPS_DIR). It keeps for Workbench only the capabilities to start a process as one of those users and to stop it,
and puts Workbench's uid in every one of their groups, so it can make folders a run's user writes in.

Each job (one worker process) takes a user of the pool for itself, the first time it asks (``user``), and holds it
until the process ends: a lock on a file only Workbench may reach, which the kernel lets go of however the process
ends. Taking a user first stops whatever a run before left running as it, so a run never shares its user with another
run's processes. A run's folders are its own group's (2770): another run's user, whose group they are not, cannot
enter them, alter its tree or home, or read its environment's build. Steps carry the common group as their one other
group, for the shared Gradle home, as before.

Anything a project brings with it (its checks' steps, the packages its requirements name, the builds and servers its
commands start) runs as the run's user through ``command``, with no capabilities and no way to gain one. The rule
every caller keeps: nothing Workbench itself executes is writable by a step user.

Off the container (the host, a bare checkout, the tests) there is no step user, and everything runs as before. An
older image names one shared user (WB_STEP_UID alone): it is used as it was, for every run, with no pool. The actions
engine (modules/tools) carries the same prefix for its steps; a test holds the two the same."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from .module import EnvironmentProblem

POOL_WAIT = 600  # seconds a job waits for a step user to come free before it says the pool is too small

# What a step user's process inherits of this one's environment: nothing that names Workbench, its tokens or its state.
PASSED = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
          "http_proxy", "https_proxy", "no_proxy")
UMASK = "umask 002; exec \"$@\""  # what the step user makes in a shared folder stays the step group's to write


@dataclass(frozen=True)
class StepUser:
    uid: int
    gid: int  # the run's own group: its folders are this group's
    area: Path
    group: int = 0  # the common step group (the shared Gradle home's), the steps' one other group; 0: none

    @property
    def engine_user(self) -> tuple[int, ...]:
        """As the actions engine takes a step user: (uid, gid) or (uid, gid, common group)."""
        return (self.uid, self.gid, self.group) if self.group and self.group != self.gid else (self.uid, self.gid)


_taken: StepUser | None = None
_held: dict[int, int] = {}  # uid -> its lock file's descriptor: held for the life of the process


def pool(environ=None) -> list[int] | None:
    """The pool's uids (WB_STEP_UIDS, ``first-last``), or None where the entrypoint made no pool."""
    value = str((os.environ if environ is None else environ).get("WB_STEP_UIDS", "")).strip()
    if not value:
        return None
    try:
        first, _, last = value.partition("-")
        uids = list(range(int(first), int(last or first) + 1))
    except ValueError:
        raise EnvironmentProblem(f"WB_STEP_UIDS is first-last, not {value!r}") from None
    if not uids or uids[0] <= 0:
        raise EnvironmentProblem(f"WB_STEP_UIDS names no user who is not root: {value!r}")
    return uids


def processes_of(uid: int, proc: Path = Path("/proc")) -> list[int]:
    """The processes whose real uid is ``uid``."""
    found = []
    for entry in proc.iterdir() if proc.is_dir() else []:
        if not entry.name.isdigit():
            continue
        try:
            for line in (entry / "status").read_text().splitlines():
                if line.startswith("Uid:"):
                    if int(line.split()[1]) == uid:
                        found.append(int(entry.name))
                    break
        except (OSError, ValueError, IndexError):
            continue
    return found


def take(area: Path, uids: list[int], group: int, wait: float = POOL_WAIT, kill=os.kill,
         proc: Path = Path("/proc")) -> StepUser:
    """A user of the pool for this process: the first whose lock in ``<area>/pool`` (Workbench's alone) it can take.
    Whatever still runs as that user, left by a run before, is stopped first. Waits up to ``wait`` seconds for one to
    come free."""
    import fcntl
    locks = area / "pool"
    locks.mkdir(parents=True, exist_ok=True)
    os.chmod(locks, 0o700)
    deadline = time.monotonic() + wait
    while True:
        for uid in uids:
            fd = os.open(locks / f"{uid}.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                continue
            for pid in processes_of(uid, proc):
                try:
                    kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            _held[uid] = fd
            return StepUser(uid, uid, area, group)
        if time.monotonic() > deadline:
            raise EnvironmentProblem(f"every one of the {len(uids)} step users is taken by a running job; wait, or "
                                     "make the pool larger (WB_STEP_POOL)")
        time.sleep(2)


def release(step: StepUser):
    """Gives ``step``'s user back to the pool before this process ends (which gives it back anyway)."""
    fd = _held.pop(step.uid, None)
    if fd is not None:
        os.close(fd)


def user() -> StepUser | None:
    """This job's step user, or None where there is none (only a POSIX container has one). With a pool, the first call
    takes a user of it for this process, and every later call answers the same user."""
    global _taken
    if _taken is not None:
        return _taken
    group, area = os.environ.get("WB_STEP_GID"), os.environ.get("WB_STEPS_DIR")
    if os.name != "posix" or not (group and area):
        return None
    uids = pool()
    if uids is None:
        legacy = os.environ.get("WB_STEP_UID")  # an older image: one user for every run, as it was
        if not legacy:
            return None
        _taken = StepUser(int(legacy), int(group), Path(area), int(group))
    else:
        _taken = take(Path(area), uids, int(group))
    return _taken


def prefix(step: StepUser) -> list[str]:
    """What a command is started through to run as ``step``: setpriv drops to that user, with the common step group as
    its only other group, no capabilities and no_new_privs, then a shell sets umask 002 and execs the command. Like
    the engine's step_prefix, plus the umask (the engine sets its own)."""
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        raise EnvironmentProblem("a project's code is to run as the step user, and setpriv is not on PATH")
    if step.uid <= 0 or step.gid <= 0 or step.group < 0:
        raise EnvironmentProblem(f"the step user is never root: uid {step.uid}, gid {step.gid}")
    groups = f"--groups={step.group}" if step.group and step.group != step.gid else "--clear-groups"
    return [setpriv, f"--reuid={step.uid}", f"--regid={step.gid}", groups, "--inh-caps=-all",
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


def passage(path: Path, step: StepUser) -> Path:
    """``path`` made (or made over) as a folder Workbench owns that steps pass through and never list or write (0711):
    the folders above the runs' own, so one run's user cannot rename or remove another's folder."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o711)
    return path


def work_folder(job: str, name: str, step: StepUser) -> Path:
    """A folder of this job's in the steps' area, which this job's step user may write and no other run's may enter:
    ``<area>/jobs/<job>/<name>``."""
    jobs = passage(step.area / "jobs", step)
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
