"""Host-side work the daemon knows by its heartbeat, as the CLI and ``wb mcp`` see it: a verb's keeper (``v_...``,
``wb.verbs``) and a play (``p_...``, ``wb play``). Neither is a daemon job. Each registers with the daemon when it
starts (``POST /v1/activities``), beats every ``BEAT_S`` seconds from a thread of its own, and ends with its exit
code; the daemon marks one that stops beating lost, and a beat brings it back. A keeper that outlives a ``wb down``
keeps trying, and registers again when the daemon has forgotten it.

The daemon runs in a container and cannot see a host's processes, so what a person does with an activity is done
here, on the host that started it: ``stop`` signals the pid it recorded once that pid's start time says it is still
the same process, and ``logs`` reads the output from the host path it recorded (a verb's ``output.log``, a play's
session folder). From another host, or once the pid is gone, nothing is signalled and the answer says why.

Standard library only: the keeper (``python -m wb.verbs``) imports it.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import threading
import time
from pathlib import Path

from .client import Client, WbError

BEAT_S = 10.0            # how often an activity beats; the daemon marks it lost after 60 s without one
LOST_AFTER_S = 60.0      # the daemon's ACTIVITY_LOST_AFTER: unheard this long, a claim may have been marked lost
REACH_S = 5.0            # how long one request to the daemon may take: a beat must never hold up the work it reports
CLOSE_WAIT_S = 90.0      # how long a play asked to close through its session may take to end before it is interrupted
LOST_SHOWN_S = 86_400    # a lost activity is listed for a day after its last beat
ID = re.compile(r"^[jvp]_\w+$")
KINDS = {"j": "job", "v": "verb", "p": "play"}
LIVE = ("waiting", "running")
CONSOLES = ("server-console.log", "client-console.log", "driver.log")  # a play's logs, in its session folder


class Refused(Exception):
    """What cannot be done with an activity from here, said so that a person knows where it can."""


def this_host() -> str:
    return socket.gethostname()


def shaped(text: str | None) -> bool:
    """Whether ``text`` reads as an id Workbench gives: j_... (a job), v_... (a verb), p_... (a play)."""
    return bool(text) and bool(ID.match(text))


def kind_of(ident: str) -> str:
    return KINDS.get(ident[:1], "job")


def _client() -> Client:
    return Client(timeout=REACH_S)  # a fresh one per request: the daemon's token changes at every wb up


class Beat:
    """One activity's registration and heartbeat. ``start`` registers it (or leaves that to the thread) and starts
    beating; ``end`` stops the beat and says how it ended. Nothing here raises when the daemon is not there.

    ``claim`` makes it a claim on a quiet machine (a quiet activity: the scheduler starts no new root job while it
    waits or holds); ``row`` is the daemon's last answer, which says when it was granted. Once claimed, ``lost`` says
    why the claim may not have held throughout: the daemon marked it lost (a beat came back ``revived``), forgot it
    (it was registered again), or heard nothing from it for a minute."""

    def __init__(self, ident: str, fields: dict, client=_client, every: float = BEAT_S):
        self.id, self.fields, self._client, self.every = ident, dict(fields), client, every
        self.known = False   # whether the daemon holds the activity, as far as the last answer said
        self.reached = False  # whether the daemon ever answered
        self.row: dict | None = None    # the daemon's last answer
        self.claimed = False
        self.lost: str | None = None    # why a claim may not have held, once it may not have
        self.answered = time.monotonic()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _seen(self, row):
        now = time.monotonic()
        if self.claimed and self.lost is None and now - self.answered >= LOST_AFTER_S:
            self.lost = f"no beat reached the daemon for {now - self.answered:.0f} s"
        self.answered = now
        if isinstance(row, dict):
            self.row = row
            if self.claimed and row.get("revived") and self.lost is None:
                self.lost = "the daemon marked it lost (no beat for a minute)"

    def _open(self) -> bool:
        try:
            row = self._client().open_activity(self.id, **self.fields)
            self.known = self.reached = True
            if self.claimed and self.lost is None:
                self.lost = "the daemon forgot it, and it was registered again"
            self._seen(row)
        except WbError as error:
            if error.status is not None:
                self.reached = True
            if error.status == 409:  # registered already: an answer lost on its way back
                self.known = True
        except Exception:  # noqa: BLE001 - a heartbeat never takes the work down with it
            pass
        return self.known

    def _beat(self, **fields) -> dict | None:
        try:
            row = self._client().beat_activity(self.id, **fields)
            self._seen(row)
            return row
        except WbError as error:
            if error.status == 404:
                self.known = False  # the daemon has forgotten it (a new state folder): register it again
            elif error.status == 409:
                self._stop.set()    # ended there already: nothing more to say
        except Exception:  # noqa: BLE001
            pass
        return None

    def beat(self, **fields) -> dict | None:
        """One beat now, with ``fields`` (state, note); the daemon's answer, or None when it did not answer."""
        if not self.known:
            self._open()
        row = self._beat(**fields) if self.known else None
        if row is None:
            self.check()
        return row

    def claim(self, parent: str | None = None) -> dict | None:
        """Makes this activity a claim on a quiet machine, waiting for its grant; ``parent`` is the job it runs under
        (WB_JOB), which the scheduler leaves out with its ancestors. The daemon's answer, or None."""
        self.fields["quiet"] = True
        if parent:
            self.fields["parent"] = parent
        self.claimed, self.answered = True, time.monotonic()
        return self.beat(state="waiting", quiet=True, **({"parent": parent} if parent else {}))

    def withdraw(self) -> bool:
        """Hands the claim back, so new jobs start again; True once the daemon says it holds none (else ask again). A
        ``claim`` made after that is a new one, which waits for a grant of its own."""
        self.fields.pop("quiet", None)
        self.claimed, self.lost = False, None
        row = self.beat(state="waiting", quiet=False)
        return row is not None and not row.get("quiet")

    def check(self) -> str | None:
        """Why the claim may not have held, counting the time since the daemon last answered."""
        if self.claimed and self.lost is None and time.monotonic() - self.answered >= LOST_AFTER_S:
            self.lost = f"no beat reached the daemon for {time.monotonic() - self.answered:.0f} s"
        return self.lost

    def _run(self):
        delay = 0.0 if not self.known else self.every
        while not self._stop.wait(delay):
            if self.known:
                self._beat()
            if not self.known and not self._stop.is_set():
                self._open()
            delay = self.every

    def start(self, register: bool = True) -> bool:
        """Starts beating; with ``register``, registers first and answers whether the daemon took it (else the
        thread registers it, so the work starts at once)."""
        if register:
            self._open()
        self._thread = threading.Thread(target=self._run, name=f"beat {self.id}", daemon=True)
        self._thread.start()
        return self.known

    def end(self, code: int | None = None, state: str = "ended", why: str | None = None):
        self.check()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(REACH_S + 1)
        if not self.known:
            self._open()  # a daemon that came back meanwhile still hears how it ended
        if self.known:
            try:
                self._client().end_activity(self.id, **{k: v for k, v in (("code", code), ("state", state),
                                                                          ("why", why)) if v is not None})
            except Exception:  # noqa: BLE001 - unheard, it is marked lost after a minute
                pass


def find(client, ident: str) -> dict | None:
    """The daemon's record of an activity, or None when it holds none (or is an older daemon without the table)."""
    try:
        return client.activity(ident)
    except WbError as error:
        if error.status == 404:
            return None
        raise


def look(client, ident: str, root: Path | None = None) -> dict | None:
    """An activity as it stands: the daemon's record, and for a verb whose keeper's folder is on this host, how
    that folder says it stands (which is first-hand: a keeper that could not reach the daemon still writes it). A
    verb the daemon never heard of is found by its folder alone, and so is one while the daemon does not answer."""
    record, unreachable = None, None
    try:
        record = find(client, ident)
    except WbError as error:
        if error.status is not None or not ident.startswith("v_"):
            raise
        unreachable = error
    if ident.startswith("v_"):
        verb = verb_folder(record or {"id": ident}, root)
        if verb is not None:
            return {**(record or {}), **from_folder(verb)}
    if unreachable is not None:
        raise unreachable
    return record


def _iso(seconds) -> str | None:
    if not isinstance(seconds, (int, float)):
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds)) + f".{int(seconds * 1000) % 1000:03d}Z"


def from_folder(verb) -> dict:
    """A verb's keeper folder read as an activity record: what the daemon would hold, as the folder says it."""
    from . import verbs
    try:
        record = verb.record()
    except (OSError, ValueError):
        record = {}
    ran, keeper, ended = verb.look(), verb.keeper(), verb.ended() or {}
    found = {"id": verb.id, "kind": "verb", "words": record.get("words"), "cwd": record.get("cwd"),
             "host": this_host(), "pid": keeper[0] if keeper else None, "pid_started": keeper[1] if keeper else None,
             "state": ran.state, "code": ran.code, "output": str(verb.folder / verbs.OUTPUT),
             "started": _iso(record.get("started")), "ended": _iso(ended.get("ended"))}
    if ran.state == "stopped":
        found["why"] = ran.why
    elif ran.state == "lost":
        found["why"] = "its keeper is gone and left no exit code"
    return {key: value for key, value in found.items() if value is not None or key in ("code",)}


def listed(client, **filters) -> list[dict]:
    """Activities as the daemon lists them, newest first, with the lost ones past a day left out; an older daemon
    without the table lists none."""
    try:
        found = client.activities(**filters)
    except WbError as error:
        if error.status == 404:
            return []
        raise
    now = time.time()
    return [item for item in found if item.get("state") != "lost" or now - _stamp(item.get("beat"), now)
            <= LOST_SHOWN_S]


def _stamp(text, default: float) -> float:
    import datetime
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp() if text else default
    except ValueError:
        return default


def timed(activity: dict, now: float | None = None) -> tuple[str, str, float]:
    """When an activity started, as its age and how long it ran (to its end, or now while it runs), and when it
    started as seconds, for ordering it among jobs."""
    from .client import _span
    now = time.time() if now is None else now
    started = _stamp(activity.get("started"), now)
    ended = _stamp(activity.get("ended"), now) if activity.get("ended") else now
    seconds = max(now - started, 0)
    age = next(f"{int(seconds // size)}{unit}" for size, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s"))
               if seconds >= size or unit == "s")
    return age, _span(max(ended - started, 0)), started


def said(activity: dict) -> str:
    """What an activity runs, as its words read: ``wb play gtceur``."""
    return "wb " + " ".join(activity.get("words") or [kind_of(activity["id"])])


def outcome(activity: dict) -> str:
    """How it ended, in a word or two: exit N, or why it was stopped or lost; empty while it runs."""
    state = activity.get("state")
    if state in LIVE:
        return ""
    if state == "ended":
        return f"exit {activity['code']}" if activity.get("code") is not None else "ended"
    return activity.get("why") or str(state)


def exit_code(activity: dict) -> int:
    """The exit code ``wb job`` gives for an activity, as for a job: its own exit code once it ended, 4 when it was
    stopped or lost, 5 while it runs."""
    from .client import EXIT_NOT_SETTLED, EXIT_PENDING
    state = activity.get("state")
    if state in LIVE:
        return EXIT_PENDING
    if state == "ended" and isinstance(activity.get("code"), int):
        return activity["code"]
    return EXIT_NOT_SETTLED


def lines(activity: dict) -> list[str]:
    """An activity as ``wb job`` prints it."""
    head = f"{activity['state']}  {kind_of(activity['id'])}  {activity['id']}  {said(activity)}"
    out = [head + (f"  ({outcome(activity)})" if outcome(activity) else "")]
    age, took, _ = timed(activity)
    where = f"  on {activity.get('host') or '?'}, pid {activity.get('pid') or '?'}; started {age} ago, ran {took}"
    if activity.get("state") in LIVE + ("lost",) and activity.get("beat_age_s") is not None:
        where += f"; last beat {activity['beat_age_s']} s ago"
    out.append(where)
    if activity.get("caller"):
        out.append(f"  caller {activity['caller']}")
    if activity.get("cwd"):
        out.append(f"  folder {activity['cwd']}")
    if activity.get("session"):
        out.append(f"  session {activity['session']}" + ("  (gpu)" if activity.get("gpu") else ""))
    if activity.get("note"):
        out.append(f"  note {activity['note']}")
    if activity.get("output"):
        out.append(f"  output {activity['output']}  (wb logs {activity['id']})")
    return out


def wait(client, ident: str, seconds: float | None, cancelled: threading.Event | None = None,
         poll: float = 2.0) -> dict | None:
    """The activity once it is no longer live, else as it stands when ``seconds`` pass (None: no limit)."""
    deadline = None if seconds is None else time.monotonic() + seconds
    cancelled = cancelled or threading.Event()
    while True:
        found = find(client, ident)
        if found is None or found.get("state") not in LIVE or cancelled.is_set():
            return found
        if deadline is not None and time.monotonic() >= deadline:
            return found
        left = poll if deadline is None else max(0.05, min(poll, deadline - time.monotonic()))
        cancelled.wait(left)


# -- one table of everything Workbench started -------------------------------------------------------------------

JOB_STATES = ("queued", "running", "awaiting_approval", "settled", "cancelled", "interrupted")
ACTIVITY_STATES = ("waiting", "running", "ended", "stopped", "lost")


def listing(client, *, kind=None, state=None, command=None, limit=30, mine=None, every=False) -> tuple[list, int]:
    """Everything Workbench started, newest first, as rows for one table: (kind, item, count, since), where a job's
    item is its envelope (a run of like jobs folded into one row unless ``every``) and a verb's or a play's is its
    activity. ``state`` and ``command`` keep what has them: a job state lists no activity, an activity state
    (waiting, ended, stopped, lost) no job, and a command only jobs. Also how many idle rounds were left out."""
    from .client import ALIKE_FETCH, folded, quiet
    want_jobs = kind in (None, "job") and (state is None or state in JOB_STATES)
    want_activities = kind in (None, "verb", "play") and not command and (state is None or state in ACTIVITY_STATES)
    rows, hidden = [], 0
    if want_jobs:
        envelopes = client.jobs(state=state, command=command,
                                limit=limit if every else min(limit * ALIKE_FETCH, 1000), caller=mine)
        if not every and not command:  # a schedule's rounds that found nothing to do; --command or --all shows them
            envelopes, hidden = quiet(envelopes)
        jobs = [(env, 1, "") for env in envelopes] if every else folded(envelopes)
        rows += [("job", env, count, since) for env, count, since in jobs[:limit]]
    if want_activities:
        found = listed(client, state=state, kind=None if kind in (None, "job") else kind, caller=mine, limit=limit)
        rows += [(item["kind"], item, 1, "") for item in found]

    def started(row) -> float:
        kind, item = row[0], row[1]
        when = (item.get("timings") or {}).get("submitted") if kind == "job" else item.get("started")
        return _stamp(when, 0.0)
    return sorted(rows, key=started, reverse=True)[:limit], hidden


def row_line(kind: str, item: dict, count: int = 1, since: str = "", width: int = 176) -> str:
    """One row of ``wb jobs``: id, kind, age, how long it ran, state, outcome, what it runs, summary."""
    from .client import alike
    from .client import timed as job_timed
    if kind == "job":
        state = item["state"] + (f" ({item['phase']})" if item.get("phase") and item["state"] == "queued" else "")
        age, took = job_timed(item)
        return (f"{item['job']}  {kind:<4}  {age + ' ago' if age else '':>7}  {took:>6}  {state:<21} "
                f"{str(item.get('outcome') or ''):<11} {item['command']:<24} {item.get('summary') or ''}"[:width]
                + alike(count, since))
    age, took, _ = timed(item)
    return (f"{item['id']}  {kind:<4}  {age + ' ago':>7}  {took:>6}  {item['state']:<21} "
            f"{outcome(item):<11} {said(item):<24} {item.get('note') or ''}"[:width]).rstrip()


def running(client, health: dict) -> dict:
    """How many jobs, verbs and plays run: the jobs from the daemon's health, the verbs and plays from its
    activities (waiting ones count: they hold their place)."""
    counts = {"job": int(health.get("running") or 0), "verb": 0, "play": 0}
    try:
        found = listed(client, limit=1000)
    except Exception:  # noqa: BLE001 - a count is a courtesy: the status it is part of still answers
        found = []
    for item in found:
        if item.get("state") in LIVE and item.get("kind") in counts:
            counts[item["kind"]] += 1
    return counts


def running_text(counts: dict) -> str:
    """``2 jobs, 1 verb, 1 play``."""
    return ", ".join(f"{n} {kind}{'' if n == 1 else 's'}" for kind, n in counts.items())


# -- on the host that started it -----------------------------------------------------------------------------------

def _here(activity: dict):
    if activity.get("host") and activity["host"] != this_host():
        raise Refused(f"{activity['id']} was started by {activity.get('caller') or 'someone'} on {activity['host']}; "
                      "it can only be stopped there")


def verb_folder(activity: dict, root: Path | None = None):
    """The keeper's folder of a verb on this host (its record, pid and output), or None."""
    from . import verbs
    output = activity.get("output")
    if output:
        folder = Path(output).parent
        if folder.name == activity["id"] and (folder / verbs.RECORD).is_file():
            return verbs.Verb(folder)
    return verbs.Verb.find(activity["id"], root)


def stop(activity: dict, root: Path | None = None, close_wait: float = CLOSE_WAIT_S,
         cancelled: threading.Event | None = None, tell=None) -> str:
    """Stops a verb or a play this host started, as Ctrl+C would, and says what was done. A play with an open
    session is first closed through it ('session close' in its commands file), so its game ends as a person closing
    it would; it is interrupted only if it is still going ``close_wait`` seconds later. Raises Refused for one from
    another host, or whose pid is gone or now another process's."""
    from . import verbs
    ident, state = activity["id"], activity.get("state")
    if state not in LIVE + ("lost",):
        return f"{ident} has {state} already; nothing to stop"
    _here(activity)
    if ident.startswith("v_"):
        verb = verb_folder(activity, root)
        if verb is not None:
            if verb.stop():
                return f"stop asked: {ident} ends once its own clean-up is done"
            raise Refused(f"{ident} is not running here any more (its keeper and its verb are gone); nothing was "
                          "signalled")
    pid, started = activity.get("pid"), activity.get("pid_started")
    if not verbs._alive(pid, started):
        raise Refused(f"{ident} is not running here any more: pid {pid} is gone, or is another process now; nothing "
                      "was signalled")
    if ident.startswith("p_") and activity.get("output"):
        commands = Path(activity["output"]) / "commands.txt"
        if commands.is_file():
            with open(commands, "a", encoding="utf-8") as stream:
                stream.write("session close\n")
            if tell:
                tell(f"{ident}: asked its session to close (session close in {commands})")
            deadline = time.monotonic() + close_wait
            cancelled = cancelled or threading.Event()
            while verbs._alive(pid, started) and time.monotonic() < deadline and not cancelled.is_set():
                cancelled.wait(0.5)
            if not verbs._alive(pid, started):
                return f"{ident} closed through its session"
    try:
        os.kill(int(pid), signal.SIGTERM if ident.startswith("v_") else signal.SIGINT)
    except OSError as error:
        raise Refused(f"{ident}: pid {pid} could not be signalled: {error}") from None
    return f"stop asked: {ident} (pid {pid}) ends once its own clean-up is done"


def log_text(activity: dict, limit: int = 100) -> str:
    """The last ``limit`` lines an activity wrote: a verb's output, a play's console logs (each headed by its
    file); reading a play's counts as using its session. Raises Refused when they are on another host."""
    ident = activity["id"]
    if activity.get("host") and activity["host"] != this_host():
        raise Refused(f"{ident} ran on {activity['host']}: its output is there, in {activity.get('output') or '?'}")
    if ident.startswith("v_"):
        verb = verb_folder(activity)
        text = verb.output(limit=max(limit, 1) * 400, head=0) if verb is not None else ""
        return "\n".join(text.splitlines()[-limit:]) if text else f"{ident} has printed nothing yet"
    folder = Path(activity.get("output") or "")
    if activity.get("output") and activity.get("host") == this_host():
        from .session import read_logs
        read_logs(folder)
    parts = []
    for name in CONSOLES:
        path = folder / name
        if activity.get("output") and path.is_file():
            parts.append(f"== {path}\n" + _last_lines(path, limit))
    return "\n".join(parts) or f"{ident} has no session log yet (its session folder: {activity.get('output') or '?'})"


def _last_lines(path: Path, limit: int) -> str:
    """A file's last ``limit`` lines, read from its end."""
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - max(limit, 1) * 400))
        text = handle.read().decode("utf-8", "replace").replace("\r\n", "\n")
    return "\n".join(text.strip().splitlines()[-limit:])
