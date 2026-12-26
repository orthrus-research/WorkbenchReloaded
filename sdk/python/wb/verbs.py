"""Verbs that outlive the call that started them: what ``wb mcp``'s ``cli`` runs.

An MCP client ends a tool call after a fixed time (600 s by default), and a verb such as ``play`` or ``land`` can
take longer. So the verb is not the call's: each runs under a small keeper process of its own, in a folder of its
own (``v_<hex>`` under ``WB_VERBS``, else ``$XDG_STATE_HOME/wb/verbs``, else ``~/.local/state/wb/verbs``):

    record.json   the words, the folder it stands in, its limit, and the verb's pid once it runs
    keeper.pid    the keeper's pid
    output.log    what the verb printed, stdout and stderr together
    ended.json    written by the keeper when the verb ends: its exit code, and why it was stopped if it was

The call waits as long as the client lets it and answers with what it has; the verb goes on and is followed by its
id (``job``). Neither the call ending nor this server going stops it: only its limit, or ``stop`` (``cancel``). The
keeper stops a verb as a terminal's Ctrl+C would (SIGINT to the verb), so the verb's own clean-up runs: ``wb play``
releases the GPU lease and closes its lane, instead of leaving a lane marked running with a heartbeat that stops.
What still runs after ``GRACE`` seconds is killed with its process group.

The keeper registers its verb with the daemon as an activity (``wb.activity``): ``wb jobs`` lists it with the
daemon's jobs, ``wb job``, ``wb logs`` and ``wb cancel`` take its id, and so do the ``job``, ``logs`` and ``cancel``
tools. It beats while the verb runs and ends it with the verb's exit code; the folder stays the verb's working store.

Run as ``python -m wb.verbs <folder>``, this module is that keeper. Standard library only.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

RECORD, OUTPUT, ENDED, KEEPER = "record.json", "output.log", "ended.json", "keeper.pid"
GRACE = 300.0                 # how long a verb asked to stop may take to end on its own: a play gives its game server
                              # 180 s to stop before it releases the GPU lease, and that must come before any kill
KEEP_FOR = 7 * 86400          # an ended verb's folder is removed this long after it ended
OUTPUT_LIMIT = 20_000         # the most bytes of a verb's output an answer carries: its last ones
HEAD_LIMIT = 3_000            # and, of a longer output, its first ones: the lines a verb starts with (a play's
                              # job, launch, instance, session folder and commands file), which later output must not
                              # push out
POLL = 0.2


def home() -> Path:
    named = os.environ.get("WB_VERBS")
    if named:
        return Path(named)
    state = os.environ.get("XDG_STATE_HOME")
    return (Path(state) if state else Path.home() / ".local" / "state") / "wb" / "verbs"


@dataclass
class Ran:
    """A verb as it stands when a call stops waiting for it."""
    verb: str                 # its id, v_...
    state: str                # running, ended, stopped (its limit or a cancel ended it) or lost (its keeper vanished)
    code: int | None          # the exit code once it ended on its own
    output: str
    why: str | None = None    # for stopped: "limit" or "cancelled"


def _write(path: Path, value: dict):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def _stat(pid: int) -> list[str] | None:
    """The fields of /proc/<pid>/stat after the command's name (state first), or None where there is no /proc."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as handle:
            return handle.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None


def started_at(pid: int) -> str | None:
    """When a process started, in the kernel's ticks since boot: with its pid, what tells it from a later process
    that was given the same pid. None where the system does not say."""
    fields = _stat(pid)
    return fields[19] if fields and len(fields) > 19 else None


def _alive(pid, started: str | None = None) -> bool:
    """Whether ``pid`` runs and is the process that started at ``started`` (when that is known)."""
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (TypeError, ValueError, OSError):
        return False
    fields = _stat(pid)
    if fields is None:
        return True
    if fields[0] == "Z":  # ended, not reaped yet
        return False
    return started is None or (len(fields) > 19 and fields[19] == started)


class Verb:
    """One verb's folder, read from any process."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.id = self.folder.name

    @classmethod
    def find(cls, verb: str, root: Path | None = None) -> "Verb | None":
        if not verb.startswith("v_") or not verb[2:].isalnum():
            return None
        folder = (root or home()) / verb
        return cls(folder) if (folder / RECORD).is_file() else None

    def record(self) -> dict:
        return json.loads((self.folder / RECORD).read_text(encoding="utf-8"))

    def keeper(self) -> tuple[int, str | None] | None:
        try:
            pid, _, started = (self.folder / KEEPER).read_text(encoding="ascii").strip().partition(" ")
            return int(pid), started or None
        except (OSError, ValueError):
            return None

    def keeper_alive(self) -> bool:
        keeper = self.keeper()
        return keeper is not None and _alive(*keeper)

    def child_alive(self) -> bool:
        try:
            record = self.record()
        except (OSError, ValueError):
            return False
        return record.get("child") is not None and _alive(record["child"], record.get("child_started"))

    def ended(self) -> dict | None:
        try:
            return json.loads((self.folder / ENDED).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def output(self, limit: int = OUTPUT_LIMIT, head: int = HEAD_LIMIT) -> str:
        """The verb's output: all of it when it is ``limit`` bytes or less, else its first lines (up to ``head``
        bytes, whole lines only), how many bytes are not shown, and its last ``limit`` bytes."""
        try:
            with open(self.folder / OUTPUT, "rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                handle.seek(max(0, size - limit))
                data = handle.read()
                first = b""
                if size > limit and head > 0:
                    handle.seek(0)
                    first = handle.read(min(head, size - limit))
                    first = first[:first.rfind(b"\n") + 1]  # whole lines; none when the first is longer than head
        except OSError:
            return ""

        def text(raw: bytes) -> str:
            return raw.decode("utf-8", "replace").replace("\r\n", "\n").strip()
        if size <= limit:
            return text(data)
        hidden = size - limit - len(first)
        if not first:
            return f"... ({hidden} earlier bytes not shown)\n" + text(data)
        return text(first) + f"\n... ({hidden} bytes not shown)\n" + text(data)

    def state(self) -> str:
        """running, or done (ended.json says how), or lost: neither the keeper nor the verb runs, and nothing says
        how it ended (a restart). A verb whose keeper was killed but that still runs is running."""
        if self.ended() is not None:
            return "done"
        if self.keeper_alive() or self.child_alive():
            return "running"
        return "done" if self.ended() is not None else "lost"  # it may have ended between the looks

    def look(self) -> Ran:
        state = self.state()
        if state != "done":
            return Ran(self.id, state, None, self.output())
        ended = self.ended() or {}
        if ended.get("stopped"):
            return Ran(self.id, "stopped", None, self.output(), ended["stopped"])
        return Ran(self.id, "ended", ended.get("code"), self.output())

    def wait(self, seconds: float, cancelled: threading.Event | None = None, tell=None) -> Ran:
        """The verb once it ends, else as it stands when ``seconds`` pass or ``cancelled`` is set. Waiting never
        stops it. ``tell`` hears its last printed line now and then."""
        deadline = time.monotonic() + seconds
        cancelled = cancelled or threading.Event()
        said, next_say = None, time.monotonic() + 15
        while True:
            if self.state() != "running" or time.monotonic() >= deadline or cancelled.is_set():
                return self.look()
            if tell and time.monotonic() >= next_say:
                last = (self.output(2000, head=0).rsplit("\n", 1)[-1] or "running")[:200]
                if last != said:
                    tell(last)
                said, next_say = last, time.monotonic() + 15
            cancelled.wait(max(0.01, min(POLL, deadline - time.monotonic())))

    def stop(self) -> bool:
        """Asks the keeper to stop the verb as Ctrl+C would; False when it has already ended."""
        if self.ended() is not None:
            return False
        keeper = self.keeper()
        if keeper is not None and _alive(*keeper):
            try:
                os.kill(keeper[0], signal.SIGTERM)
                return True
            except OSError:
                pass
        if self.child_alive():  # no keeper to ask: ask the verb itself, as Ctrl+C would
            _interrupt(int(self.record()["child"]))
            return True
        return False


def start(words: list[str], cwd: str | None, limit: float, program: list[str], environment: dict,
          root: Path | None = None, grace: float = GRACE) -> Verb:
    """Starts ``program + words`` in ``cwd`` under a keeper that outlives this process, and returns it at once."""
    root = root or home()
    root.mkdir(parents=True, exist_ok=True)
    forget(root)
    folder = root / f"v_{uuid.uuid4().hex[:12]}"
    folder.mkdir()
    record = {"verb": folder.name, "words": list(words), "cwd": cwd, "limit": limit, "grace": grace,
              "program": list(program), "started": time.time()}
    _write(folder / RECORD, record)
    package = Path(__file__).resolve().parents[1]
    keeper_env = {**environment, "PYTHONPATH": os.pathsep.join(
        [str(package)] + [p for p in [environment.get("PYTHONPATH")] if p])}
    with open(folder / "keeper.log", "wb") as log:
        process = subprocess.Popen([sys.executable, "-P", "-m", "wb.verbs", str(folder)], cwd=cwd or None,
                                   env=keeper_env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   start_new_session=True)
    (folder / KEEPER).write_text(f"{process.pid} {started_at(process.pid) or ''}".strip(), encoding="ascii")
    threading.Thread(target=process.wait, name="verb keeper reaper", daemon=True).start()  # no zombie in our table
    return Verb(folder)


def forget(root: Path, at: float | None = None) -> list[str]:
    """Removes the folders of verbs that ended more than ``KEEP_FOR`` ago, and of those lost that long after they
    started."""
    at = time.time() if at is None else at
    gone = []
    for folder in root.glob("v_*"):
        verb = Verb(folder)
        ended = verb.ended()
        if ended:
            since = float(ended.get("ended") or at)
        else:
            try:
                since = float(verb.record().get("started") or at)
            except (OSError, ValueError):
                since = folder.stat().st_mtime
            if verb.state() != "lost":
                continue
        if at - since > KEEP_FOR:
            shutil.rmtree(folder, ignore_errors=True)
            gone.append(folder.name)
    return gone


def running(root: Path | None = None) -> list[Verb]:
    """The verbs still running, the newest first."""
    root = root or home()
    found = [Verb(folder) for folder in root.glob("v_*") if (folder / RECORD).is_file()]
    found = [verb for verb in found if verb.state() == "running"]
    return sorted(found, key=lambda verb: verb.record().get("started") or 0, reverse=True)


def _interrupt(pid: int):
    try:
        os.kill(pid, signal.SIGINT)
    except OSError:
        pass


def _kill_group(process: subprocess.Popen):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            process.kill()
        except OSError:
            pass


def keep(folder: Path) -> int:
    """The keeper: runs the verb its record names, stops it at its limit or when asked (SIGTERM), and writes how it
    ended. It does not stop for SIGINT or SIGHUP: the terminal or client that started it going is no reason to. (It
    catches them rather than ignoring them, since an ignored signal stays ignored in the verb it starts, and a verb
    that ignores SIGINT cannot be asked to stop.)"""
    folder = Path(folder)
    record = json.loads((folder / RECORD).read_text(encoding="utf-8"))
    asked = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: asked.set())
    for name in ("SIGINT", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: None)
    with open(folder / OUTPUT, "wb") as output:
        process = subprocess.Popen([*record["program"], *record["words"]], cwd=record.get("cwd") or None,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    _write(folder / RECORD, {**record, "child": process.pid, "child_started": started_at(process.pid)})
    beat = _register(folder, record)
    deadline = time.monotonic() + float(record["limit"])
    stopped = None
    while process.poll() is None:
        if asked.is_set() or time.monotonic() > deadline:
            stopped = "cancelled" if asked.is_set() else "limit"
            _interrupt(process.pid)
            try:
                process.wait(timeout=float(record.get("grace", GRACE)))
            except subprocess.TimeoutExpired:
                pass
            _kill_group(process)
            break
        asked.wait(POLL)
    code = process.wait()
    _write(folder / ENDED, {"code": None if stopped else code, "stopped": stopped, "ended": time.time()})
    if stopped:
        beat.end(None, "stopped", stopped)
    else:
        beat.end(code)
    return 0


def _register(folder: Path, record: dict):
    """The keeper's activity (``v_...``): registered with the daemon from a thread, so the verb is not held up by a
    daemon that is slow or gone, and beaten while the verb runs. Its pid is the keeper's, which a cancel signals."""
    from .activity import Beat, this_host
    from .client import caller
    me = os.getpid()
    fields = {"kind": "verb", "words": list(record.get("words") or []), "cwd": record.get("cwd") or os.getcwd(),
              "host": this_host(), "pid": me, "pid_started": started_at(me), "output": str(folder / OUTPUT),
              "caller": caller()}
    beat = Beat(folder.name, {k: v for k, v in fields.items() if v is not None})
    beat.start(register=False)
    return beat


if __name__ == "__main__":
    sys.exit(keep(Path(sys.argv[1])))
