"""The GPU lease: one lock file and a folder of lanes that every GPU user on the machine follows (spec S19).

- The lease is the OS lock on byte 0 of the lock file; the owner is JSON from byte 1.
- Checks take the lock and release it at once: a held lease refuses them, so they know it is held.
- Workbench takes its turn as the lane ``workbench`` in the coordination folder, with the queue's rule:
  the lease must have been free for the cooldown, and no live lane may be running or have waited longer.
- The cooldown is ``COOLDOWN``. It is ``CLEAN_COOLDOWN`` when the last holder released the lease after a clean end
  (``clean`` in the owner it leaves), the next taker claims no quiet, and the graphics card's memory is back to what
  it was when that holder took the lease. Without all three (a crash, a kill, memory that cannot be read or is not
  back) it is ``COOLDOWN``, and never longer.
- Launchers under a Workbench job join the held lease through WB_TURN_TOKEN (the owner's turnToken), or through
  their own variable names listed in ``[runner] token_env``.
- Any command takes a turn as a lane of its own (``turn``, ``wb gpu run``): one lane file per taker, served in
  ``waiting_since`` order. A lane that was already waiting keeps its place when its taker restarts; a lane whose
  heartbeat is old or whose process is gone holds nobody back. A turn has a limit, past which its command is stopped
  and the lease released, and may be detached, so it outlives the shell that asked for it.
- A waiting lane may lend its place (``lends_to``) to lanes that must go before it although they asked later: a quiet
  play lends its own to the running jobs its quiet waits for. A lane it lends to is served at the lender's place.
- A lane records its holder's pid and when that process started (``pid_started``, the kernel's ticks since boot), so
  a pid the system gave to another process later is not taken for the holder. A lane marked running whose holder is
  gone is cleared the next time the lanes are read (the OS released the lock with the process: only the file was
  stale), and the reader is told. ``stuck`` names what needs a person: a holder alive but silent, a lease held past
  the turn's limit.

The old route's lock path and variable names stay usable as configured aliases: ``[runner] lease_file`` names the
lock, ``[runner] token_env`` and ``lane_env`` (and ``[lab] env``) the extra variables a turn's command gets.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

TOKEN_ENV = "WB_TURN_TOKEN"
LANE_ENV = "WB_TURN_LANE"
COOLDOWN = 15.0
CLEAN_COOLDOWN = 2.0  # after a clean end, once the video memory is back; never before a quiet taker
MEMORY_SLACK = 256  # MiB a card may hold beyond what it held before the last game and still count as back
MEMORY_TIMEOUT = 2.0
PASS_AFTER = 600.0
LIVE_FOR = 300.0
POLL = 5.0
HEARTBEAT = 30.0
LIMIT = 3600.0  # the longest turn by default; past it the command is stopped and the lease released
FORGET_AFTER = 86400.0  # an idle lane silent this long is removed: it holds no place, and nobody reads it again


def _stat(pid) -> list[str] | None:
    """The fields of /proc/<pid>/stat after the command's name (state first), or None where there is no /proc. A copy
    of wb.verbs' helper: the host package imports the standard library only, never the SDK."""
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="ascii", errors="replace") as handle:
            return handle.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError, TypeError, ValueError):
        return None


def started_at(pid) -> str | None:
    """When a process started, in the kernel's ticks since boot: with its pid, what tells it from a later process
    given the same pid. None where the system does not say."""
    fields = _stat(pid)
    return fields[19] if fields and len(fields) > 19 else None


def stamp(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), timezone.utc).isoformat()


def parse(value) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def occupied(path: Path) -> bool:
    try:
        stream = open(path, "rb", buffering=0)
    except OSError:
        return False
    with stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        return False


def owner(path: Path) -> dict | None:
    try:
        with open(path, "rb", buffering=0) as stream:
            stream.seek(1)
            value = json.loads(stream.read(65536).decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


class Lease:
    def __init__(self, path: Path, owner_info: dict, after: dict | None = None):
        """Takes the lock or raises OSError. ``after`` is the owner record the taker's look was based on: when
        another holder has come and gone since, the lease is refused too, for its cooldown starts again."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Group read-write: on a shared machine every GPU user opens this one lock, and its folder (setgid, the
        # GPU users' group) gives the file that group.
        self.stream = os.fdopen(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o660), "r+b", buffering=0)
        try:
            os.fchmod(self.stream.fileno(), 0o660)  # past the creator's umask (022 would leave the group out)
        except OSError:
            pass  # another user's lock: its creator set the mode
        try:
            if os.path.getsize(self.path) == 0:
                self.stream.write(b" ")
            self.stream.seek(0)
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if after is not None and (owner(self.path) or {}) != after:
                raise BlockingIOError("another holder had the lease since the last look")
        except OSError:
            self.stream.close()
            raise
        self.owner = owner_info
        self.stream.seek(1)
        self.stream.write(json.dumps(owner_info).encode("utf-8"))
        self.stream.truncate()

    def close(self, clean: bool = False):
        """Releases the lease. ``clean`` says that what ran under it ended by itself and in order, or that nothing
        ran: the next taker may then wait the short cooldown. A holder that dies says nothing, which is not clean."""
        if self.stream.closed:
            return
        try:
            self.stream.seek(1)
            left = dict(self.owner, releasedUtc=stamp(), **({"clean": True} if clean else {}))
            self.stream.write(json.dumps(left).encode("utf-8"))
            self.stream.truncate()
        except OSError:
            pass
        self.stream.seek(0)
        try:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()


class Lane:
    """This process's entry in the coordination folder, with a heartbeat every 30 s."""

    def __init__(self, folder: Path | None, name: str = "workbench"):
        self.folder, self.name = (Path(folder) if folder else None), name
        self.entry: dict = {}
        self.stop = threading.Event()
        self.thread = None

    def publish(self, **fields):
        if self.folder is None:
            return
        self.entry.update(fields, updatedUtc=stamp(), pid=os.getpid(), pid_started=started_at(os.getpid()))
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{self.name}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.entry, indent=1), encoding="utf-8")
        os.replace(temporary, path)

    def start_heartbeat(self):
        def beat():
            while not self.stop.wait(30):
                self.publish()
        self.thread = threading.Thread(target=beat, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.publish(state="idle", waiting_since=None, **({"lends_to": []} if self.entry.get("lends_to") else {}))


def entries(folder: Path | None) -> dict[str, dict]:
    if folder is None or not Path(folder).is_dir():
        return {}
    out = {}
    for path in Path(folder).glob("*.json"):
        if path.name.startswith(".") or path.stem == "last-release":
            continue
        try:
            out[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return out


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _alive(pid, started: str | None = None) -> bool:
    """Whether ``pid`` runs and is the process that started at ``started`` (when that is known): a pid the system has
    given to another process since is not the holder."""
    if not _pid_alive(pid):
        return False
    fields = _stat(pid)
    if fields is None:
        return True
    if fields[0] == "Z":  # ended, not reaped yet
        return False
    return started is None or (len(fields) > 19 and fields[19] == str(started))


def holder_alive(entry: dict) -> bool:
    """Whether a lane's holder still runs: its pid with the start time it recorded, or, for a lane an older release
    wrote without ``pid_started``, its pid alone."""
    return _alive(entry.get("pid"), entry.get("pid_started") or None)


def live(entry: dict, at: float) -> bool:
    beat = parse(entry.get("updatedUtc"))
    return beat is not None and at - beat < LIVE_FOR and holder_alive(entry)


def waiting(coordination: Path | None, lane: str) -> list[str]:
    """What the takers that wait for the lease run now, beside ``lane``: each one's note, else its lane's name."""
    at = time.time()
    return [str(entry.get("note") or name) for name, entry in sorted(entries(coordination).items())
            if name != lane and entry.get("state") == "waiting" and live(entry, at)]


def clear_gone(coordination: Path | None, log=None) -> list[dict]:
    """Clears every lane marked running whose holder is gone (its pid is not alive, or is another process now, by
    the start time it recorded): the OS released the lease's lock when that process ended, so only the lane file was
    stale. Each is set idle, says when and why it was cleared, and is told to ``log``. A lane written again since it
    was read is left. Returns what was cleared: ``{"lane", "pid"}``."""
    if coordination is None or not Path(coordination).is_dir():
        return []
    cleared = []
    for name, entry in entries(coordination).items():
        if not str(entry.get("state") or "").startswith("running") or holder_alive(entry):
            continue
        path = Path(coordination) / f"{name}.json"
        try:
            if read_entry(path).get("updatedUtc") != entry.get("updatedUtc"):
                continue  # a turn of the same name wrote it since: it is in use again
            pid = entry.get("pid")
            write_entry(path, dict(entry, state="idle", waiting_since=None, updatedUtc=stamp(), cleared=stamp(),
                                   why=f"its holder (pid {pid}) is gone"))
        except (OSError, ValueError):
            continue
        cleared.append({"lane": name, "pid": pid})
        if log:
            log(f"cleared lane {name}: its holder (pid {pid}) is gone")
    return cleared


def free_since(lock: Path, folder: Path | None) -> float | None:
    candidates = []
    if folder:
        release = Path(folder) / "last-release.json"
        try:
            candidates.append(parse(json.loads(release.read_text(encoding="utf-8")).get("utc")))
        except (OSError, ValueError):
            pass
    candidates.append(parse((owner(lock) or {}).get("releasedUtc")))
    if lock.exists():
        candidates.append(os.path.getmtime(lock))
    candidates = [c for c in candidates if c]
    return max(candidates) if candidates else None


def lanes_of(coordination: Path | None, jobs: set[str], at: float | None = None) -> list[str]:
    """The live lanes, waiting or running, that one of the daemon's running ``jobs`` is behind: a lane taken for a job
    names it, and a command a host job started (a check's step that runs ``wb gpu run``) is found by its process,
    which descends from that job's worker. A lane inside any other job's worker is not one of these."""
    at = time.time() if at is None else at
    return sorted(name for name, entry in entries(coordination).items()
                  if jobs and str(entry.get("state") or "").startswith(("waiting", "running")) and live(entry, at)
                  and (entry.get("job") in jobs or not _host_jobs(entry.get("pid")).isdisjoint(jobs)))


def _host_jobs(pid) -> set[str]:
    """The jobs whose workers the process ``pid`` descends from, as the host runner names them on a worker's command
    line (``python -m wb_core.worker <job>``). A worker that names none (an older release's) counts for no job."""
    jobs, seen = set(), set()
    while pid and str(pid) not in seen and str(pid) != "1":
        seen.add(str(pid))
        try:
            words = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            break
        if b"wb_core.worker" in words:
            jobs.update(word.decode("utf-8", "replace") for word in words[words.index(b"wb_core.worker") + 1:][:1]
                        if word)
        fields = _stat(pid)
        pid = fields[1] if fields and len(fields) > 1 else None
    return jobs


def video_memory() -> list[int] | None:
    """The memory in use on each graphics card, in MiB, or None when it cannot be read."""
    try:
        asked = subprocess.Popen(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return None
    try:
        used = [int(line) for line in asked.communicate(timeout=MEMORY_TIMEOUT)[0].split()]
    except subprocess.TimeoutExpired:
        asked.kill()  # not waited for: one that hangs in the driver does not end at once, and a taker must not hang too
        asked.stdout.close()
        return None
    except ValueError:  # a card that says "[N/A]"
        return None
    return used if asked.returncode == 0 and used else None


def memory_back(before, now) -> bool:
    """Whether every card is back to what it held ``before`` the last game; False when either is not known."""
    return (isinstance(before, list) and bool(before) and now is not None and len(before) == len(now)
            and all(isinstance(b, int) and n <= b + MEMORY_SLACK for b, n in zip(before, now)))


def cooldown(last: dict, quiet: bool) -> float:
    """How long the lease must have been free after the owner record ``last``."""
    return COOLDOWN if quiet or last.get("clean") is not True else min(CLEAN_COOLDOWN, COOLDOWN)


class Seen:
    """What one waiter saw of the lease between its looks: when it last was held, and since when it has been free after
    the holder it follows now."""

    def __init__(self):
        self.held_at, self.free_at, self.after = 0.0, None, None

    def held(self, at: float):
        self.held_at, self.free_at = at, None

    def free(self, at: float, last: dict):
        if self.free_at is None or last != self.after:  # another holder came and went between two looks
            self.free_at, self.after = at, last


def look(lock: Path, coordination: Path | None, lane: str, mine: float, *, quiet: bool, seen: Seen,
         at: float) -> tuple[bool, str, dict, list[int] | None, float]:
    """A waiter's look at a lease nobody holds: whether it is its turn, why (not), the owner record that rests on,
    the video memory to record as the state before its game, and how long to wait before the next look at most.
    ``seen`` is what this waiter saw at its looks, this one included."""
    last = owner(lock) or {}
    seen.free(at, last)
    since = free_since(lock, coordination)
    if last and not last.get("releasedUtc"):
        since = max(since or 0, seen.free_at)  # its holder died: when is not known, only that it was before this look
    free_for = float("inf") if since is None else max(0.0, at - max(since, seen.held_at))
    again = 1.0 if free_for < COOLDOWN else float("inf")
    ok, why = may_take(lane, mine, entries(coordination), free_for, at, cooldown(last, quiet))
    if not ok:
        return False, why, last, None, again
    memory = video_memory()
    if free_for >= COOLDOWN:
        return True, why, last, memory, again
    if not memory_back(last.get("memory"), memory):
        return False, f"lease free; its video memory is not back, waiting {COOLDOWN:.0f} s at most", last, None, again
    # What the last game has not given back yet must not count as the state before the next one.
    return True, why, last, [min(pair) for pair in zip(last["memory"], memory)], again


def may_take(lane: str, mine: float, lanes: dict[str, dict], free_for: float, at: float,
             wait: float | None = None) -> tuple[bool, str]:
    """The queue's rule. ``wait`` is the cooldown that applies (``COOLDOWN`` when None)."""
    wait = COOLDOWN if wait is None else wait
    if free_for < wait:
        # one reason for the whole cooldown, so a waiter says it once per hand-over, not once a second
        return False, f"lease free; waiting out its {wait:.0f} s cooldown"
    lenders = {name: parse(entry.get("waiting_since")) for name, entry in lanes.items()
               if lane in (entry.get("lends_to") or []) and str(entry.get("state", "")).startswith("waiting")
               and live(entry, at)}
    mine = min([mine, *(since for since in lenders.values() if since is not None)])  # served at the lender's place
    for name, entry in lanes.items():
        if name == lane or name in lenders or not live(entry, at):
            continue
        if str(entry.get("state", "")).startswith("running"):
            return False, f"{name} is running"
        since = parse(entry.get("waiting_since"))
        if str(entry.get("state", "")).startswith("waiting") and since is not None and since < mine:
            if free_for < PASS_AFTER:
                return False, f"{name} has waited since {entry.get('waiting_since')}"
    return True, "our turn"


def acquire(lock: Path, coordination: Path | None, *, note: str, job: str, cancelled: threading.Event,
            report=None, lane_name: str = "workbench", poll: float = POLL, quiet: bool = False,
            since: float | None = None, lends=None) -> tuple[Lease, Lane, str]:
    """Waits for Workbench's turn and takes the lease; returns the lease, the lane and the turn token. ``quiet`` is
    recorded in the lane and the lease's owner, as ``turn`` records it, so ``wb gpu`` shows a quiet holder: the quiet
    itself is the scheduler's to give (a quiet claim), never the lease's. A quiet taker always waits the whole
    ``COOLDOWN``.

    ``since`` is the place in the queue of a taker that waited before (now, when None). ``lends``, asked at every look
    with the lane that holds the lease now (None while it is free), answers the lanes that go first: the lease is
    not taken while it names any. What it raises ends the wait."""
    lane = Lane(coordination, lane_name)
    mine = time.time() if since is None else since
    lane.publish(state="waiting", waiting_since=stamp(mine), note=note, job=job, quiet=bool(quiet))
    lane.start_heartbeat()
    reason = None
    seen = Seen()
    try:
        while not cancelled.is_set():
            at, again = time.time(), poll
            clear_gone(coordination, report)
            holder = (owner(lock) or {}) if occupied(lock) else None
            lent = []
            if lends:
                # An owner that says it released is the last one: the holder has not written its own name yet.
                lent = lends(holder.get("lane") if holder and not holder.get("releasedUtc") else None)
                if lent != (lane.entry.get("lends_to") or []):
                    lane.publish(lends_to=lent)
            if holder is not None:
                seen.held(at)
                why = f"held by {holder.get('lane') or holder.get('name') or 'another job'}"
            elif lent:
                seen.free(at, owner(lock) or {})
                why = f"{', '.join(lent)} goes first"
            else:
                ok, why, last, memory, again = look(lock, coordination, lane_name, mine, quiet=quiet, seen=seen, at=at)
                if ok:
                    token = uuid.uuid4().hex
                    try:
                        lease = Lease(lock, {"pid": os.getpid(), "lane": lane_name, "turnToken": token, "note": note,
                                             "job": job, "quiet": bool(quiet), "memory": memory,
                                             "startedUtc": stamp()}, after=last)
                        lane.publish(state="running", startedUtc=stamp())
                        return lease, lane, token
                    except OSError:
                        seen.held(time.time())
                        why = "another job took the lease first"
            if why != reason and report:
                report(why)
            reason = why
            cancelled.wait(min(poll, again))
        raise InterruptedError("cancelled while waiting for the lease")
    except BaseException:
        lane.close()
        raise


def release(lease: Lease, lane: Lane, coordination: Path | None, clean: bool = False):
    """Releases the lease and the lane; ``clean`` as in ``Lease.close``."""
    lease.close(clean)
    if coordination:
        try:
            (Path(coordination) / "last-release.json").write_text(json.dumps({"utc": stamp(), "lane": lane.name}),
                                                                   encoding="utf-8")
        except OSError:
            pass
    lane.close()
    forget(coordination)


def forget(coordination: Path | None, at: float | None = None) -> list[str]:
    """Removes the lane files that have said nothing for ``FORGET_AFTER``, idle or waiting: such a lane is live for
    nobody (a live lane beats every ``HEARTBEAT``), one lane per game session or command otherwise stays for good,
    and a waiter silent a day will not come back for its place. A lane marked running is never removed here: one whose
    holder is gone is cleared to idle first (``clear_gone``), one whose holder is alive is ``stuck``'s to name. A lane
    written again since it was read is left. Returns the lanes it removed."""
    if coordination is None or not Path(coordination).is_dir():
        return []
    at = time.time() if at is None else at
    gone = []
    for name, entry in entries(coordination).items():
        beat = parse(entry.get("updatedUtc"))
        state = str(entry.get("state") or "")
        if state.startswith("running") or beat is None or at - beat < FORGET_AFTER or live(entry, at):
            continue
        path = Path(coordination) / f"{name}.json"
        try:
            if read_entry(path).get("updatedUtc") != entry.get("updatedUtc"):
                continue  # a turn of the same name wrote it since: it is in use again
            path.unlink()
            gone.append(name)
        except (OSError, ValueError):
            continue  # another turn wrote it just now, or it is open: the next release looks again
    return gone



# --- turns for any command: wb gpu --------------------------------------------------------------------------------


def write_entry(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(value, indent=1), encoding="utf-8")
    for attempt in range(50):  # Windows refuses the replace while a reader has the file open, for milliseconds
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 49:
                temporary.unlink(missing_ok=True)
                raise
            time.sleep(0.02)


def read_entry(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def lane_name(text: str) -> str:
    if not text or not all(c.isalnum() or c in "-_." for c in text) or text.startswith("."):
        raise ValueError(f"lane {text!r}: letters, digits, - _ and . only")
    return text


def status(lock: Path, coordination: Path | None, at: float | None = None, log=None) -> dict:
    """The holder, the waiters in the order they are served, the other lanes, and the lanes cleared on this read
    because their holder was gone (each also told to ``log``)."""
    at = time.time() if at is None else at
    cleared = clear_gone(coordination, log)
    held = occupied(lock)
    lanes = {}
    for name, entry in entries(coordination).items():
        beat = parse(entry.get("updatedUtc"))
        lanes[name] = {"state": entry.get("state"), "waiting_since": entry.get("waiting_since"),
                       "heartbeat_age": None if beat is None else round(at - beat), "live": live(entry, at),
                       "pid": entry.get("pid"), "pid_started": entry.get("pid_started"), "note": entry.get("note"),
                       "session": entry.get("session"), "quiet": bool(entry.get("quiet")), "limit": entry.get("limit"),
                       "lends_to": list(entry.get("lends_to") or []), "alive": holder_alive(entry)}
    waiting = sorted((n for n, e in lanes.items() if str(e["state"] or "").startswith("waiting") and e["live"]),
                     key=lambda n: parse(lanes[n]["waiting_since"]) or float("inf"))
    since = None if held else free_since(lock, coordination)
    return {"lease": {"file": str(lock), "held": held, "holder": owner(lock) if held else None,
                      "last": None if held else owner(lock),
                      "free_for": None if held or since is None else round(max(0.0, at - since))},
            "waiters": waiting, "lanes": lanes, "stuck": stuck(lock, coordination, at, lanes),
            "cleared": cleared}


def stuck(lock: Path, coordination: Path | None, at: float | None = None, lanes: dict | None = None,
          log=None) -> list[dict]:
    """What needs a person: a lane marked running whose holder is alive but has stopped beating, and a lease held
    past the longest turn. A running lane whose holder is gone is no longer one of them: it is cleared when the lanes
    are read (``clear_gone``, told to ``log``), and a waiter with no live process holds nobody back."""
    at = time.time() if at is None else at
    if lanes is None:
        clear_gone(coordination, log)
        lanes = {name: {"state": e.get("state"), "live": live(e, at), "alive": holder_alive(e), "pid": e.get("pid"),
                        "heartbeat_age": None if parse(e.get("updatedUtc")) is None
                        else round(at - parse(e.get("updatedUtc"))), "note": e.get("note"),
                        "session": e.get("session")} for name, e in entries(coordination).items()}
    held = occupied(lock)
    issues = []
    for name, lane in lanes.items():
        state = str(lane.get("state") or "")
        if lane.get("live") or not state.startswith("running") or not lane.get("alive"):
            continue
        age = lane.get("heartbeat_age")
        silent = f"{age // 60:.0f} min" if isinstance(age, (int, float)) else "a while"
        issues.append({"lane": name, "problem": f"marked running and its holder (pid {lane.get('pid')}) is alive, but "
                                                f"it has not beaten for {silent}", "note": lane.get("note"),
                       "fix": f"wb gpu leave {name}"})
    holder = owner(lock) if held else None
    started = parse((holder or {}).get("startedUtc"))
    limit = float((holder or {}).get("limit") or LIMIT)
    if held and started and at - started > limit + 600:
        issues.append({"lane": (holder or {}).get("lane"), "problem": f"the lease has been held "
                       f"{(at - started) / 60:.0f} min, past the turn's limit", "note": (holder or {}).get("note"),
                       "fix": "find the holder's process (wb gpu shows its pid)"})
    return issues


def leave(coordination: Path, lane: str):
    """Withdraws a lane's request (or clears a stale entry): it goes idle and loses its place."""
    path = Path(coordination) / f"{lane_name(lane)}.json"
    entry = read_entry(path)
    entry.update(state="idle", waiting_since=None, updatedUtc=stamp(), pid=os.getpid(), left=stamp())
    write_entry(path, entry)


def stop_tree(process: subprocess.Popen):
    try:
        os.killpg(process.pid, 9)
    except OSError:
        process.kill()


def turn(lock: Path, coordination: Path, lane: str, command: list[str], *, note: str = "", limit: float = LIMIT,
         quiet: bool = False, session: str | None = None, token_env: list[str] = (), lane_env: list[str] = (),
         extra_env: dict | None = None, log=print, cancelled: threading.Event | None = None,
         poll: float | None = None) -> int:
    """Queues ``lane``, waits for its turn, holds the lease while ``command`` runs (at most ``limit`` seconds), then
    releases it; returns the command's exit code. The command gets the turn token in WB_TURN_TOKEN and every name
    in ``token_env``, the lane in WB_TURN_LANE and ``lane_env``, so launchers under it join the held lease."""
    lane = lane_name(lane)
    cancelled = cancelled or threading.Event()
    path = Path(coordination) / f"{lane}.json"
    earlier = read_entry(path)
    # A lane that was already waiting keeps its place: a restarted turn is the same request.
    since = earlier.get("waiting_since") if str(earlier.get("state", "")).startswith("waiting") else None
    mine = parse(since) or time.time()
    entry = {"state": "waiting", "waiting_since": stamp(mine), "note": note, "session": session,
             "command": list(command), "pid": os.getpid(), "pid_started": started_at(os.getpid()),
             "quiet": bool(quiet), "limit": limit, "updatedUtc": stamp()}
    guard = threading.Lock()

    def publish(**changes):
        with guard:
            entry.update(changes, updatedUtc=stamp(), pid=os.getpid())
            write_entry(path, entry)

    publish()
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT):
            try:
                publish()
            except OSError as error:  # one missed beat is harmless; a dead heartbeat thread is not
                log(f"{stamp()} heartbeat write failed: {error}")
    threading.Thread(target=beat, daemon=True).start()
    log(f"{stamp()} queued {lane} (waiting since {entry['waiting_since']})")
    held, reason, seen, clean = None, None, Seen(), False
    try:
        while held is None:
            if cancelled.is_set():
                raise InterruptedError("cancelled while waiting for the lease")
            at, again = time.time(), POLL if poll is None else poll
            clear_gone(coordination, lambda line: log(f"{stamp()} {line}"))
            if occupied(lock):
                seen.held(at)
                holder = owner(lock) or {}
                why = f"lease held by {holder.get('lane') or holder.get('name') or 'another job'}"
            else:
                ok, why, last, memory, again = look(lock, coordination, lane, mine, quiet=quiet, seen=seen, at=at)
                if ok:
                    token = uuid.uuid4().hex
                    try:
                        held = Lease(lock, {"pid": os.getpid(), "name": f"turn-{lane}", "lane": lane, "turnToken": token,
                                            "note": note, "quiet": bool(quiet), "limit": limit, "memory": memory,
                                            "startedUtc": stamp()}, after=last)
                        break
                    except OSError:
                        seen.held(time.time())
                        why = "another taker took the lease first"
            if why != reason:
                log(f"{stamp()} waiting: {why}")
                reason = why
            cancelled.wait(min(POLL if poll is None else poll, again))
        publish(state="running", startedUtc=stamp())
        log(f"{stamp()} running {lane}: {' '.join(command)}")
        env = dict(os.environ, **(extra_env or {}))
        env.update({name: token for name in [TOKEN_ENV, *token_env]})
        env.update({name: lane for name in [LANE_ENV, *lane_env]})
        env.update({"WB_LEASE_FILE": str(lock), "WB_COORDINATION_DIR": str(coordination)})
        try:
            process = subprocess.Popen(list(command), env=env, start_new_session=True)
        except OSError as error:
            log(f"{stamp()} cannot start {command[0]}: {error}")
            return 127
        try:
            code = process.wait(timeout=limit)
            clean = code == 0
        except subprocess.TimeoutExpired:
            log(f"{stamp()} the turn passed its {limit:.0f} s limit; stopping its command")
            stop_tree(process)
            code = process.wait()
        except KeyboardInterrupt:
            stop_tree(process)
            process.wait()
            raise
        log(f"{stamp()} turn finished with exit {code}")
        return code
    finally:
        stop.set()
        if held is not None:
            held.close(clean)
            write_entry(Path(coordination) / "last-release.json", {"utc": stamp(), "lane": lane})
            log(f"{stamp()} released the lease")
        publish(state="idle", waiting_since=None, **({"releasedUtc": stamp()} if held is not None else {}))
        forget(coordination)


def detach(argv: list[str], coordination: Path, lane: str, cwd: Path | None = None) -> dict:
    """Runs ``argv`` (a ``wb gpu run`` without --detach) as a process of its own that outlives the shell: a session
    of its own, with no terminal. Its log is in <coordination>/logs."""
    logs = Path(coordination) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"{lane_name(lane)}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    with open(log, "w", encoding="utf-8") as stream:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                   cwd=str(cwd) if cwd else None, close_fds=True, start_new_session=True)
    return {"detached": process.pid, "log": str(log)}


def paths(settings) -> tuple[Path, Path, dict]:
    """The lock, the coordination folder and the alias names, as this machine's config names them."""
    runner = settings.runner
    lab = getattr(settings, "lab", None) or {}
    home = Path(os.path.expanduser(lab.get("home") or runner["lab_home"]))
    if not home.is_absolute():
        home = (Path(__file__).resolve().parents[2] / home).resolve()
    lock = Path(runner.get("lease_file") or home / "lease" / "gpu.lock")
    coordination = Path(runner.get("coordination_dir") or home / "coordination")
    env = lab.get("env") or {}
    aliases = {"token": [*runner.get("token_env", []), *[n for n, v in env.items() if v == "token"]],
               "lane": [*runner.get("lane_env", []), *[n for n, v in env.items() if v == "lane"]]}
    return lock, coordination, aliases
