"""Owning the processes a job starts.

A step ends when its process exits, not when its output pipe closes: a grandchild that keeps the pipe open (a Gradle
daemon, a launcher's server) cannot hold the job. A deadline fires whether or not the process prints anything.
Everything a job started is killed when the job ends, including what detached itself from the step that started it:
the worker is a child subreaper, so a detached descendant becomes its child, and ``kill_descendants`` kills them all
before the worker exits. Each tool also leads a session of its own, so ``kill_tree`` reaches what it started.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

PR_SET_PDEATHSIG = 1
PR_SET_CHILD_SUBREAPER = 36

try:
    _PRCTL = ctypes.CDLL(None, use_errno=True).prctl
except (OSError, AttributeError):
    _PRCTL = None


class StartError(OSError):
    pass


def own_tree() -> str:
    """Makes this process the owner of everything it will start: called once, when a worker starts. Returns what
    was set up, for the log."""
    if _PRCTL is None:
        return "no prctl on this system; detached descendants may outlive the job"
    if _PRCTL(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0:
        return "a child subreaper, so detached descendants are still killed"
    return "not a subreaper (prctl refused); detached descendants may outlive the job"


def _children() -> tuple[dict[int, list[int]], set[int]]:
    """Parent pid -> child pids, and the pids that have ended and wait to be reaped (zombies), from /proc."""
    tree: dict[int, list[int]] = {}
    ended: set[int] = set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="ascii", errors="replace") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
        except OSError:
            continue
        tree.setdefault(int(fields[1]), []).append(int(entry))
        if fields[0] == "Z":
            ended.add(int(entry))
    return tree, ended


def kill_descendants() -> int:
    """Kills every descendant of this process that still runs, and reaps those that have ended: under a subreaper
    a detached process that ended on its own (git's background maintenance after a commit) waits as a zombie
    until then, and it was never left running. Returns how many still ran, each counted once."""
    if not os.path.isdir("/proc"):
        return 0
    killed: set[int] = set()
    for _ in range(40):  # a process may fork while a sweep runs, and a killed one takes a moment to end
        (tree, ended), found, frontier = _children(), [], [os.getpid()]
        while frontier:
            frontier = [c for p in frontier for c in tree.get(p, [])]
            found.extend(frontier)
        if not found:
            break
        for pid in found:
            if pid in ended:
                try:
                    os.waitpid(pid, os.WNOHANG)  # ours to reap once its own parent is gone
                except OSError:
                    pass
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                killed.add(pid)
            except OSError:
                pass
        time.sleep(0.05)
    return len(killed)


def start(args: list, *, cwd=None, env: dict | None = None, stdin: bool = False, owned: bool = False
          ) -> subprocess.Popen:
    """Starts ``args`` with stdout and stderr merged into one text pipe, leading a session of its own, so
    ``kill_tree`` reaches what it starts; ``owned`` also kills it when this process dies."""
    kwargs: dict = {"start_new_session": True}
    if owned and _PRCTL is not None:
        kwargs["preexec_fn"] = _die_with_parent
    try:
        return subprocess.Popen([str(a) for a in args], cwd=cwd, env=env,
                                stdin=subprocess.PIPE if stdin else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", **kwargs)
    except OSError as error:
        raise StartError(f"cannot start {Path(str(args[0])).name}: {error}") from None


def _die_with_parent():  # runs in the child between fork and exec
    _PRCTL(PR_SET_PDEATHSIG, signal.SIGKILL)


def kill_tree(process: subprocess.Popen):
    """Kills the process and everything it started, then reaps it: its whole session, which may outlive it (a launch
    script's JVM), so the group is killed even after the process has exited."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        pass
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


@dataclass
class Ran:
    code: int | None
    """The exit status; None when the run was stopped at its timeout or by a cancel."""
    output: str
    seconds: float
    timed_out: bool = False
    cancelled: bool = False


PIPE_GRACE = 5.0  # seconds to finish reading a pipe a grandchild still holds once the process has exited


def run(args: list, *, cwd=None, env: dict | None = None, timeout: float | None = None,
        cancelled: threading.Event | None = None, on_line: Callable[[str], None] | None = None,
        capture: bool = True) -> Ran:
    """Runs a tool until it exits, its deadline passes or ``cancelled`` is set, whichever comes first. The deadline
    holds when the tool prints nothing. Output lines go to ``on_line`` as they come. A tool that exits while a
    grandchild still holds its output pipe returns at once, with what was read within PIPE_GRACE seconds."""
    started = time.monotonic()
    process = start(args, cwd=cwd, env=env)
    lines: list[str] = []

    def pump():
        try:
            for raw in process.stdout:
                line = raw.rstrip("\n")
                if capture:
                    lines.append(line)
                if on_line is not None:
                    on_line(line)
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=pump, name="tool-output", daemon=True)
    reader.start()
    code: int | None = None
    timed_out = stopped = False
    try:
        while True:
            try:
                code = process.wait(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if cancelled is not None and cancelled.is_set():
                    stopped = True
                    break
                if timeout is not None and time.monotonic() - started > timeout:
                    timed_out = True
                    break
    finally:
        if process.poll() is None:  # the timeout, a cancel, or an interrupt
            kill_tree(process)
    reader.join(PIPE_GRACE)
    if not reader.is_alive():  # a grandchild still holding the pipe keeps the reader; closing under it would race
        process.stdout.close()
    return Ran(None if (timed_out or stopped) else code, "\n".join(lines), round(time.monotonic() - started, 3),
               timed_out, stopped)
