"""The Workbench service: registry, promises (jobs), quotes and approval, scheduling and execution.

Lifecycle (spec 6.1): submit → validate → (spends: quoting → awaiting_approval → approve) → queued →
running → settled | cancelled | interrupted. Every valid POST creates a job (S5); one that cannot run
settles at once with ``usage`` or ``environment`` and the reasons.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import platform
import re
import secrets as pysecrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import __version__, types
from .db import Database, dumps
from .logs import REDACT, LogHub
from .manifest import Command, Module
from .module import Cancelled, ParamError, sha256_tree
from .paths import PathError, PathMap
from .requirements import Activation, Checker, Reason
from .scheduler import LOCAL_MACHINES, Running, Scheduling, _Condition, _Params  # noqa: F401
from .settings import Settings

SCHEMA = "wb/result/v1"
TERMINAL = {"settled", "cancelled", "interrupted"}
LIVE = "state NOT IN ('settled', 'cancelled', 'interrupted')"  # SQL: a job that has not ended (TERMINAL)
WAKE_STATES = TERMINAL | {"awaiting_approval"}
END_RETRY = 5.0  # seconds between two tries to store the end of a job while nothing can be stored
CODES = {"ok": 0, "finding": 1, "usage": 2, "environment": 3}
DIGEST_SAID_EVERY = 30.0  # seconds between two progress lines of one input's digest
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
REPO_ROOT = Path(__file__).resolve().parents[2]


def new_id(prefix: str) -> str:
    """Time-ordered ids: 10 characters of milliseconds, 12 random, Crockford base32."""
    stamp = int(time.time() * 1000)
    head = "".join(_CROCKFORD[(stamp >> (5 * i)) & 31] for i in reversed(range(10)))
    tail = "".join(pysecrets.choice(_CROCKFORD) for _ in range(12))
    return f"{prefix}_{head}{tail}"


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1000) % 1000:03d}Z"


class NotFound(Exception):
    pass


# Former command names are counted at each use (shim_use) so wb doctor --migration can say whether anything still asks
# for one before a cut. A name that is gone is answered as any unknown name, with the names it is close to.
SHIM_DAYS = 30  # how far back wb doctor --migration lists the uses of an old name


# Activities (core migration 9): host-side work that is no daemon job, known by its heartbeat. The id is the client's
# (v_... for a verb's keeper, p_... for a play); a running or waiting one with no beat for ACTIVITY_LOST_AFTER seconds
# is marked lost by the expiry loop, and a beat brings a lost one back. A quiet one is a claim on a quiet machine
# (Scheduling: no new root job starts while it waits or holds; it is granted once no job runs here); its parent, a job
# it runs under (WB_JOB), is left out with that job's own ancestors, and is kept in memory only: a restart interrupts
# every running job, so no lineage is left to leave out.
ACTIVITY_ID = re.compile(r"^[vp]_\w{1,96}$")
JOB_ID = re.compile(r"^j_\w{1,96}$")
ACTIVITY_KINDS = {"v": "verb", "p": "play"}
ACTIVITY_STATES = ("waiting", "running", "ended", "stopped", "lost")
ACTIVITY_LIVE = ("waiting", "running")
ACTIVITY_LOST_AFTER = 60.0
_ACTIVITY_TEXT = {"caller": 80, "cwd": 4096, "host": 255, "pid_started": 64, "note": 1024, "session": 255,
                  "output": 4096}


class Conflict(Exception):
    def __init__(self, message: str, envelope: dict | None = None):
        super().__init__(message)
        self.envelope = envelope


class BadRequest(Exception):
    pass


@dataclass
class Entry:
    module: Module
    command: Command
    activation: Activation


@dataclass
class Collected:
    measurements: list = field(default_factory=list)
    artifacts: list = field(default_factory=list)
    phases: dict = field(default_factory=dict)
    cost: dict | None = None
    machine: dict = field(default_factory=dict)
    toolchain: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    last_phase: tuple | None = None


class Workbench(Scheduling):
    def __init__(self, settings: Settings, modules: list[Module], *, hub: LogHub | None = None,
                 checker: Checker | None = None, host_client=None, worker_python: str | None = None):
        self.settings = settings
        self.modules = {m.name: m for m in modules}
        self.state = settings.state_dir
        self.state.mkdir(parents=True, exist_ok=True)
        core = settings.core
        self.hub = hub or LogHub(self.state, rotate_mb=core["logging"]["rotate_mb"],
                                 file_level=core["logging"]["file_level"],
                                 stdout_level=core["logging"]["stdout_level"], color=core["logging"]["color"])
        self.db = Database(self.state / "db" / "wb.sqlite")
        for module in modules:
            applied = self.db.migrate_dir(module.name, module.migrations)
            if applied:
                self.hub.info(f"applied {applied} migration(s)", module=module.name)
        self.host = host_client
        self.checker = checker or Checker(settings, host_probe=self._probe_host if host_client else None)
        self.paths = PathMap(settings.roots)
        self.host = host_client
        self.python = worker_python or sys.executable
        self.cond = _Condition()
        self.running: dict[str, Running] = {}
        self.waiting: dict[str, dict] = {}  # queued job -> {reason, since}: why the dispatcher has not started it
        self.stalled: list[dict] = []       # queued jobs nothing can start while every running job waits on them
        self.inline_calls = 0
        # A job's own token (by its SHA-256): it may do what the job needs (submit children, call inline, read) but
        # never approve a quote, which takes the person's token. Revoked when the job ends.
        self.job_tokens: dict[str, str] = {}
        self.hooks: dict[str, dict] = {}    # module -> the outcome of its start-up hook, shown by health
        self.quoting: set[str] = set()
        self.claim_parents: dict[str, str] = {}       # quiet activity -> the job it runs under (WB_JOB)
        self.claim_waiting: dict[str, dict] = {}  # waiting quiet activity -> {jobs: running here, claim: holding}
        # A queued or running job's memory, for a command whose manifest sizes it (resources.mem_from): measured once
        # at submit from what the job will run, and again after a restart.
        self.sized: dict[str, float] = {}
        self.sizers: dict[str, object] = {}
        self.seq: dict[str, int] = {}
        self.stopping = threading.Event()
        self.cpu_budget = core["budget"].get("cpu_cores") or float(os.cpu_count() or 2)
        self.mem_budget = core["budget"].get("mem_gb") or _total_memory_gb()
        self.image_digest = os.environ.get("WB_IMAGE_DIGEST")
        from .identity import source_commit
        self.commit = source_commit()   # the Workbench code this daemon runs
        self.draining = False           # a deploy is waiting for running jobs: no new root job starts
        self.install_id = _install_id(self.state)
        self.started = time.time()
        self.registry: dict[str, Entry] = {}
        self.aliases: dict[str, str] = {}
        self.recorded: dict[str, str] = {}
        self.reloader = None  # the daemon's settings loader, for reload_config
        self._digests: dict = {}  # input files' digests by path, size and mtime, so a cached command re-reads no data
        self._build_registry()
        self._redact_secrets()
        self.threads: list[threading.Thread] = []

    def _probe_host(self, settings) -> str | None:
        try:
            health = self.host.health()
        except Exception as error:  # noqa: BLE001
            return f"wb-host does not answer: {error}"
        theirs = health.get("commit")
        if theirs and self.commit and theirs != self.commit:
            from .identity import short
            return (f"the host runner runs Workbench {short(theirs)} and the daemon {short(self.commit)}, so their "
                    "commands may not match: run wb deploy")
        return None

    # ------------------------------------------------------------------------------------------
    # registry
    def _build_registry(self):
        active_modules = set()
        # Two passes so `module` requirements see which modules have any active command.
        for _ in range(2):
            self.checker.active_modules = active_modules
            registry = {}
            for module in self.modules.values():
                for command in module.commands:
                    if command.full in registry:
                        raise ValueError(f"{command.own} and {registry[command.full].command.own} are both filed as "
                                         f"{command.full}")
                    activation = self.checker.activation(module, command, volatile=False)
                    registry[command.full] = Entry(module, command, activation)
            active_modules = {e.module.name for e in registry.values() if e.activation.active}
        self.registry = registry
        self.aliases = {}
        self.recorded = {}  # the older names job rows may carry, each to its command: found, never accepted at submit
        for name, entry in registry.items():
            for alias in entry.command.former:
                if alias in registry or alias in self.aliases:
                    raise ValueError(f"alias {alias} of {name} names another command too")
                self.aliases[alias] = name
            for old in entry.command.recorded:
                if old not in registry:
                    self.recorded.setdefault(old, name)

    # The parts of the settings the running service was built around: a change to one needs a restart.
    # Parking is one of them: a module's startup hook runs only at start, so one unparked by a reload would skip it.
    FIXED = ("api", "host", "state", "logging", "config", "image", "jdks", "modules")

    def reload_config(self) -> dict:
        """Re-reads the config folders. Module config, schedules, quotes and the budget apply to jobs that start from
        now on (a running job keeps the config it started with), and activation is checked again; what the service
        was built around (its API, host runner, state, logs, config layers, mounted roots and secrets) needs a
        restart, so a change there is refused and nothing changes."""
        if self.reloader is None:
            raise BadRequest("this service was started without its config loader, so it cannot reload")
        fresh = self.reloader()
        changed = [f"core.{key}" for key in self.FIXED if fresh.core.get(key) != self.settings.core.get(key)]
        if [r.__dict__ for r in fresh.roots] != [r.__dict__ for r in self.settings.roots]:
            changed.append("paths.roots")
        if fresh.secrets != self.settings.secrets:
            changed.append("secrets")
        if changed:
            raise BadRequest(f"{', '.join(changed)} changed, which needs `wb restart` (it drains running jobs "
                             "first); nothing was reloaded")
        with self.cond:
            self.settings = fresh
            self.cpu_budget = fresh.core["budget"].get("cpu_cores") or float(os.cpu_count() or 2)
            self.mem_budget = fresh.core["budget"].get("mem_gb") or _total_memory_gb()
            self._build_registry()
            self.cond.notify_all()
        active = sum(e.activation.active for e in self.registry.values())
        self.hub.info(f"config reloaded: {active} of {len(self.registry)} commands active")
        return {"reloaded": True, "active": active, "commands": len(self.registry)}

    def _redact_secrets(self):
        for name in self.settings.secrets:
            path = self.settings.secret_path(name)
            try:
                if path and path.is_file() and path.stat().st_size < 65536:
                    REDACT.add(path.read_text(encoding="utf-8", errors="replace").strip())
            except OSError:
                pass

    def describe_commands(self, all: bool = False) -> list[dict]:  # noqa: A002 - the listing's own word (wb ls --all)
        """Every command a listing shows, or with ``all`` every command: an unlisted one (``listed = false``, or
        another's plumbing by ``internal``) is still runnable and described by name."""
        out = []
        for name in sorted(self.registry):
            entry = self.registry[name]
            if not all and not entry.command.shown:
                continue
            item = entry.command.describe()
            item["active"] = entry.activation.active
            item["reasons"] = [r.as_dict() for r in entry.activation.reasons]
            out.append(item)
        return out

    def entry(self, name: str, *, via: str | None = None) -> Entry:
        """The command ``name`` (or a former name) names. An unknown one is refused with the names it is close to
        and where to list them, said as the asker lists commands: ``via`` mcp names the MCP tool, else the CLI."""
        entry = self.registry.get(name) or self.registry.get(self.aliases.get(name, ""))
        if entry is None:
            raise NotFound(self._unknown(name, via))
        return entry

    def lookup(self, name: str) -> Entry | None:
        """The command ``name`` names, by its name, a former one or an older one a job row carries, or None; counts
        nothing. For names Workbench itself recorded (a job row), which may be an older name in rows from before a
        rename."""
        return self.registry.get(name) or self.registry.get(self.aliases.get(name) or self.recorded.get(name, ""))

    def names_of(self, name: str) -> list[str]:
        """Every name a job of the command ``name`` names may be recorded under: its name, then its former and older
        names (rows written before a rename keep the name they were submitted under); an unknown name, alone."""
        entry = self.lookup(name)
        return [entry.command.full, *entry.command.recorded] if entry else [name]

    def note_shim(self, name: str, caller: str | None = None, instead: str | None = None, *,
                  ts: float | None = None):
        """Counts one use of an old name (a former command name, an old verb, flag or parameter): by name, caller and
        day (core migration 10), what wb doctor --migration lists before a cut."""
        ts = ts or time.time()
        day = time.strftime("%Y-%m-%d", time.gmtime(ts))
        try:
            self.db.execute(
                "INSERT INTO shim_use (name, caller, day, uses, last, instead) VALUES (?, ?, ?, 1, ?, ?) "
                "ON CONFLICT (name, caller, day) DO UPDATE SET uses = uses + 1, last = excluded.last, "
                "instead = COALESCE(excluded.instead, instead)",
                (name[:120], (caller or "")[:80], day, ts, (instead or None) and instead[:300]))
        except sqlite3.Error as error:  # a count is never worth failing the use it counts
            self.hub.warning(f"could not count a use of {name}: {error}")

    def _note_name(self, name: str, caller: str | None) -> str | None:
        """Counts ``name`` when it is a former command name, and answers what to say of it to the job (None for a
        current name, or one that is not known)."""
        if name in self.registry or name not in self.aliases:
            return None
        target = self.aliases[name]
        self.note_shim(name, caller, target)
        return f"{name} is the old name of {target}: use {target}"

    def _who(self, caller: str | None, parent: str | None, source: str = "api") -> str | None:
        """Who a use of an old name is counted against: the caller, else the job it comes from (that job's caller, or
        its command), else a schedule."""
        if caller:
            return caller
        row = self.db.one("SELECT caller, command FROM job WHERE id = ?", (parent,)) if parent else None
        if row is not None:
            return row["caller"] or f"{row['command']} {parent}"
        return source if source != "api" else None

    def shim_uses(self, days: int = SHIM_DAYS) -> list[dict]:
        """The old names used in the last ``days`` days, most used first: {name, uses, last_by, last_day, instead}."""
        since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
        found: dict[str, dict] = {}
        for row in self.db.query("SELECT name, caller, day, uses, last, instead FROM shim_use WHERE day >= ? "
                                 "ORDER BY last", (since,)):
            item = found.setdefault(row["name"], {"name": row["name"], "uses": 0, "instead": None})
            item["uses"] += row["uses"]
            item.update(last_by=row["caller"] or None, last_day=row["day"], last=iso(row["last"]))
            item["instead"] = row["instead"] or item["instead"]
        return sorted(found.values(), key=lambda i: (-i["uses"], i["name"]))

    def _unknown(self, name: str, via: str | None) -> str:
        """``unknown command 'ci.stats'. Did you mean ci.status? (wb ls ci lists the module)``: the closest names and
        former or older names (ci.store-verify for store.verify), listed or not (another command's plumbing is never
        offered), each said by its current name."""
        known = {n: n for n, e in self.registry.items() if not e.command.internal}
        known.update({alias: target for alias, target in self.aliases.items() if target in known})
        known.update({old: target for old, target in self.recorded.items() if target in known and old not in known})
        module, _, short = name.partition(".")
        close = []
        if module in self.modules:  # a known module: its own names first, so a shared prefix suggests nothing
            shorts = {k.partition(".")[2]: v for k, v in known.items() if k.partition(".")[0] == module}
            close = [shorts[m] for m in difflib.get_close_matches(short, list(shorts), n=3, cutoff=0.6)]
        if not close:
            close = [known[m] for m in difflib.get_close_matches(name, list(known), n=3, cutoff=0.6)]
        close = list(dict.fromkeys(close))
        if module not in self.modules:
            module = close[0].partition(".")[0] if close else ""
        hidden = bool(close) and not all(self.registry[c].command.shown for c in close)
        mcp = via == "mcp"
        if not module:
            listing = ("commands() lists every module" if mcp else "wb ls lists every command")
        elif mcp:
            listing = f'commands(module="{module}"{", all=true" if hidden else ""}) lists the module'
        else:
            listing = f"wb ls {'--all ' if hidden else ''}{module} lists the module"
        if close:
            names = close[0] if len(close) == 1 else f"{', '.join(close[:-1])} or {close[-1]}"
            return f"unknown command {name!r}. Did you mean {names}? ({listing})"
        return f"unknown command {name!r} ({listing})"

    def schema(self) -> dict:
        envelope = json.loads((REPO_ROOT / "schema" / "envelope.schema.json").read_text(encoding="utf-8")) \
            if (REPO_ROOT / "schema" / "envelope.schema.json").exists() else {}
        return {"$schema": "https://json-schema.org/draft/2020-12/schema", "api": "wb/v1", "version": __version__,
                "envelope": envelope,
                "commands": {name: {"params": e.command.describe()["params"], "result": e.command.describe()["result"],
                                    "spends": e.command.spends, "deterministic": e.command.deterministic,
                                    "summary": e.command.summary}
                             for name, e in sorted(self.registry.items())}}

    # ------------------------------------------------------------------------------------------
    # activities: host-side work the daemon knows by its heartbeat (no job, no envelope)
    def open_activity(self, body: dict) -> dict:
        """Registers an activity under the id its client made; a known id is a Conflict."""
        unknown = set(body) - {"id", "kind", "caller", "words", "cwd", "host", "pid", "pid_started", "state",
                               "quiet", "overlapped", "gpu", "note", "session", "output", "parent"}
        if unknown:
            raise BadRequest(f"unknown fields {sorted(unknown)}")
        activity = body.get("id")
        if not isinstance(activity, str) or not ACTIVITY_ID.match(activity):
            raise BadRequest("id is v_... (a verb) or p_... (a play), made by the client")
        kind = body.get("kind") or ACTIVITY_KINDS[activity[0]]
        if kind != ACTIVITY_KINDS[activity[0]]:
            raise BadRequest(f"an id {activity[:2]}... is a {ACTIVITY_KINDS[activity[0]]}, not a {kind}")
        state = body.get("state") or "running"
        if state not in ACTIVITY_LIVE:
            raise BadRequest(f"an activity starts {' or '.join(ACTIVITY_LIVE)}")
        words, overlapped = body.get("words"), body.get("overlapped")
        if words is not None and not (isinstance(words, list) and all(isinstance(w, str) for w in words)):
            raise BadRequest("words is the command line, a list of strings")
        if overlapped is not None and not (isinstance(overlapped, list) and all(isinstance(o, str) for o in overlapped)):
            raise BadRequest("overlapped is a list of ids")
        pid = body.get("pid")
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
            raise BadRequest("pid is an integer")
        for flag in ("quiet", "gpu"):
            if body.get(flag) is not None and not isinstance(body[flag], bool):
                raise BadRequest(f"{flag} is true or false")
        parent = self._claim_parent(body)
        text = self._activity_text(body)
        now = time.time()
        try:
            self.db.execute(
                "INSERT INTO activity (id, kind, caller, words, cwd, host, pid, pid_started, state, quiet, overlapped, "
                "gpu, note, session, output, started, beat) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (activity, kind, text.get("caller"), json.dumps(words) if words is not None else None, text.get("cwd"),
                 text.get("host"), pid, text.get("pid_started"), state, int(bool(body.get("quiet"))),
                 json.dumps(overlapped) if overlapped is not None else None, int(bool(body.get("gpu"))),
                 text.get("note"), text.get("session"), text.get("output"), now, now))
        except sqlite3.IntegrityError:
            raise Conflict(f"activity {activity} is known already") from None
        self._claim_changed(activity, parent)
        return self.activity(activity)

    def beat_activity(self, activity: str, body: dict) -> dict:
        """An activity says it is alive, and maybe its state (waiting or running) and a note; the answer is its row,
        so a waiting claim learns it was granted. ``quiet`` makes it a claim on a quiet machine from now on (or
        withdraws one), ``parent`` names the job it runs under. A lost one beats back to life, and its answer says
        ``revived``: a claim that was granted then holds again, and the jobs that started while it was lost are
        recorded as overlapping it. An ended one is a Conflict."""
        unknown = set(body) - {"state", "note", "quiet", "parent"}
        if unknown:
            raise BadRequest(f"unknown fields {sorted(unknown)}")
        state = body.get("state")
        if state is not None and state not in ACTIVITY_LIVE:
            raise BadRequest(f"a beat says {' or '.join(ACTIVITY_LIVE)}; an activity ends by POST .../end")
        if body.get("quiet") is not None and not isinstance(body["quiet"], bool):
            raise BadRequest("quiet is true or false")
        parent = self._claim_parent(body)
        with self.db.transaction() as connection:
            row = connection.execute("SELECT state, quiet, granted FROM activity WHERE id = ?",
                                     (activity,)).fetchone()
            if row is None:
                raise NotFound(f"unknown activity {activity}")
            if row["state"] not in (*ACTIVITY_LIVE, "lost"):
                raise Conflict(f"activity {activity} is {row['state']}; it beats no more")
            now_state = state or (row["state"] if row["state"] in ACTIVITY_LIVE else "running")
            sets, values = ["state = ?", "beat = ?"], [now_state, time.time()]
            if "note" in body:
                sets.append("note = ?")
                values.append(self._activity_text(body).get("note"))
            if row["state"] == "lost":
                sets.append("why = NULL")
            quiet = bool(row["quiet"]) if body.get("quiet") is None else body["quiet"]
            if quiet != bool(row["quiet"]):
                sets += ["quiet = ?", "granted = NULL"]  # a new claim waits for its grant; a withdrawn one holds none
                values.append(int(quiet))
            connection.execute(f"UPDATE activity SET {', '.join(sets)} WHERE id = ?", (*values, activity))
        revived = row["state"] == "lost"
        if revived and quiet and row["granted"] is not None and quiet == bool(row["quiet"]):
            self._overlap_revived(activity)
        if quiet != bool(row["quiet"]) or revived or "parent" in body:
            self._claim_changed(activity, parent if "parent" in body else self.claim_parents.get(activity))
        answer = self.activity(activity)
        if revived:
            answer["revived"] = True
        return answer

    def end_activity(self, activity: str, body: dict) -> dict:
        """An activity's end: its exit code, why, and ended (the default) or stopped. Ending one that ended already
        changes nothing, so a client may say it again."""
        unknown = set(body) - {"code", "why", "state"}
        if unknown:
            raise BadRequest(f"unknown fields {sorted(unknown)}")
        state = body.get("state") or "ended"
        if state not in ("ended", "stopped"):
            raise BadRequest("an activity ends ended or stopped")
        code = body.get("code")
        if code is not None and (isinstance(code, bool) or not isinstance(code, int)):
            raise BadRequest("code is an integer")
        why = body.get("why")
        if why is not None and not isinstance(why, str):
            raise BadRequest("why is a string")
        with self.db.transaction() as connection:
            row = connection.execute("SELECT state FROM activity WHERE id = ?", (activity,)).fetchone()
            if row is None:
                raise NotFound(f"unknown activity {activity}")
            if row["state"] in (*ACTIVITY_LIVE, "lost"):
                connection.execute("UPDATE activity SET state = ?, code = ?, why = ?, ended = ? WHERE id = ?",
                                   (state, code, (why or "")[:1024] or None, time.time(), activity))
        answer = self.activity(activity)
        with self.cond:
            self.claim_parents.pop(activity, None)
            self.claim_waiting.pop(activity, None)
            self.cond.notify_all()  # what its claim held back may start
        return answer

    def activity(self, activity: str) -> dict:
        row = self.db.one("SELECT * FROM activity WHERE id = ?", (activity,))
        if row is None:
            raise NotFound(f"unknown activity {activity}")
        return self._activity_answer(row)

    def _activity_answer(self, row) -> dict:
        """An activity as the API answers it; a live claim adds the job it runs under, and while it waits for its
        grant, what it waits for as the dispatcher's last pass found it: the jobs running here (``waiting_on``) and
        the claim that holds (``held_by``)."""
        item = _activity(row)
        if item["quiet"] and item["state"] in ACTIVITY_LIVE:
            with self.cond:
                parent = self.claim_parents.get(item["id"])
                waiting = self.claim_waiting.get(item["id"])
            if parent:
                item["parent"] = parent
            if item["granted"] is None and waiting is not None:
                item["waiting_on"], item["held_by"] = list(waiting["jobs"]), waiting["claim"]
        return item

    @staticmethod
    def _claim_parent(body: dict) -> str | None:
        parent = body.get("parent")
        if parent is not None and not (isinstance(parent, str) and JOB_ID.match(parent)):
            raise BadRequest("parent is the id of the job the activity runs under (j_...)")
        return parent

    def _claim_changed(self, activity: str, parent: str | None):
        """A claim was made, withdrawn or came back: the dispatcher looks again at once."""
        with self.cond:
            if parent:
                self.claim_parents[activity] = parent
            else:
                self.claim_parents.pop(activity, None)
            self.cond.notify_all()

    def _overlap_revived(self, activity: str):
        """A granted claim that was lost and beats again: every job that runs here now, and every other claim that
        holds, ran while it did not hold, so each is recorded as overlapping it."""
        from .scheduler import LOCAL_MACHINES
        parent = self.claim_parents.get(activity)
        exempt = {parent, *self._lineage(parent)} if parent else set()
        with self.cond:
            jobs = [r.job for r in self.running.values() if r.machine in LOCAL_MACHINES and r.job not in exempt]
        others = [r["id"] for r in self.db.query(
            "SELECT id FROM activity WHERE quiet = 1 AND granted IS NOT NULL AND state IN ('waiting', 'running') "
            "AND id != ?", (activity,))]
        self._record_overlap(activity, jobs + others)

    def list_activities(self, state: str | None = None, kind: str | None = None, caller: str | None = None,
                        limit: int = 100) -> list[dict]:
        """Activities, newest first, by state, kind and caller."""
        if state is not None and state not in ACTIVITY_STATES:
            raise BadRequest(f"state is one of {', '.join(ACTIVITY_STATES)}")
        if kind is not None and kind not in ACTIVITY_KINDS.values():
            raise BadRequest(f"kind is one of {', '.join(ACTIVITY_KINDS.values())}")
        where, values = [], []
        for column, value in (("state", state), ("kind", kind), ("caller", caller)):
            if value is not None:
                where.append(f"{column} = ?")
                values.append(value)
        sql = "SELECT * FROM activity" + (f" WHERE {' AND '.join(where)}" if where else "")
        rows = self.db.query(sql + " ORDER BY started DESC LIMIT ?", (*values, max(1, min(int(limit), 1000))))
        return [self._activity_answer(row) for row in rows]

    @staticmethod
    def _activity_text(body: dict) -> dict:
        out = {}
        for name, most in _ACTIVITY_TEXT.items():
            value = body.get(name)
            if value is None:
                continue
            if not isinstance(value, str):
                raise BadRequest(f"{name} is a string")
            out[name] = (_ascii_label(value) if name == "caller" else value)[:most] or None
        return out

    # ------------------------------------------------------------------------------------------
    # events
    def add_event(self, job: str, kind: str, data: dict, ts: float | None = None) -> int:
        with self.cond:
            seq = self.seq.get(job)
            if seq is None:
                row = self.db.one("SELECT MAX(seq) AS s FROM job_event WHERE job = ?", (job,))
                seq = (row["s"] or 0) if row else 0
            seq += 1
            self.seq[job] = seq
            self.db.execute("INSERT INTO job_event VALUES (?, ?, ?, ?, ?)",
                            (job, seq, ts or time.time(), kind, dumps(data)))
            self.cond.notify_all()
        return seq

    def events(self, job: str, after: int = 0) -> list[dict]:
        rows = self.db.query("SELECT seq, ts, kind, data FROM job_event WHERE job = ? AND seq > ? ORDER BY seq",
                             (job, after))
        return [{"id": r["seq"], "ts": iso(r["ts"]), "kind": r["kind"], "data": json.loads(r["data"])} for r in rows]

    def _set_state(self, job: str, state: str, **columns) -> bool:
        """Moves a job to ``state``; False, with nothing changed, when it has ended already (a cancel came first)."""
        sets = ", ".join(["state = ?"] + [f"{k} = ?" for k in columns])
        with self.cond, self.db.transaction():  # who reads that a job ended also finds the event that says so
            moved = self.db.execute(f"UPDATE job SET {sets} WHERE id = ? AND {LIVE}",
                                    (state, *columns.values(), job)).rowcount
            if not moved:
                return False
            if state in TERMINAL:
                self.sized.pop(job, None)
            self.cond.notify_all()
            self.add_event(job, "state", {"state": state})
        return True

    # ------------------------------------------------------------------------------------------
    # submission
    def submit(self, command: str, params: dict | None, *, out: str | None = None, fresh: bool = False,
               path_style: str = "posix", idempotency_key: str | None = None, source: str = "api",
               parent: str | None = None, caller: str | None = None, locks: list | None = None,
               verb: str | None = None, via: str | None = None) -> dict:
        """``verb`` is the wb verb the submit says it comes from (X-Wb-Verb) and ``via`` mcp an MCP client, for how
        a refusal names its fix."""
        if path_style != "posix":
            raise BadRequest(f"path_style {path_style!r}: this Workbench takes and gives POSIX paths only (path_style "
                             "posix); a Windows caller reaches it through a POSIX client")
        locks = submit_locks(locks)
        if idempotency_key:
            row = self.db.one("SELECT id FROM job WHERE idempotency_key = ?", (idempotency_key,))
            if row:
                return self.envelope(row["id"])
        said = self._note_name(command, self._who(caller, parent, source))
        entry = self.entry(command, via=via)
        command = entry.command.full  # a former name resolves to its command; the job records the current one
        params = params or {}
        if not isinstance(params, dict):
            raise BadRequest("params must be an object")
        job = new_id("j")
        now = time.time()
        machine = "container" if "container" in entry.command.runs_on else entry.command.runs_on[0]
        parent_row = self.db.one("SELECT id, command FROM job WHERE id = ?", (parent,)) if parent else None
        if parent_row is None:
            parent = None
        owner = entry.command.internal
        if owner and verb != owner and (parent_row is None or owner not in self.names_of(parent_row["command"])):
            # Another command's plumbing, asked for by neither its verb nor a job of its command: refused before it
            # is a job. A guard against a mistake: the verb is the client's word.
            use = owner if "." in owner else f"wb {owner}"
            raise BadRequest(f"{command} is plumbing of {use} and is not run directly; use {use}")
        try:
            self.db.execute(
                "INSERT INTO job (id, command, module, command_version, module_version, params, state, machine, "
                "out_dir, path_style, fresh, idempotency_key, source, submitted, parent, caller, locks) VALUES "
                "(?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job, command, entry.module.name, entry.command.version, entry.module.version, dumps(params),
                 machine, out, path_style, int(bool(fresh)), idempotency_key, "child" if parent else source, now,
                 parent, (caller or "")[:80] or None, json.dumps(locks) if locks else None))
        except sqlite3.IntegrityError:
            # Two submits with one key raced past the check above: the one that inserted first owns the key, and
            # this one answers with its job, as a later retry would.
            row = self.db.one("SELECT id FROM job WHERE idempotency_key = ?", (idempotency_key,)) \
                if idempotency_key else None
            if row is None:
                raise
            return self.envelope(row["id"])
        if said:
            self.add_event(job, "log", {"level": "WARNING", "msg": said})
            self.hub.warning(said, job=job, module=entry.module.name)
        reasons = []
        if not entry.activation.active:
            self._settle_open(job, "environment", f"{command} is not active", reasons=entry.activation.reasons)
            return self.envelope(job)
        try:
            checked = types.validate(entry.command.params, params)
        except types.ValueError_ as error:
            reasons.append(Reason("param", error.field, error.detail, f"see `wb help {command}`"))
            self._settle_open(job, "usage", f"invalid parameter {error.field}: {error.detail}", reasons=reasons)
            return self.envelope(job)
        try:
            self._translate(entry.command, checked, out)
        except PathError as error:
            self._settle_open(job, "usage", str(error), reasons=[Reason("path", "path", str(error), error.fix)])
            return self.envelope(job)
        self.db.execute("UPDATE job SET params_hash = ? WHERE id = ?",
                        ("sha256:" + hashlib.sha256(dumps(checked).encode()).hexdigest(), job))
        if entry.command.spends:
            if source == "schedule":
                self._settle_open(job, "usage", "a schedule may not run a command that spends")
                return self.envelope(job)
            with self.cond:
                self.quoting.add(job)
        if entry.command.resources.get("mem_from"):
            self._size(job, entry, checked)
        with self.cond:  # a cancel, or its parent's end, comes before this and stands, or after it and finds it queued
            if parent and self._job_row(parent)["state"] in TERMINAL:
                self._cancel_waiting(job, "cancelled: its parent had ended")
            if self._job_row(job)["state"] in TERMINAL:
                self.quoting.discard(job)
                self.sized.pop(job, None)
                return self.envelope(job)
            self._set_state(job, "queued")  # validated: from here the dispatcher may take it
            if entry.command.spends:
                self._start_quote(job, entry)
        return self.envelope(job)

    def call_inline(self, parent: str, command: str, params: dict | None) -> dict:
        """Runs an inline command for a running job, in that job's reservation: no job of its own, so it can never
        queue behind the jobs that wait for its caller. Returns {command, outcome, summary, data}."""
        row = self.db.one("SELECT state FROM job WHERE id = ?", (parent,))
        if row is None:
            raise NotFound(f"unknown job {parent}")
        if parent not in self.running:
            raise Conflict(f"{parent} is not running, so it cannot call a command inline")
        said = self._note_name(command, self._who(None, parent))
        entry = self.entry(command)
        if said:
            self.add_event(parent, "log", {"level": "WARNING", "msg": said})
        if not entry.command.inline:
            raise BadRequest(f"{entry.command.full} is not an inline command; submit it as a job")
        if not entry.activation.active:
            reasons = "; ".join(r.detail for r in entry.activation.reasons)
            return {"command": entry.command.full, "outcome": "environment", "summary": f"not active: {reasons}",
                    "data": {}}
        try:
            checked = types.validate(entry.command.params, params or {})
            translated, out = self._translate(entry.command, checked, None)
        except types.ValueError_ as error:
            return {"command": entry.command.full, "outcome": "usage",
                    "summary": f"invalid parameter {error.field}: {error.detail}", "data": {}}
        with self.cond:
            self.inline_calls += 1
            name = f"{parent}-inline-{self.inline_calls}"
        started = time.time()
        result = self._run_worker_sync(name, entry, translated, out, mode="run", handler=entry.command.handler,
                                       log_job=parent)
        self.add_event(parent, "log", {"level": "INFO" if result.get("outcome") == "ok" else "WARNING",
                                       "msg": f"called {entry.command.full} inline: {result.get('outcome')} in "
                                              f"{time.time() - started:.1f}s"})
        return {"command": entry.command.full, "outcome": result.get("outcome"), "summary": result.get("summary"),
                "data": result.get("data") or {}}

    def _translate(self, command: Command, checked: dict, out: str | None) -> tuple[dict, str | None]:
        translated = dict(checked)
        for name, spec in command.params.items():
            if spec["type"] in ("path.in", "path.out") and checked.get(name):
                resolved = self.paths.resolve(checked[name], need_write=spec["type"] == "path.out")
                translated[name] = resolved.container
            elif spec["type"] == "list" and spec.get("items") in ("path.in", {"type": "path.in"}) and checked.get(name):
                translated[name] = [self.paths.resolve(v).container for v in checked[name]]
        out_container = self.paths.resolve(out, need_write=True).container if out else None
        return translated, out_container

    def _then_release(self, target, *args):
        """The body of a short-lived thread that uses the database: closes the thread's connection as its last act."""
        try:
            target(*args)
        finally:
            self.db.release()

    # ------------------------------------------------------------------------------------------
    # quotes and approval
    def _start_quote(self, job: str, entry: Entry):
        with self.cond:
            self.quoting.add(job)
        thread = threading.Thread(target=self._then_release, args=(self._quote, job, entry), name=f"quote-{job}",
                                  daemon=True)
        thread.start()

    def _quote(self, job: str, entry: Entry):
        try:
            row = self.db.one("SELECT * FROM job WHERE id = ?", (job,))
            checked = types.validate(entry.command.params, json.loads(row["params"]))
            translated, out = self._translate(entry.command, checked, row["out_dir"])
            result = self._run_worker_sync(job, entry, translated, out, mode="quote", handler=entry.command.quote)
            if result.get("outcome") != "ok" or "quote" not in result:
                self._settle_open(job, result.get("outcome") if result.get("outcome") in CODES else "environment",
                                   result.get("summary") or "no quote could be made")
                return
            self._store_quote(job, entry, result["quote"])
        except Exception as error:  # noqa: BLE001
            self.hub.error(f"quote failed: {error}", job=job, module=entry.module.name)
            while True:  # as in _end: a job left queued without a quote would wait for ever
                try:
                    self._settle_open(job, "environment", f"quote failed: {error}")
                    break
                except (OSError, sqlite3.Error):
                    if self.stopping.wait(END_RETRY):
                        raise  # the next start quotes it again
        finally:
            with self.cond:
                self.quoting.discard(job)
                if self._job_row(job)["state"] in TERMINAL:
                    self._revoke(job)  # cancelled meanwhile: the quote's worker has no more to ask
                self.cond.notify_all()

    def _settle_open(self, job: str, outcome: str, summary: str, *, reasons=None):
        """Settles a job that has not run and cannot, unless it was cancelled meanwhile."""
        with self.cond:
            if self._job_row(job)["state"] not in TERMINAL:
                self._settle(job, outcome, summary, reasons=reasons)

    def _store_quote(self, job: str, entry: Entry, quote: dict, reason: str | None = None) -> bool:
        """Puts a quote to the person; False when the job was cancelled while the quote was made, which stands."""
        quote = dict(quote or {})
        ttl = self._quote_ttl(entry, quote)
        prompt = quote.pop("prompt", None)
        quote_id = new_id("q")
        now = time.time()
        quote.update(id=quote_id, expires_at=iso(now + ttl), currency=quote.get("currency", "USD"))
        if prompt is None:
            prompt = default_prompt(entry.command, quote)
        with self.cond:  # a cancel comes before all of this or after it
            running = self.running.get(job)
            if self._job_row(job)["state"] in TERMINAL or (running is not None and running.cancel_requested):
                return False
            # The approved one too, or a restart would take its yes for the new price.
            self.db.execute("UPDATE quote SET status = 'replaced' WHERE job = ? AND status IN ('open', 'approved')",
                            (job,))
            self.db.execute("INSERT INTO quote VALUES (?, ?, ?, ?, ?, 'open')",
                            (quote_id, job, now, now + ttl, dumps({"quote": quote, "prompt": prompt})))
            self.add_event(job, "quote", {"quote": quote, "reason": reason})
            self._set_state(job, "awaiting_approval")
        self.hub.info(f"awaiting approval: {prompt.get('question')}", job=job, module=entry.module.name)
        return True

    def _quote_ttl(self, entry: Entry, quote: dict) -> float:
        """How long a quote stays open. A plan (a command that declares quote_kind = "plan", whose quote costs
        nothing and is built again and compared when the job runs) waits [quotes] plan_ttl for the person's yes;
        anything with a price, or that does not say what it costs, keeps [quotes] ttl, since a price moves."""
        settings = self.settings.core["quotes"]
        cost = quote.get("max_cost")
        free = type(cost) in (int, float) and cost == 0 and not quote.get("dph")
        if entry.command.quote_kind == "plan" and free:
            return settings["plan_ttl"]
        return settings["ttl"]

    def approve(self, job: str, quote_id: str, via: str = "direct") -> dict:
        if via not in ("direct", "relayed"):
            raise BadRequest("via must be direct or relayed")
        with self.cond:  # a cancel comes before the yes or after it: a yes never brings a cancelled job back
            module = self._approve(job, quote_id, via)
        self.hub.info(f"approved quote {quote_id} ({via})", job=job, module=module)
        return self.envelope(job)

    def _approve(self, job: str, quote_id: str, via: str) -> str:
        """Records the yes and returns the job's module. Called with the lock held."""
        row = self._job_row(job)
        if row["state"] != "awaiting_approval":
            raise Conflict(f"job {job} is {row['state']}, not awaiting approval", self.envelope(job))
        quote = self.db.one("SELECT * FROM quote WHERE job = ? ORDER BY created DESC LIMIT 1", (job,))
        if quote is None or quote["id"] != quote_id or quote["status"] not in ("open", "expired"):
            raise Conflict(f"quote {quote_id} is not the job's current quote", self.envelope(job))
        if quote["status"] == "expired" or time.time() > quote["expires"]:  # _expiry_loop may have seen it first
            self.db.execute("UPDATE quote SET status = 'expired' WHERE id = ?", (quote_id,))
            entry = self.entry(row["command"])
            self._start_quote(job, entry)
            self._set_state(job, "queued")
            raise Conflict(f"quote {quote_id} expired; a new quote is being made", self.envelope(job))
        with self.db.transaction() as connection:  # all of it or none: half a yes would leave the job waiting for ever
            connection.execute("UPDATE quote SET status = 'approved' WHERE id = ?", (quote_id,))
            connection.execute("INSERT INTO approval VALUES (?, ?, ?, ?)", (job, quote_id, via, time.time()))
            self.add_event(job, "approval", {"quote": quote_id, "via": via})
            self._set_state(job, "queued")
        return row["module"]

    def approved_quote(self, job: str) -> dict | None:
        row = self.db.one("SELECT q.data FROM approval a JOIN quote q ON q.id = a.quote WHERE a.job = ? "
                          "AND q.status = 'approved' ORDER BY a.ts DESC LIMIT 1", (job,))
        return json.loads(row["data"])["quote"] if row else None

    # ------------------------------------------------------------------------------------------
    # cancel
    def cancel(self, job: str) -> dict:
        """Cancels a job at whatever point it is. One that is not dispatched ends here. A dispatched one is marked, and
        its worker is told: now when it has one, else as it gets one. A job that has ended, or whose result is being
        recorded, ends as it was to. Cancelling again tells the worker again (a host runner may not have answered) and
        leaves the first request's time, which the grace runs from."""
        with self.cond:  # the dispatcher starts a job under this lock too: it sees the cancel, or this sees the start
            if self._job_row(job)["state"] in TERMINAL:
                return self.envelope(job)
            running = self.running.get(job)
            first = running is not None and not running.cancel_requested
            if running is None:
                self._cancel_waiting(job, "cancelled before it ran")
            elif first:
                running.cancel_requested = time.time()
        if running is None:
            self._cancel_descendants(job, "its parent was cancelled")  # a job quoted again has run, and may have some
            return self.envelope(job)
        self._mark_cancel(job)  # for a restart before its worker exists (recover)
        if first:
            self.add_event(job, "log", {"level": "WARNING", "msg": "cancel requested"})
        self._pass_cancel(job, running)
        return self.envelope(job)

    def _cancel_waiting(self, job: str, summary: str):
        """Ends a job that is not running. Called with the lock held."""
        self.db.execute("UPDATE quote SET status = 'void' WHERE job = ? AND status = 'open'", (job,))
        self._revoke(job)
        self._set_state(job, "cancelled", settled=time.time(), summary=summary)

    def _mark_cancel(self, job: str):
        """Writes the file that tells a job's worker to stop (wb_core.worker), and a daemon that starts again that a
        job it finds waiting was cancelled. One that cannot be written stops no cancel: the watchdog kills the worker
        once its grace is over."""
        folder = self.state / "jobs" / job
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "cancel").write_text("cancel", encoding="ascii")
        except OSError as error:
            self.hub.warning(f"the cancel could not be written for the worker: {error}", job=job)

    def _pass_cancel(self, job: str, running: Running):
        """Tells a job's worker, or its host run, that the job is cancelled. A job is `running` a moment before it has
        either: whoever starts one calls this too when a cancel came first, or the worker would never hear of it. A
        host that did not take it is asked again (_execute_host)."""
        if running.process is not None and running.process.poll() is None:
            self._mark_cancel(job)
        elif running.host_run and self.host:
            try:
                self.host.cancel(running.host_run)
                running.cancel_passed = True
            except Exception as error:  # noqa: BLE001
                self.hub.warning(f"host cancel failed: {error}", job=job)

    # ------------------------------------------------------------------------------------------
    # waiting
    def wait(self, job: str, timeout: float) -> dict:
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cond:
            while True:
                row = self.db.one("SELECT state FROM job WHERE id = ?", (job,))
                if row is None:
                    raise NotFound(f"unknown job {job}")
                if row["state"] in WAKE_STATES and job not in self.quoting:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(min(remaining, 1.0))
        return self.envelope(job)

    def wait_events(self, job: str, after: int, timeout: float) -> list[dict]:
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                events = self.events(job, after)
                if events:
                    return events
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self.cond.wait(min(remaining, 1.0))

    # ------------------------------------------------------------------------------------------
    # scheduling
    def start(self):
        self.recover()
        self.run_startup_hooks()
        for target, name in ((self._dispatch_loop, "dispatch"), (self._schedule_loop, "schedules"),
                             (self._expiry_loop, "quotes")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self.threads.append(thread)

    def stop(self, timeout: float = 10):
        self.stopping.set()
        with self.cond:
            self.cond.notify_all()
            running = list(self.running.values())
        for item in running:
            self.cancel(item.job)
        end = time.time() + timeout
        for item in running:
            if item.thread:
                item.thread.join(max(0.1, end - time.time()))

    def _descendants(self, job: str) -> list[str]:
        out, frontier = [], [job]
        while frontier and len(out) < 10000:
            marks = ",".join("?" * len(frontier))
            frontier = [r["id"] for r in self.db.query(f"SELECT id FROM job WHERE parent IN ({marks})", frontier)]
            out.extend(frontier)
        return out

    def _cancel_descendants(self, job: str, why: str):
        """A job that ends takes every job it started with it: a child left queued or running would hold the
        machine for nobody. One that cannot be cancelled keeps neither the others nor the job from ending."""
        for child in self._descendants(job):
            try:
                row = self.db.one("SELECT state FROM job WHERE id = ?", (child,))
                if row and row["state"] not in TERMINAL:
                    self.add_event(child, "log", {"level": "WARNING", "msg": f"cancelled: {why} ({job})"})
                    self.cancel(child)
            except Exception as error:  # noqa: BLE001
                self.hub.error(f"could not be cancelled: {error}", job=child)

    def recover(self):
        """D10: jobs left running by a stopped daemon are interrupted; their workers are killed. A queued job whose
        parent is no longer running is cancelled, since nothing waits for it."""
        left = []  # (job, host run): asked to end once the daemon is up, so a runner that does not answer delays nothing
        for row in self.db.query("SELECT id, worker_pid, worker_mark, module FROM job WHERE state = 'running'"):
            # A PID names a process only while that process lives: after a restart (a new container is a new PID
            # space, and Windows hands PIDs out again within seconds) the number may be anyone's. The worker is
            # killed only when the process at that PID is still the one that started for this job.
            pid, mark = row["worker_pid"], row["worker_mark"]
            if mark and mark.startswith("host:"):
                left.append((row["id"], mark[len("host:"):]))
            elif pid and mark and process_mark(pid) == mark:
                _kill_pid(pid)
            self.db.execute("UPDATE job SET state = 'interrupted', settled = ?, summary = ? WHERE id = ?",
                            (time.time(), "interrupted by a Workbench restart", row["id"]))
            self.add_event(row["id"], "state", {"state": "interrupted"})
            self.hub.warning("interrupted by a restart", job=row["id"], module=row["module"])
        for row in self.db.query("SELECT id, module FROM job WHERE state = 'new'"):
            # Its submit was cut short, so its client has no answer. The key is free again: the client's retry is a
            # new job, not this one.
            self.db.execute("UPDATE job SET state = 'interrupted', settled = ?, summary = ?, idempotency_key = NULL "
                            "WHERE id = ?", (time.time(), "interrupted by a Workbench restart as it was submitted",
                                             row["id"]))
            self.add_event(row["id"], "state", {"state": "interrupted"})
            self.hub.warning("interrupted by a restart as it was submitted", job=row["id"], module=row["module"])
        while orphans := self.db.query("SELECT c.id FROM job c JOIN job p ON p.id = c.parent "
                                       "WHERE c.state NOT IN ('settled', 'cancelled', 'interrupted') "
                                       "AND p.state IN ('settled', 'cancelled', 'interrupted')"):
            for row in orphans:  # and then theirs
                with self.cond:
                    self._cancel_waiting(row["id"], "cancelled: its parent had ended")
        for row in self.db.query("SELECT id FROM job WHERE state IN ('queued', 'awaiting_approval')"):
            if (self.state / "jobs" / row["id"] / "cancel").exists():  # before it ran, or as it was quoted again
                self.cancel(row["id"])
        if left:
            self.cancelling = threading.Thread(target=lambda: [self._cancel_host_run(*item) for item in left],
                                               name="host runs left", daemon=True)
            self.cancelling.start()
        # A yes recorded without its job's new state, by a daemon that stopped between the two (an older one: _approve
        # records both at once now).
        for row in self.db.query("SELECT j.id FROM job j JOIN quote q ON q.job = j.id WHERE j.state = "
                                 "'awaiting_approval' AND q.status = 'approved' AND q.created = "
                                 "(SELECT MAX(created) FROM quote WHERE job = j.id)"):
            self._set_state(row["id"], "queued")
        # A queued job that spends and has no yes was being quoted: its first quote, or a new one.
        for row in self.db.query("SELECT j.id, j.command FROM job j WHERE j.state = 'queued' AND j.id NOT IN "
                                 "(SELECT a.job FROM approval a JOIN quote q ON q.id = a.quote "
                                 "WHERE q.status = 'approved')"):
            entry = self.lookup(row["command"])
            if not entry or not entry.command.spends:
                continue
            if entry.activation.active:
                self._start_quote(row["id"], entry)
            else:  # parked since, say: as a submit of it would end
                self._settle_open(row["id"], "environment", f"{row['command']} is not active",
                                  reasons=entry.activation.reasons)

    def _cancel_host_run(self, job: str, run: str):
        """Asks the host runner to end a run whose job a restart interrupted. A runner that restarted too has ended
        it already; one that cannot be reached ends it itself once nobody follows it ([runner] abandon_after)."""
        if self.host is None:
            return
        try:
            self.host.cancel(run, timeout=5)
            self.hub.warning(f"its host run {run} was cancelled", job=job)
        except Exception as error:  # noqa: BLE001 - recovery goes on; the runner's own watch is the backstop
            self.hub.info(f"its host run {run} was not cancelled here ({error}); the runner ends it itself", job=job)

    def run_startup_hooks(self):
        """Module startup hooks run before any new work, e.g. destroying rentals no running job holds. A parked module's
        does not: the machine runs nothing of it."""
        for module in self.modules.values():
            if not module.startup or module.name in self.settings.parked:
                continue
            fake = Entry(module, Command(module=module.name, name="startup", summary="", handler=module.startup,
                                         version=module.version), None)
            job = f"startup-{module.name}"
            try:
                result = self._run_worker_sync(job, fake, {}, None, mode="startup", handler=module.startup,
                                               record=False)
                level = "INFO" if result.get("outcome") == "ok" else "ERROR"
                self.hub.emit(level, f"startup hook: {result.get('summary') or result.get('outcome')}",
                              module=module.name)
                self.hooks[module.name] = {"outcome": result.get("outcome"), "summary": result.get("summary"),
                                           "at": iso(time.time())}
            except Exception as error:  # noqa: BLE001
                self.hub.error(f"startup hook failed: {error}", module=module.name)
                self.hooks[module.name] = {"outcome": "environment", "summary": str(error), "at": iso(time.time())}

    def _schedule_loop(self):
        due: dict[str, float] = {}
        parked_told: set[str] = set()  # schedules passed over for a parked module, said once each
        for name, schedule in self.settings.schedules.items():
            if schedule["enabled"]:
                due[name] = time.time() + 5
        while not self.stopping.wait(2):
            self._guarded("schedules", self._schedule_pass, due, parked_told)

    def _schedule_pass(self, due: dict[str, float], parked_told: set[str]):
        for name, schedule in self.settings.schedules.items():
            if not schedule["enabled"] or time.time() < due.get(name, 0):
                continue
            due[name] = time.time() + schedule["every"]
            command = schedule["command"]
            entry = self.lookup(command)
            if entry is not None and entry.module.name in self.settings.parked:
                # A shared schedule (a market poller, a gate runner) for a module this machine parks: not this
                # machine's to run, which is no error.
                if name not in parked_told:
                    parked_told.add(name)
                    self.hub.info(f"schedule {name}: {command}'s module {entry.module.name} is parked here; "
                                  "not run")
                continue
            if entry is None or entry.command.spends or not entry.command.schedulable:
                self.hub.error(f"schedule {name}: {command} cannot be scheduled")
                continue
            names = self.names_of(command)  # a row queued before a rename keeps its old name
            busy = self.db.one(f"SELECT id FROM job WHERE command IN ({','.join('?' * len(names))}) AND "
                               "source = 'schedule' AND state IN ('queued', 'running')", names)
            if busy:
                continue  # one at a time
            envelope = self.submit(command, schedule["params"], source="schedule")
            self.hub.info(f"schedule {name}: submitted {command}", job=envelope["job"])

    def _expiry_loop(self):
        while not self.stopping.wait(5):
            self._guarded("quotes", self._expiry_pass)

    def _expiry_pass(self):
        now = time.time()
        self.expire_activities(now)
        for row in self.db.query("SELECT q.id, q.job FROM quote q JOIN job j ON j.id = q.job "
                                 "WHERE q.status = 'open' AND q.expires < ? AND j.state = 'awaiting_approval'",
                                 (now,)):
            with self.cond:  # a yes may have come since the query
                if self.db.one("SELECT 1 FROM quote WHERE id = ? AND status = 'open'", (row["id"],)) is None:
                    continue
                self.db.execute("UPDATE quote SET status = 'expired' WHERE id = ?", (row["id"],))
            self.add_event(row["job"], "log", {"level": "INFO", "msg": f"quote {row['id']} expired"})

    # ------------------------------------------------------------------------------------------
    # running one job
    def _spec(self, job: str, entry: Entry, params: dict, out: str | None, mode: str, handler: str,
              quote: dict | None, path_style: str = "posix") -> dict:
        work = self.state / "jobs" / job
        module = entry.module
        sys_path = list(dict.fromkeys(str(m.directory.parent) for m in [module, *self.modules.values()]
                                      if (m.directory.parent / m.package).exists()))
        from wb.platform import code_roots
        sys_path += [root for root in code_roots(REPO_ROOT) if root not in sys_path]
        secrets = {}
        for name in self.settings.secrets:
            path = self.settings.secret_path(name)
            if path:
                secrets[name] = str(path)
        return {"job": job, "command": entry.command.full, "module": module.name, "handler": handler, "mode": mode,
                "params": params, "work": str(work / "work"), "out": out or str(work / "out"),
                "module_config": self.settings.modules.get(module.name, {}), "secrets": secrets,
                "jdks": self.checker.jdks, "quote": quote, "machine": "container", "path_style": path_style,
                "roots": [r.__dict__ for r in self.settings.roots], "sys_path": sys_path,
                "reservation": dict(zip(("cpu", "mem_gb"), self._resources(entry.command, "container", params,
                                                                           job)[:2])),
                "env": {"WB_URL": f"http://127.0.0.1:{self.settings.core['api']['port']}",
                        "WB_INSTALL_ID": self.install_id,
                        "WB_TOKEN": self.job_token(job), "WB_JOB": job, "WB_STATE_DIR": str(self.state)}}

    def job_token(self, job: str) -> str:
        """The token a job's worker calls the API with. An inline call's worker acts for the job that called it."""
        owner = job.split("-inline-")[0]
        token = pysecrets.token_urlsafe(32)
        with self.cond:
            self.job_tokens[hashlib.sha256(token.encode()).hexdigest()] = owner
        return token

    def token_job(self, token: str) -> str | None:
        """The job a token belongs to, or None when it is no job's."""
        with self.cond:
            return self.job_tokens.get(hashlib.sha256(token.encode()).hexdigest())

    def _revoke(self, job: str):
        with self.cond:
            for digest in [d for d, owner in self.job_tokens.items() if owner == job]:
                del self.job_tokens[digest]

    def _spawn(self, spec: dict) -> subprocess.Popen:
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPATH"] = os.pathsep.join(spec["sys_path"] + [env.get("PYTHONPATH", "")]).strip(os.pathsep)
        folder = Path(spec["work"]).parent
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cancel").unlink(missing_ok=True)
        process = subprocess.Popen([self.python, "-m", "wb_core.worker"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                   errors="replace", env=env, cwd=str(folder))
        process.stdin.write(json.dumps(spec) + "\n")
        process.stdin.flush()
        process.stdin.close()  # the worker never reads stdin again; cancelling uses the cancel file
        return process

    def _run_worker_sync(self, job: str, entry: Entry, params: dict, out: str | None, *, mode: str,
                         handler: str, record: bool = True, log_job: str | None = None) -> dict:
        Path(self.state / "jobs" / job).mkdir(parents=True, exist_ok=True)
        process = self._spawn(self._spec(job, entry, params, out, mode, handler, None))
        result: dict = {}
        stderr = threading.Thread(target=self._pump_stderr, args=(process, log_job or job, entry.module.name),
                                  daemon=True)
        stderr.start()
        for line in process.stdout:
            event = _parse(line)
            if event is None:
                continue
            kind = event.get("kind")
            if kind == "log":
                self.hub.emit(event.get("level", "INFO"), event.get("msg", ""), module=entry.module.name,
                              job=(log_job or job) if record else None)
            elif kind == "quote":
                result["quote"] = event.get("quote")
            elif kind == "done":
                result.update(outcome=event.get("outcome"), summary=event.get("summary"), data=event.get("data"))
        _reap(process, stderr, 2)
        if "outcome" not in result:
            result.update(outcome="environment", summary=f"worker exited {process.returncode} without a result")
        return result

    def _pump_stderr(self, process, job, module):
        for line in process.stderr:
            line = line.rstrip("\n")
            if line:
                self.hub.emit("DEBUG", line, module=module, job=job if not job.startswith("startup-") else None)

    def _run_job(self, job: str, entry: Entry, running: Running):
        command = entry.command
        collected = Collected()
        outcome, summary, data, reasons = "environment", None, {}, []
        requoted = False
        try:
            row = self._job_row(job)
            params = types.validate(command.params, json.loads(row["params"]))
            translated, out = self._translate(command, params, row["out_dir"])
            problems = self.checker.volatile(entry.module, command)
            if problems:
                outcome, summary, reasons = "environment", problems[0].detail, problems
                return
            inputs = self._inputs(command, params, translated, job, running)
            with self.cond:
                self._wait_reason(job, None)  # what a long digest said of itself
            if running.cancel_requested:
                raise Cancelled("cancelled while its inputs were digested")
            cache_key = self._cache_key(command, params, inputs) if command.deterministic else None
            if cache_key:
                self.db.execute("UPDATE job SET cache_key = ? WHERE id = ?", (cache_key, job))
                if not row["fresh"] and self._serve_cache(job, cache_key, out):
                    outcome = None  # settled by the cache
                    return
            self.db.execute("UPDATE job SET inputs = ? WHERE id = ?", (dumps(inputs), job))
            self._set_state(job, "running", started=time.time())
            self.hub.info(f"running {command.full}", job=job, module=entry.module.name)
            quote = self.approved_quote(job) if command.spends else None
            if running.machine == "host":
                result = self._execute_host(job, entry, params, out, quote, row["path_style"], running, collected)
            else:
                result = self._execute_local(job, entry, translated, out, quote, row["path_style"], running,
                                             collected)
            if result.get("requote"):
                requoted = self._store_quote(job, entry, result["requote"], reason=result.get("reason"))
                outcome, summary = (None, None) if requoted else ("cancelled", "cancelled")
                return
            outcome = result.get("outcome", "environment")
            summary = result.get("summary")
            data = result.get("data") or {}
            reasons = list(result.get("reasons") or [])
            if outcome == "ok" and command.result:
                try:
                    types.validate({k: dict(v, optional=True) if "default" not in v else v
                                    for k, v in command.result.items()},
                                   {k: v for k, v in data.items() if k in command.result})
                except types.ValueError_ as error:
                    outcome, summary = "environment", f"handler result does not match its schema: {error}"
        except ParamError as error:
            outcome, summary = "usage", str(error)
        except Cancelled as cancelled:  # no worker was started, or it ended without a result
            outcome, summary = "cancelled", str(cancelled) or "cancelled while its inputs were digested"
        except Exception as error:  # noqa: BLE001
            self.hub.error(f"job failed in the core: {error}", job=job, module=entry.module.name)
            outcome, summary = "environment", f"{type(error).__name__}: {error}"
        finally:
            late = False
            try:
                if not requoted:
                    self._cancel_descendants(job, "its parent ended")  # before the parent's reservation is released
                    if outcome is not None:  # while it is in `running`: the dispatcher starts a queued job that is not
                        self._end(job, outcome, summary, data, collected, reasons)
            finally:
                with self.cond:
                    self.running.pop(job, None)
                    self.sized.pop(job, None)
                    self.waiting.pop(job, None)
                    self.cond.notify_all()
                    late = requoted and running.cancel_requested  # it came after the new quote was put to the person
                    if late:
                        self._cancel_waiting(job, "cancelled")
            if late or not requoted:
                self._cancel_descendants(job, "its parent ended")  # one submitted since the first look

    def _end(self, job: str, outcome: str, summary: str | None, data: dict, collected: Collected, reasons: list):
        """Settles a job that ran. One whose result cannot be stored (an artifact that is gone) still ends: a job left
        as it was would run for ever, or run again. While nothing at all can be stored (a full disk), it is tried
        again until it can."""
        if self._job_row(job)["state"] in TERMINAL:
            return  # the cache settled it, and what failed came after
        state = "cancelled" if outcome == "cancelled" else "settled"
        try:
            self._finish(job, state, None if state == "cancelled" else outcome,
                         summary or ("cancelled" if state == "cancelled" else None), data, collected, reasons)
            return
        except Exception as error:  # noqa: BLE001
            failed = f"{type(error).__name__}: {error}"
            self.hub.error(f"its result could not be stored: {error}", job=job)
        said = f"{outcome}: {summary}" if summary else outcome
        while True:
            try:
                if self._job_row(job)["state"] in TERMINAL:
                    return  # what failed came after it had settled
                self._finish(job, state, None if state == "cancelled" else "environment",
                             f"its result could not be stored ({failed}); it ended {said}",
                             data, replace(collected, artifacts=[]), reasons)
                return
            except (OSError, sqlite3.Error):
                if self.stopping.wait(END_RETRY):
                    raise  # the next start finds it interrupted

    def _execute_local(self, job, entry, params, out, quote, path_style, running: Running, collected) -> dict:
        spec = self._spec(job, entry, params, out, "run", entry.command.handler, quote, path_style)
        if running.cancel_requested:
            raise Cancelled("cancelled before its worker started")
        process = self._spawn(spec)
        running.process = process
        stderr = threading.Thread(target=self._pump_stderr, args=(process, job, entry.module.name), daemon=True)
        stderr.start()
        watchdog = threading.Thread(target=self._then_release, args=(self._watchdog, job, entry.command, running),
                                    daemon=True)
        watchdog.start()
        result: dict = {}
        try:
            self.db.execute("UPDATE job SET worker_pid = ?, worker_mark = ? WHERE id = ?",
                            (process.pid, process_mark(process.pid), job))
            if running.cancel_requested:  # it came while the worker started
                self._pass_cancel(job, running)
            for line in process.stdout:
                event = _parse(line)
                if event is not None:
                    self._absorb(job, entry, event, collected, result)
        except Exception:  # what it says cannot be taken in: it is stopped before what it holds is given to another
            running.cancel_requested = running.cancel_requested or time.time()
            self._mark_cancel(job)
            for _ in process.stdout:  # a full pipe would keep it from ending
                pass
            _reap(process, stderr, 5)
            raise
        _reap(process, stderr, 5)
        if not result:
            result = {"outcome": "environment", "summary": f"worker exited {process.returncode} without a result"}
        # Stopped by the cancel, unless its handler had ended first and only its clean-up was cut short.
        if running.cancel_requested and process.returncode != 0 \
                and result.get("outcome") not in ("cancelled", "ok", "finding"):
            result = {"outcome": "cancelled", "summary": "cancelled"}
        return result

    def _watchdog(self, job: str, command: Command, running: Running):
        started = time.time()
        while running.process and running.process.poll() is None:
            time.sleep(1)
            if command.timeout and time.time() - started > command.timeout and not running.cancel_requested:
                self.hub.warning(f"timeout after {command.timeout:.0f} s; cancelling", job=job)
                try:
                    self.cancel(job)
                except Exception as error:  # noqa: BLE001 - it is requested all the same, and the grace runs
                    self.hub.warning(f"the cancel could not be recorded: {error}", job=job)
            if running.cancel_requested and time.time() - running.cancel_requested > command.cancel_grace:
                _kill_tree(running.process)  # first: the log may be what fails
                self.hub.warning("cancel grace over; the worker was killed", job=job)
                return

    def _execute_host(self, job, entry, params, out, quote, path_style, running: Running, collected) -> dict:
        if self.host is None:
            return {"outcome": "environment", "summary": "no host runner is configured"}
        host_params = dict(params)
        for name, spec in entry.command.params.items():
            if spec["type"] in ("path.in", "path.out") and host_params.get(name):
                host_params[name] = self.paths.to_host(self.paths.resolve(host_params[name]).container)
        host_out = self.paths.to_host(out) if out else None
        if running.cancel_requested:
            raise Cancelled("cancelled before its worker started")

        def lost(summary: str) -> dict:
            """The run's end is not known. One that was to be cancelled is cancelled all the same."""
            if running.cancel_requested:
                return {"outcome": "cancelled", "summary": f"cancelled; {summary}"}
            return {"outcome": "environment", "summary": summary}
        try:
            run_id = self.host.start(entry.command.full,
                                     {"job": job, "params": host_params, "out": host_out,
                                      "module_config": self.settings.modules.get(entry.module.name, {}),
                                      "quote": quote})
        except Exception as error:
            if running.cancel_requested:
                return lost(f"the host run did not start: {error}")
            raise
        running.host_run = run_id
        self.db.execute("UPDATE job SET worker_mark = ? WHERE id = ?", (f"host:{run_id}", job))  # for a restart
        result: dict = {}
        after = 0
        last_contact = time.time()
        timeout = self.settings.core["host"]["heartbeat_timeout"]
        while True:
            if running.cancel_requested and not running.cancel_passed:  # it came as the run started, or did not arrive
                self._pass_cancel(job, running)
            try:
                batch = self.host.events(run_id, after, wait=20)
                last_contact = time.time()
            except Exception as error:  # noqa: BLE001
                if time.time() - last_contact > timeout:
                    return lost(f"host lost: {error}")
                time.sleep(2)
                continue
            for event in batch.get("events", []):
                after = max(after, event.get("seq", after))
                try:
                    self._absorb(job, entry, event, collected, result)
                except Exception:
                    running.cancel_requested = running.cancel_requested or time.time()
                    self._pass_cancel(job, running)
                    raise
            if batch.get("finished") and result:
                return result
            if batch.get("finished"):
                return lost("host run ended without a result")
            if time.time() - batch.get("heartbeat", time.time()) > timeout:
                return lost("host lost: no heartbeat")

    def _absorb(self, job: str, entry: Entry, event: dict, collected: Collected, result: dict):
        kind = event.get("kind")
        ts = event.get("ts") or time.time()
        module = entry.module.name
        if kind == "log":
            level = event.get("level", "INFO")
            self.hub.emit(level, event.get("msg", ""), module=module, job=job, **(event.get("fields") or {}))
            if level != "DEBUG":
                self.add_event(job, "log", {"level": level, "msg": REDACT(event.get("msg", ""))}, ts)
        elif kind == "progress":
            phase = event.get("phase")
            if collected.last_phase and collected.last_phase[0] != phase:
                previous, began = collected.last_phase
                collected.phases[previous] = round(collected.phases.get(previous, 0) + ts - began, 3)
            if not collected.last_phase or collected.last_phase[0] != phase:
                collected.last_phase = (phase, ts)
            self.add_event(job, "progress", {k: event.get(k) for k in ("phase", "fraction", "msg")}, ts)
            if event.get("msg"):
                self.hub.info(f"{phase}: {event['msg']}", module=module, job=job)
        elif kind == "measurement":
            item = {k: event.get(k) for k in ("name", "value", "unit", "labels")}
            collected.measurements.append(item)
            self.add_event(job, "measurement", item, ts)
        elif kind == "artifact":
            item = {k: event.get(k) for k in ("name", "path", "sha256", "bytes", "media_type", "files")}
            collected.artifacts.append(item)
            self.add_event(job, "artifact", {k: item[k] for k in ("name", "sha256", "bytes")}, ts)
        elif kind == "finding":
            collected.findings.append(event.get("summary"))
            self.add_event(job, "finding", {"summary": event.get("summary")}, ts)
        elif kind == "cost":
            collected.cost = {k: v for k, v in event.items() if k not in ("kind", "ts")}
            self.add_event(job, "cost", collected.cost, ts)
        elif kind == "machine":
            collected.machine.update({k: v for k, v in event.items() if k not in ("kind", "ts")})
        elif kind == "toolchain":
            collected.toolchain.update({k: v for k, v in event.items() if k not in ("kind", "ts")})
        elif kind == "child":
            collected.children.append(event.get("job"))
            self.add_event(job, "child", {"job": event.get("job"), "command": event.get("command")}, ts)
        elif kind == "shim":
            # A module's old parameter or key, used by this job (ctx.shim): counted against the job's caller.
            row = self.db.one("SELECT caller, parent FROM job WHERE id = ?", (job,))
            self.note_shim(str(event.get("name") or "?"), self._who(row["caller"] if row else None,
                                                                    row["parent"] if row else None, "job"),
                           event.get("instead"), ts=ts)
        elif kind == "requote":
            result.update(requote=event.get("quote"), reason=event.get("reason"))
        elif kind == "done":
            if collected.last_phase:
                phase, began = collected.last_phase
                collected.phases[phase] = round(collected.phases.get(phase, 0) + ts - began, 3)
                collected.last_phase = None
            result.update(outcome=event.get("outcome"), summary=event.get("summary"), data=event.get("data"),
                          reasons=event.get("reasons") or [])

    # ------------------------------------------------------------------------------------------
    # inputs, cache, artifacts
    def _inputs(self, command: Command, params: dict, translated: dict, job: str | None = None,
                running: Running | None = None) -> list[dict]:
        inputs = []
        for name, spec in command.params.items():
            if spec["type"] == "path.in" and translated.get(name):
                inputs.append(self._input(name, spec, params[name], Path(translated[name]), job, running))
            elif spec["type"] == "list" and spec.get("items") in ("path.in", {"type": "path.in"}) \
                    and translated.get(name):
                # Each path of a list is an input too: a cached result must not outlive a change to any of them.
                for index, (host, container) in enumerate(zip(params[name], translated[name])):
                    inputs.append(dict(self._input(name, {}, host, Path(container), job, running), index=index))
        return inputs

    def _digest_watch(self, name: str, host_path: str, job: str | None, running: Running | None):
        """What follows one input's content digest (sha256_tree's watch), so that a digest can never hold a job
        unseen: it stops for a cancel, refuses an input past [core.inputs] max_files or max_gb once that much is
        listed (before a byte of it is read), and says how far it is as the job's wait reason once it has taken
        longer than [core.inputs] notice."""
        limits = self.settings.core["inputs"]
        max_files, max_bytes, notice = limits["max_files"], int(limits["max_gb"] * (1 << 30)), limits["notice"]
        began, said = time.time(), [0.0, None]  # when it last said how far it is, and in which stage

        def gib(count: int) -> str:
            return f"{count / (1 << 30):.1f} GiB" if count >= 1 << 30 else f"{count / (1 << 20):.1f} MiB"

        def watch(stage: str, files: int, size: int, read: int):
            if running is not None and running.cancel_requested:
                raise Cancelled()
            if files > max_files or size > max_bytes:
                raise ParamError(
                    f"input {name} is too large to digest: {host_path} holds more than "
                    f"{max_files:,} files or {gib(max_bytes)} ({files:,} files and {gib(size)} were listed before "
                    "it was refused; nothing was read). A job is tied to the content of its inputs, so each is "
                    "read whole: name the folder the command needs, not one above it. A checkout is read through "
                    f"git when the command's manifest says digest = \"git\" for {name}; if this is one, that "
                    "line is missing. The limits are [core.inputs] max_files and max_gb.")
            now, reading = time.time(), stage == "reading"
            if job is None or now - began < notice or (now - said[0] < DIGEST_SAID_EVERY and said[1] == reading):
                return  # once per interval, and at once when the reading begins
            said[:] = [now, reading]
            done = f"read {gib(read)} of {gib(size)} in {files:,} files" if reading \
                else f"listed {files:,} files, {gib(size)}, so far"
            with self.cond:
                self._wait_reason(job, f"digesting input {name} ({host_path}): {done}; wb cancel {job} stops it")
        return watch

    def _input(self, name: str, spec: dict, host_path: str, path: Path, job: str | None = None,
               running: Running | None = None) -> dict:
        if not path.exists():  # the request names a file that is not there: outcome usage, as a handler's would be
            raise ParamError(f"input {name} does not exist: {host_path}")
        if spec.get("digest") == "git":
            # A checkout's files, build output and caches included, can take hours to hash through a mount;
            # the command reads it through git and reports the commit or tree it read.
            return {"name": name, "host_path": host_path, "head": _git_head(path)}
        if spec.get("digest") == "none":
            # The command inventories the folder itself and records what it read (its own manifest).
            return {"name": name, "host_path": host_path, "digest": "none"}
        if len(self._digests) > 500_000:  # a bound, not an eviction policy: rebuilt as jobs read files
            self._digests.clear()
        digest, count = sha256_tree(path, self._digests, self._digest_watch(name, host_path, job, running))
        return {"name": name, "host_path": host_path, "sha256": digest, "files": count}

    def _cache_key(self, command: Command, params: dict, inputs: list[dict]) -> str:
        hashed = dict(params)
        lists: dict[str, list[str]] = {}
        for item in inputs:  # a deterministic command's inputs are hashed by content (manifest.py)
            if "index" in item:  # a list of paths: its digests, in order, wherever the files are
                lists.setdefault(item["name"], []).append("sha256:" + item["sha256"])
            else:
                hashed[item["name"]] = "sha256:" + item["sha256"]
        hashed.update(lists)
        # The module's config reaches the handler as ctx.config, so a result depends on it as on its params.
        # The toolchain too: the image digest names it only inside a built image, and a checkout's daemon, a host
        # JDK or a tool on PATH is in none (wb_core.fingerprint).
        from .fingerprint import toolchain
        from .requirements import merged_requires
        requires = merged_requires(self.modules[command.module], command) if command.module in self.modules else {}
        material = {"command": command.full, "version": command.version, "params": hashed,
                    "config": self.settings.modules.get(command.module, {}),
                    "image": self.image_digest, "python": platform.python_version(),
                    "toolchain": toolchain(requires, self.checker.jdks, self.python)}
        return "sha256:" + hashlib.sha256(dumps(material).encode()).hexdigest()

    def _serve_cache(self, job: str, key: str, out: str | None) -> bool:
        row = self.db.one("SELECT c.job FROM cache c JOIN job j ON j.id = c.job WHERE c.key = ? AND "
                          "j.state = 'settled'", (key,))
        if row is None:
            return False
        earlier = json.loads(self.db.one("SELECT envelope FROM job WHERE id = ?", (row["job"],))["envelope"])
        artifacts = []
        for artifact in self.db.query("SELECT * FROM artifact WHERE job = ?", (row["job"],)):
            source = Path(artifact["path"])
            if not source.exists():
                return False  # pruned: run again
            target = source
            if out:
                target = Path(out) / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.is_dir():
                    shutil.copytree(source, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(source, target)
            artifacts.append({"name": artifact["name"], "path": str(target), "sha256": artifact["sha256"],
                              "bytes": artifact["bytes"], "media_type": artifact["media_type"]})
        collected = Collected(measurements=earlier.get("measurements", []), artifacts=artifacts,
                              machine=earlier.get("machine") or {}, toolchain=earlier.get("toolchain") or {})
        self._finish(job, "settled", earlier["outcome"], earlier.get("summary"), earlier.get("data") or {},
                     collected, [], cache_hit=row["job"])
        return True

    def _store(self, job: str, artifacts: list[dict], out_requested: bool):
        for item in artifacts:
            path = Path(item["path"])
            stored = 0
            if path.is_file() and not out_requested:
                target = self.state / "store" / "sha256" / item["sha256"][:2] / item["sha256"]
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.link(path, target)
                    except OSError:
                        shutil.copy2(path, target)
                stored = 1
            self.db.execute("INSERT OR REPLACE INTO artifact (job, name, sha256, bytes, media_type, path, stored) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)", (job, item["name"], item["sha256"], item["bytes"],
                                                            item.get("media_type"), str(path), stored))

    # ------------------------------------------------------------------------------------------
    # settling and the envelope
    def _settle(self, job: str, outcome: str, summary: str | None, *, reasons=None, data=None):
        self._finish(job, "settled", outcome, summary, data or {}, Collected(), reasons or [])

    def _finish(self, job: str, state: str, outcome: str | None, summary: str | None, data: dict,
                collected: Collected, reasons: list, cache_hit: str | None = None):
        if outcome not in CODES and state == "settled":
            outcome = "environment"
        summary = (summary or "").encode("utf-8", "backslashreplace").decode()  # a file name need not be UTF-8
        self._revoke(job)
        row = self._job_row(job)
        self._store(job, collected.artifacts, bool(row["out_dir"]))
        extra = {"measurements": collected.measurements, "phases": collected.phases, "cost": collected.cost,
                 "machine": collected.machine,
                 "toolchain": dict({"commit": self.commit}, **(collected.toolchain or {})),  # stamped when it settles
                 "children": collected.children,
                 "findings": collected.findings, "data": data,
                 "reasons": [_redacted(r.as_dict() if isinstance(r, Reason) else r) for r in reasons],
                 "cache_hit": cache_hit}
        code = CODES.get(outcome) if state == "settled" else None
        with self.cond, self.db.transaction():  # as in _set_state
            ended = self.db.execute("UPDATE job SET state = ?, outcome = ?, code = ?, summary = ?, settled = ?, "
                                    f"envelope = ? WHERE id = ? AND {LIVE}",
                                    (state, outcome if state == "settled" else None, code,
                                     REDACT(summary or "") or None, time.time(), dumps(extra), job)).rowcount
            if not ended:
                return  # it was cancelled first, while its quote was made: it stays cancelled
            self.add_event(job, "state", {"state": state, "outcome": outcome})
        envelope = self.envelope(job)
        self.db.execute("UPDATE job SET envelope = ? WHERE id = ?", (dumps(dict(envelope, _extra=extra)), job))
        timed_out = bool((data or {}).get("timed_out"))  # a run stopped at its limit says nothing about its inputs
        if state == "settled" and row["cache_key"] and outcome in ("ok", "finding") and not cache_hit and not timed_out:
            self.db.execute("INSERT OR REPLACE INTO cache VALUES (?, ?, ?)", (row["cache_key"], job, time.time()))
        level = "INFO" if outcome in ("ok", None) else "WARNING"
        self.hub.emit(level, f"{state}{' ' + outcome if outcome else ''}: {summary or ''}".rstrip(": "),
                      module=row["module"], job=job)

    def _job_row(self, job: str):
        row = self.db.one("SELECT * FROM job WHERE id = ?", (job,))
        if row is None:
            raise NotFound(f"unknown job {job}")
        return row

    def envelope(self, job: str) -> dict:
        row = self._job_row(job)
        artifacts = self.db.query("SELECT * FROM artifact WHERE job = ? ORDER BY name", (job,))
        quote = self.db.one("SELECT * FROM quote WHERE job = ? ORDER BY created DESC LIMIT 1", (job,))
        given = self.db.one("SELECT via, ts FROM approval WHERE job = ? AND quote = ?", (job, quote["id"])) \
            if quote is not None else None
        return self._envelope_of(row, artifacts, quote, given)

    def _envelope_of(self, row, artifacts, quote, given) -> dict:
        """The envelope of a job row, given its artifact rows, its latest quote and that quote's approval."""
        job = row["id"]
        stored = json.loads(row["envelope"]) if row["envelope"] else {}
        extra = stored.get("_extra", stored)
        outputs = [{"name": a["name"], "host_path": self.paths.to_host(a["path"]), "sha256": a["sha256"],
                    "bytes": a["bytes"], "media_type": a["media_type"],
                    "url": f"/v1/jobs/{job}/artifacts/{a['name']}"} for a in artifacts]
        approval = None
        if quote is not None:
            body = json.loads(quote["data"])
            approval = {"quote": body["quote"], "prompt": body["prompt"], "status": quote["status"],
                        "approved": {"via": given["via"], "at": iso(given["ts"])} if given else None}
        inputs = json.loads(row["inputs"]) if row["inputs"] else []
        state = row["state"]
        if job in self.quoting and state == "queued":
            phase = "quoting"
        elif job in self.running and state == "queued":
            phase = "preparing"  # dispatched: digesting its inputs or checking the cache, holding its resources
        else:
            phase = None
        waiting = self.waiting.get(job) if state == "queued" else None
        if waiting:
            waiting = {"reason": waiting["reason"], "since": iso(waiting["since"])}
        return {
            "schema": SCHEMA,
            "job": job,
            "command": row["command"], "command_version": row["command_version"],
            "module": row["module"], "module_version": row["module_version"],
            "params": json.loads(row["params"]), "params_hash": row["params_hash"],
            "state": state, "phase": phase, "waiting": waiting,
            "outcome": row["outcome"], "code": row["code"],
            "summary": row["summary"],
            "reasons": extra.get("reasons", []),
            "inputs": inputs,
            "outputs": outputs,
            "data": extra.get("data", {}),
            "measurements": extra.get("measurements", []),
            "findings": extra.get("findings", []),
            "machine": dict({"id": row["machine"]}, **(extra.get("machine") or {})),
            "toolchain": dict({"image": self.image_digest, "python": platform.python_version(),
                               "workbench": __version__}, **(extra.get("toolchain") or {})),
            "timings": {"submitted": iso(row["submitted"]), "started": iso(row["started"]),
                        "settled": iso(row["settled"]), "phases": extra.get("phases", {})},
            "cost": extra.get("cost"),
            "cache": {"hit": bool(extra.get("cache_hit")), "from": extra.get("cache_hit"), "key": row["cache_key"]},
            "approval": approval,
            "children": extra.get("children", []),
            "parent": row["parent"],
            "caller": row["caller"] if "caller" in row.keys() else None,
            "locks": json.loads(row["locks"]) if "locks" in row.keys() and row["locks"] else [],
            "logs": {"job": f"/v1/logs?job={job}"},
        }

    def list_jobs(self, state: str | None = None, command: str | None = None, since: str | None = None,
                  limit: int = 100, caller: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM job WHERE 1=1", []
        if caller:
            sql += " AND caller = ?"
            args.append(caller)
        if state:
            sql += " AND state = ?"
            args.append(state)
        if command:
            names = self.names_of(command)  # its jobs under every name it had: rows older than a rename keep theirs
            sql += f" AND command IN ({','.join('?' * len(names))})"
            args += names
        if since:
            sql += " AND id > ?"
            args.append(since)
        sql += " ORDER BY submitted DESC LIMIT ?"
        args.append(min(int(limit), 1000))
        rows = self.db.query(sql, args)
        return self._envelopes(rows)

    def _envelopes(self, rows) -> list[dict]:
        """The envelopes of many job rows in a fixed number of queries: their artifacts, latest quotes and those
        quotes' approvals fetched together, not one job at a time."""
        ids = [r["id"] for r in rows]
        artifacts: dict[str, list] = {}
        quotes: dict[str, object] = {}
        given: dict[tuple, object] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for a in self.db.query(f"SELECT * FROM artifact WHERE job IN ({marks}) ORDER BY job, name", chunk):
                artifacts.setdefault(a["job"], []).append(a)
            # The latest quote of each job: the same row envelope() takes (ORDER BY created DESC LIMIT 1).
            for q in self.db.query(f"SELECT * FROM quote WHERE job IN ({marks}) ORDER BY job, created", chunk):
                quotes[q["job"]] = q
            for g in self.db.query(f"SELECT job, quote, via, ts FROM approval WHERE job IN ({marks})", chunk):
                given[(g["job"], g["quote"])] = g
        out = []
        for row in rows:
            quote = quotes.get(row["id"])
            out.append(self._envelope_of(row, artifacts.get(row["id"], []), quote,
                                         given.get((row["id"], quote["id"])) if quote is not None else None))
        return out

    def artifact_path(self, job: str, name: str) -> Path:
        row = self.db.one("SELECT path FROM artifact WHERE job = ? AND name = ?", (job, name))
        if row is None:
            raise NotFound(f"job {job} has no artifact {name}")
        path = Path(row["path"])
        if not path.is_file():
            raise NotFound(f"artifact {name} is no longer on disk (pruned?)")
        return path

    # ------------------------------------------------------------------------------------------
    # retention: the daemon's classes of wb gc (wb_core.retention)
    def _retention_days(self) -> tuple[int, int]:
        keep = self.settings.core["retention"]
        return int(keep["days"]), int(keep.get("records") or keep["days"])

    def gc_list(self) -> dict:
        from . import retention
        days, records = self._retention_days()
        items = retention.daemon_items(self.state, self.db, days, records_days=records)
        return {"rules": [vars(r) for r in retention.DAEMON_RULES], "items": [i.as_dict() for i in items],
                "digest": retention.digest(items)}

    def gc_remove(self, wanted: list) -> dict:
        """Removes exactly ``wanted`` (items as gc_list gave them), or nothing when any of them changed."""
        from . import retention
        days, records = self._retention_days()
        now = time.time()
        current = retention.daemon_items(self.state, self.db, days, now, records_days=records)

        def rows(items):
            for job in retention.remove_records(self.db, items, days, max(days, records), now):
                with self.cond:
                    self.seq.pop(job, None)
        return retention.remove_listed(current, [retention.item_from(w) for w in wanted], rows=rows)


def default_prompt(command: Command, quote: dict) -> dict:
    cost = quote.get("max_cost")
    currency = quote.get("currency", "USD")
    what = quote.get("summary") or command.summary or command.full
    money = f" (at most {cost:.2f} {currency})" if isinstance(cost, (int, float)) else ""
    return {"question": f"Approve {command.full}: {what}{money}?",
            "options": [{"label": "Approve", "description": f"Run {command.full} on quote {quote.get('id')}."},
                        {"label": "Decline", "description": "Cancel the job; nothing is spent."}]}


def _activity(row) -> dict:
    """An activity row as the API answers it: its lists decoded, its times as ISO stamps, and how long ago it beat."""
    item = dict(row)
    for name in ("words", "overlapped"):
        item[name] = json.loads(item[name]) if item[name] else ([] if name == "overlapped" else None)
    for name in ("quiet", "gpu"):
        item[name] = bool(item[name])
    item["beat_age_s"] = round(max(time.time() - item["beat"], 0), 1)
    for name in ("started", "beat", "ended", "granted"):
        item[name] = iso(item[name])
    return item


def _ascii_label(label: str) -> str:
    return label.encode("ascii", "backslashreplace").decode("ascii")


def _redacted(reason: dict) -> dict:
    """A reason with secrets masked in its words, as the summary is."""
    return {k: REDACT(v) if isinstance(v, str) else v for k, v in reason.items()}


LOCK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/=+-]{0,127}$")
MAX_LOCKS = 32


def submit_locks(locks) -> list[str]:
    """The named locks a submit asks for, checked and in name order: each a name such as ``set``, ``gradle-home``
    or ``instance:<name>`` (letters, digits, '._:@/=+-', at most 128 characters), at most 32."""
    if locks in (None, []):
        return []
    if not isinstance(locks, list) or not all(isinstance(lock, str) for lock in locks):
        raise BadRequest("locks must be a list of lock names")
    bad = [lock for lock in locks if not LOCK_NAME.match(lock)]
    if bad:
        raise BadRequest(f"lock {bad[0]!r} is not a lock name: letters, digits and '._:@/=+-', at most 128 "
                         "characters, starting with a letter or digit")
    if len(set(locks)) > MAX_LOCKS:
        raise BadRequest(f"a submit takes at most {MAX_LOCKS} locks")
    return sorted(set(locks))


def _reap(process: subprocess.Popen, stderr: threading.Thread, wait: float):
    """Waits for a worker whose output has been read to its end, then closes its pipes (stderr only
    once its pump is done reading)."""
    process.wait()
    stderr.join(wait)
    process.stdout.close()
    if not stderr.is_alive():
        process.stderr.close()


def _parse(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        event = json.loads(line)
    except ValueError:
        return {"kind": "log", "level": "DEBUG", "msg": line}
    return event if isinstance(event, dict) else None


def _install_id(state: Path) -> str:
    """This installation's stable id, made once and kept in its state. Anything Workbench creates outside itself
    (a rental's label) carries it, so clean-up never touches another installation's resources."""
    path = state / "install-id"
    try:
        value = path.read_text(encoding="ascii").strip()
        if value:
            return value
    except OSError:
        pass
    value = pysecrets.token_hex(4)
    # Workbench's alone from the start: the entrypoint closes the state's entries only when the container starts, and
    # this file is first made after that.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(value)
    return value


def _total_memory_gb() -> float:
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    return 16.0


def _git_head(path: Path) -> str | None:
    """The commit a checkout's HEAD names; None for a folder that is not one (or a HEAD with no commit yet)."""
    try:
        done = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(path), "rev-parse", "--verify", "-q",
                               "HEAD"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    head = done.stdout.strip()
    return head if done.returncode == 0 and head else None


def process_mark(pid: int) -> str | None:
    """What tells this process apart from any later one at the same PID: the boot and the start time. None when the
    process is gone or the system does not say."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        return f"{boot}:{stat[stat.rindex(')') + 2:].split()[19]}"  # field 22, starttime, after pid and comm
    except (OSError, ValueError, IndexError):
        return None


def _kill_pid(pid: int):
    try:
        os.kill(pid, 9)
    except (OSError, ProcessLookupError):
        pass


def _kill_tree(process: subprocess.Popen):
    if process.poll() is None:
        _kill_pid(process.pid)
        try:
            process.kill()
        except OSError:
            pass
