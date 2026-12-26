"""Retention: every folder Workbench creates has a keep rule, and a removal is always a list shown first.

A **class** is one kind of removable thing with one rule (``Rule``). Each candidate is an ``Item``: its class, its
path, its size, the newest modification time in it, and why its rule lets it go. A list's **digest** covers every
item's class, place, path, size and time, so ``wb gc --yes <digest>`` removes exactly the list that was shown and is
refused when anything in it changed. Classes marked ``unattended`` may be removed by the nightly run; a class in
the lab home never is, and is removed only under the GPU lease.

The daemon's own classes live in its state folder, which only the daemon sees (in the container); the host CLI asks
for them over the API (GET and POST ``/v1/gc``) and adds them to its list. Everything else is listed on the host
(``wb.gc``)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from wb.platform import is_link, remove_link, remove_tree

DAY = 86400.0


@dataclass(frozen=True)
class Rule:
    name: str
    rule: str            # what the class removes, and when
    unattended: bool     # the nightly run may remove it
    lab: bool = False    # in the lab home: removed only under the GPU lease, never at night
    where: str = "host"  # host, or daemon (its state folder)


@dataclass
class Item:
    cls: str
    path: str
    bytes: int
    stamp: int           # the newest modification time in it, in whole seconds
    why: str
    where: str = "host"

    def key(self) -> list:
        return [self.cls, self.where, self.path, self.bytes, self.stamp]

    def as_dict(self) -> dict:
        return asdict(self)


def item_from(data: dict) -> Item:
    return Item(str(data["cls"]), str(data["path"]), int(data["bytes"]), int(data["stamp"]), str(data["why"]),
                str(data.get("where") or "host"))


def digest(items: list[Item]) -> str:
    """The digest of a list: 16 hex digits over every item's class, place, path, size and time, in a fixed order."""
    keys = sorted(item.key() for item in items)
    return hashlib.sha256(json.dumps(keys, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def measure(path: Path) -> tuple[int, int]:
    """(bytes, newest modification time) of a file or a folder, never following a link (a link counts as nothing
    but itself)."""
    path = Path(path)
    try:
        info = os.lstat(path)
    except OSError:
        return 0, 0
    if is_link(path) or not os.path.isdir(path):
        return (0 if is_link(path) else info.st_size), int(info.st_mtime)
    total, newest = 0, int(info.st_mtime)
    folders = [path]
    while folders:
        try:
            entries = list(os.scandir(folders.pop()))
        except OSError:
            continue
        for entry in entries:
            if is_link(Path(entry.path)):
                continue  # a link is removed as a link: neither its size nor its time is the folder's
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            newest = max(newest, int(stat.st_mtime))
            if entry.is_dir(follow_symlinks=False):
                folders.append(Path(entry.path))
            else:
                total += stat.st_size
    return total, newest


def remove(path: Path):
    """Removes a file, a link (never what it points at) or a folder (every link in it unlinked first)."""
    path = Path(path)
    if is_link(path):
        remove_link(path)
    elif path.is_dir():
        remove_tree(path)
    elif path.exists():
        try:
            path.unlink()
        except PermissionError:
            os.chmod(path, 0o600)
            path.unlink()


def age_days(stamp: int, now: float) -> int:
    return int((now - stamp) // DAY)


# ---------------------------------------------------------------------------------------------------------------
# the daemon's classes: its state folder

DAEMON_RULES = [
    Rule("jobs.scratch", "a settled job's folder (its working files), once the job settled more than [core.retention] "
         "days ago and none of its artifacts is pinned; the job's record and envelope stay. Also a folder no job "
         "record names (its record went first), untouched as long", True, where="daemon"),
    Rule("jobs.artifacts", "a file in the daemon's artifact store that no job settled within [core.retention] days "
         "and no pinned artifact names, untouched as long", True, where="daemon"),
    Rule("logs.archives", "a rolled log archive older than [core.retention] days", True, where="daemon"),
    Rule("jobs.events", "the event log of jobs that settled more than [core.retention] days ago, one item per day "
         "they settled; the job's record and envelope stay", True, where="daemon"),
    Rule("jobs.records", "the whole record of jobs that settled more than [core.retention] records days ago (the "
         "job, its events, quotes, approvals, artifact rows and cache entry), one item per day they settled; never a "
         "job with a pinned artifact, one a module's table names (the ledger's), one whose parent or child has "
         "not ended, or a spending job (its quotes and approvals stay forever)", True, where="daemon"),
]

TERMINAL_SQL = "('settled', 'cancelled', 'interrupted')"
DB_PREFIX = "db:"  # an item that is rows of the state database, not a file


def _day(stamp: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(stamp))


def _day_start(stamp: float) -> float:
    return float(int(stamp // DAY) * DAY)


CORE_TABLES = {"job", "job_event", "quote", "approval", "artifact", "cache", "meta", "schema_migration"}


def _module_job_tables(db) -> list[str]:
    """Every module table with a ``job`` column (the ledger's runs, calls and links): a job one names is a root."""
    tables = []
    for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'"):
        name = row["name"]
        if name in CORE_TABLES or name.startswith("sqlite_") or not name.replace("_", "").isalnum():
            continue
        if any(c["name"] == "job" for c in db.query(f"PRAGMA table_info({name})")):
            tables.append(name)
    return tables


def _kept_jobs(db) -> set[str]:
    """Jobs whose record no class removes: one with a pinned artifact, one a module's table names (a ledger run's
    job), and one whose parent or any child has not ended (a campaign still running reads them)."""
    kept = {r["job"] for r in db.query("SELECT DISTINCT job FROM artifact WHERE pinned = 1")}
    for table in _module_job_tables(db):
        kept |= {r["job"] for r in db.query(f"SELECT DISTINCT job FROM {table} WHERE job IS NOT NULL")}
    kept |= {r["parent"] for r in db.query(f"SELECT DISTINCT parent FROM job WHERE parent IS NOT NULL "
                                           f"AND state NOT IN {TERMINAL_SQL}")}
    kept |= {r["id"] for r in db.query(f"SELECT c.id FROM job c JOIN job p ON p.id = c.parent "
                                       f"WHERE p.state NOT IN {TERMINAL_SQL}")}
    return kept


def _spending_jobs(db) -> set[str]:
    """Jobs that were quoted (only a command that spends is): their quotes and approvals are kept forever, so
    their records are never removed."""
    return ({r["job"] for r in db.query("SELECT DISTINCT job FROM quote")}
            | {r["job"] for r in db.query("SELECT DISTINCT job FROM approval")})


def _old_jobs(db, before: float) -> list:
    """Ended jobs that settled before ``before``, which is the start of a day: a whole day's set never grows between
    a list and its removal, since the cutoff moves past it only at midnight."""
    return db.query(f"SELECT id, settled FROM job WHERE state IN {TERMINAL_SQL} AND settled < ? ORDER BY id",
                    (before,))


def _by_day(rows, kept: set[str]) -> dict[str, list]:
    days: dict[str, list] = {}
    for row in rows:
        if row["id"] not in kept:
            days.setdefault(_day(row["settled"]), []).append(row)
    return days


def _chunks(ids: list[str], size: int = 500):
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def _event_bytes(db, ids: list[str]) -> tuple[int, int]:
    total = count = 0
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        row = db.one(f"SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(data)), 0) AS b FROM job_event "
                     f"WHERE job IN ({marks})", chunk)
        count, total = count + row["n"], total + row["b"]
    return count, total


def _record_bytes(db, ids: list[str]) -> int:
    total = 0
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        row = db.one(f"SELECT COALESCE(SUM(LENGTH(params) + COALESCE(LENGTH(envelope), 0) + "
                     f"COALESCE(LENGTH(inputs), 0)), 0) AS b FROM job WHERE id IN ({marks})", chunk)
        total += row["b"]
    return total + _event_bytes(db, ids)[1]


def _plan(db, days: int, records_days: int, now: float) -> tuple[dict[str, list], dict[str, list]]:
    """What the two database classes cover, read once: ({day: rows} whose whole record goes, {day: rows} whose
    events go). A kept job is in neither; a spending job is only in the events; a job whose record goes is not in
    the events."""
    kept = _kept_jobs(db)
    spending = _spending_jobs(db)
    records = _by_day(_old_jobs(db, _day_start(now - records_days * DAY)), kept | spending)
    gone = {r["id"] for rows in records.values() for r in rows}
    events: dict[str, list] = {}
    for day, rows in _by_day(_old_jobs(db, _day_start(now - days * DAY)), kept).items():
        rows = [r for r in rows if r["id"] not in gone]
        if rows:
            events[day] = rows
    return records, events


def record_items(db, days: int, records_days: int, now: float) -> list[Item]:
    """The daemon's database classes: a day's settled jobs' events once [core.retention] days have passed, and
    their whole records once [core.retention] records days have. Each item's path is ``db:<class>/<day>`` and its
    size and time (the latest settle that day) are what the digest covers, so a day that changed is refused."""
    found = []
    records, events = _plan(db, days, records_days, now)
    for day, rows in sorted(records.items()):
        ids = [r["id"] for r in rows]
        stamp = int(max(r["settled"] for r in rows))
        found.append(Item("jobs.records", f"{DB_PREFIX}jobs.records/{day}", _record_bytes(db, ids), stamp,
                          f"{len(ids)} job record(s) that settled on {day}, {age_days(stamp, now)} days ago",
                          "daemon"))
    for day, rows in sorted(events.items()):
        ids = [r["id"] for r in rows]
        count, size = _event_bytes(db, ids)
        if not count:
            continue  # nothing left to drop
        stamp = int(max(r["settled"] for r in rows))
        found.append(Item("jobs.events", f"{DB_PREFIX}jobs.events/{day}", size, stamp,
                          f"{count} event(s) of {len(ids)} job(s) that settled on {day}, "
                          f"{age_days(stamp, now)} days ago", "daemon"))
    return found


def remove_records(db, items: list[Item], days: int, records_days: int, now: float) -> list[str]:
    """Deletes the rows the database items name, in one transaction; returns the job ids it touched. What stays (a
    pin, a ledger link, an unended family, a quote) is read inside the transaction, once for every item: a pin or
    link committed after the list was made stops its job's removal, and the work does not grow with the number of
    days."""
    touched: list[str] = []
    with db.transaction() as connection:
        records, events = _plan(db, days, records_days, now)
        for item in items:
            cls, _, day = item.path[len(DB_PREFIX):].partition("/")
            ids = [r["id"] for r in (records if cls == "jobs.records" else events).get(day, [])]
            for chunk in _chunks(ids):
                marks = ",".join("?" * len(chunk))
                connection.execute(f"DELETE FROM job_event WHERE job IN ({marks})", chunk)
                if cls == "jobs.records":
                    for table in ("approval", "quote", "artifact", "cache"):
                        connection.execute(f"DELETE FROM {table} WHERE job IN ({marks})", chunk)
                    connection.execute(f"DELETE FROM job WHERE id IN ({marks})", chunk)
            touched += ids
    return touched


def daemon_items(state: Path, db, days: int, now: float | None = None, records_days: int | None = None
                 ) -> list[Item]:
    """The daemon's candidates, from its database and its state folder."""
    now = time.time() if now is None else now
    records_days = max(days, records_days if records_days is not None else days)
    cutoff = now - days * DAY
    found = []
    pinned = {r["job"] for r in db.query("SELECT job FROM artifact WHERE pinned = 1")}
    for row in db.query("SELECT id, settled FROM job WHERE state IN ('settled', 'cancelled', 'interrupted') "
                        "AND settled < ?", (cutoff,)):
        folder = state / "jobs" / row["id"]
        if folder.exists() and row["id"] not in pinned:
            size, stamp = measure(folder)
            found.append(Item("jobs.scratch", str(folder), size, stamp,
                              f"job {row['id']} settled {age_days(int(row['settled']), now)} days ago", "daemon"))
    known = {r["id"] for r in db.query("SELECT id FROM job")}
    jobs_dir = state / "jobs"
    for folder in sorted(jobs_dir.iterdir()) if jobs_dir.is_dir() else []:
        if folder.name in known or is_link(folder) or not folder.is_dir():
            continue  # a job's own folder is listed above, by its record
        size, stamp = measure(folder)
        if stamp < cutoff:  # a folder just made for a job not yet recorded is young
            found.append(Item("jobs.scratch", str(folder), size, stamp,
                              f"no job record names this folder; untouched for {age_days(stamp, now)} days", "daemon"))
    referenced = {r["sha256"] for r in db.query("SELECT sha256 FROM artifact a JOIN job j ON j.id = a.job "
                                                "WHERE j.settled >= ? OR a.pinned = 1", (cutoff,))}
    store = state / "store"
    for path in sorted(store.rglob("*")) if store.is_dir() else []:
        if path.is_file() and not is_link(path) and path.name not in referenced:
            size, stamp = measure(path)
            if stamp < cutoff:
                found.append(Item("jobs.artifacts", str(path), size, stamp,
                                  f"no recent or pinned job names it; untouched for {age_days(stamp, now)} days",
                                  "daemon"))
    for path in sorted((state / "logs").rglob("*.gz")) if (state / "logs").is_dir() else []:
        size, stamp = measure(path)
        if stamp < cutoff:
            found.append(Item("logs.archives", str(path), size, stamp,
                              f"a rolled log, {age_days(stamp, now)} days old", "daemon"))
    found += record_items(db, days, records_days, now)
    return found


def remove_listed(current: list[Item], wanted: list[Item], rows=None) -> dict:
    """Removes the items ``wanted`` when every one is still a candidate in ``current``, unchanged (class, path, size
    and time); otherwise removes nothing and names the paths that are not. A database item (``db:``) is removed by
    ``rows(items)``, once for all of them; without it one is refused."""
    now = {tuple(item.key()) for item in current}
    missing = [item.path for item in wanted if tuple(item.key()) not in now]
    if missing:
        return {"removed": [], "refused": missing}
    if rows is None and any(item.path.startswith(DB_PREFIX) for item in wanted):
        return {"removed": [], "refused": [i.path for i in wanted if i.path.startswith(DB_PREFIX)]}
    removed = []
    for item in wanted:
        if not item.path.startswith(DB_PREFIX):
            remove(Path(item.path))
            removed.append(item.path)
    database = [item for item in wanted if item.path.startswith(DB_PREFIX)]
    if database:
        rows(database)  # all at once: the rows are read and removed in one transaction
        removed += [item.path for item in database]
    return {"removed": removed, "refused": []}
