"""The state database (spec S7): one SQLite file in WAL mode holding the core's tables and every module's
``<module>_*`` tables, each with numbered migrations.

Connections are per thread; writes are serialised by SQLite itself (``busy_timeout``).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

CORE_SCHEMA = [
    # 1: jobs, events, quotes, approvals, artifacts, cache
    """
    CREATE TABLE job (
        id TEXT PRIMARY KEY,
        command TEXT NOT NULL,
        module TEXT NOT NULL,
        command_version TEXT,
        module_version TEXT,
        params TEXT NOT NULL,
        params_hash TEXT,
        state TEXT NOT NULL,
        outcome TEXT,
        code INTEGER,
        summary TEXT,
        envelope TEXT,
        machine TEXT,
        out_dir TEXT,
        path_style TEXT NOT NULL DEFAULT 'posix',
        fresh INTEGER NOT NULL DEFAULT 0,
        cache_key TEXT,
        idempotency_key TEXT UNIQUE,
        source TEXT NOT NULL DEFAULT 'api',
        worker_pid INTEGER,
        submitted REAL NOT NULL,
        started REAL,
        settled REAL
    );
    CREATE INDEX job_state ON job(state);
    CREATE INDEX job_command ON job(command, submitted);
    CREATE TABLE job_event (
        job TEXT NOT NULL REFERENCES job(id),
        seq INTEGER NOT NULL,
        ts REAL NOT NULL,
        kind TEXT NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (job, seq)
    );
    CREATE TABLE quote (
        id TEXT PRIMARY KEY,
        job TEXT NOT NULL REFERENCES job(id),
        created REAL NOT NULL,
        expires REAL NOT NULL,
        data TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open'
    );
    CREATE TABLE approval (
        job TEXT NOT NULL REFERENCES job(id),
        quote TEXT NOT NULL REFERENCES quote(id),
        via TEXT NOT NULL,
        ts REAL NOT NULL,
        PRIMARY KEY (job, quote)
    );
    CREATE TABLE artifact (
        job TEXT NOT NULL REFERENCES job(id),
        name TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        bytes INTEGER NOT NULL,
        media_type TEXT,
        path TEXT NOT NULL,
        stored INTEGER NOT NULL DEFAULT 0,
        pinned INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (job, name)
    );
    CREATE INDEX artifact_sha ON artifact(sha256);
    CREATE TABLE cache (
        key TEXT PRIMARY KEY,
        job TEXT NOT NULL REFERENCES job(id),
        created REAL NOT NULL
    );
    """,
    # 2: the hashed inputs a job ran on
    "ALTER TABLE job ADD COLUMN inputs TEXT;",
    # 3: the job that submitted this one (plans, repeats): the scheduler never makes a child wait on it
    "ALTER TABLE job ADD COLUMN parent TEXT;",
    # 4: a label the submitter gives itself (WB_CALLER), shown and filtered on, never enforced
    "ALTER TABLE job ADD COLUMN caller TEXT;",
    # 5: the named locks a submit asked for, taken with its command's own, all or none (a JSON list)
    "ALTER TABLE job ADD COLUMN locks TEXT;",
    # 6: when and on which boot the worker started (process.mark), so a restart kills only that process
    "ALTER TABLE job ADD COLUMN worker_mark TEXT;",
    # 7: indexes for the dispatcher (the jobs not yet ended), lineage walks, listings and retention
    """
    CREATE INDEX job_active ON job(state, submitted) WHERE state NOT IN ('settled', 'cancelled', 'interrupted');
    CREATE INDEX job_parent ON job(parent) WHERE parent IS NOT NULL;
    CREATE INDEX job_submitted ON job(submitted);
    CREATE INDEX job_settled ON job(settled) WHERE settled IS NOT NULL;
    CREATE INDEX quote_job ON quote(job, created);
    CREATE INDEX cache_job ON cache(job);
    """,
    # 8: the dispatcher reads state = 'queued', which a partial index on the unended states never serves; one index on (state, submitted) does, and serves the rest
    """
    DROP INDEX job_active;
    DROP INDEX job_state;
    CREATE INDEX job_state ON job(state, submitted);
    """,
    # 9: activities: host-side work that is no daemon job (a verb's keeper v_..., a play p_...), known by its
    # heartbeat. The client makes the id and beats; no beat for a while marks it lost. Nothing that reads job rows
    # (gc, quotes, the dispatcher) reads this table.
    """
    CREATE TABLE activity (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        caller TEXT,
        words TEXT,
        cwd TEXT,
        host TEXT,
        pid INTEGER,
        pid_started TEXT,
        state TEXT NOT NULL,
        code INTEGER,
        why TEXT,
        quiet INTEGER NOT NULL DEFAULT 0,
        granted REAL,
        overlapped TEXT,
        gpu INTEGER NOT NULL DEFAULT 0,
        note TEXT,
        session TEXT,
        output TEXT,
        started REAL NOT NULL,
        beat REAL NOT NULL,
        ended REAL
    );
    CREATE INDEX activity_state ON activity(state, beat);
    """,
    # 10: uses of old names (a former or retired command name, an old verb, flag, parameter or key), by name, caller
    # and day, with what replaces each: wb doctor --migration lists the last 30 days before the cut after 0.1.0
    """
    CREATE TABLE shim_use (
        name TEXT NOT NULL,
        caller TEXT NOT NULL DEFAULT '',
        day TEXT NOT NULL,
        uses INTEGER NOT NULL,
        last REAL NOT NULL,
        instead TEXT,
        PRIMARY KEY (name, caller, day)
    );
    """,
]


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._opened: list[sqlite3.Connection] = []  # every thread's connection, for close()
        self._opened_lock = threading.Lock()
        self.write_lock = threading.RLock()
        self.depth = 0  # transactions open inside one another, by the thread that holds the write lock
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute("CREATE TABLE IF NOT EXISTS schema_migration (module TEXT NOT NULL, "
                               "version INTEGER NOT NULL, applied REAL NOT NULL, PRIMARY KEY (module, version))")
        self.migrate("core", CORE_SCHEMA)

    def connect(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("PRAGMA foreign_keys=ON")
            self._local.connection = connection
            with self._opened_lock:
                self._opened.append(connection)
        return _Context(connection)

    def release(self) -> None:
        """Closes the calling thread's connection, if it has one, for a thread that is about to end (a later
        connect() opens a new one). Other threads' connections are not touched."""
        local = self._local  # close() may replace it meanwhile
        connection = getattr(local, "connection", None)
        if connection is None:
            return
        del local.connection
        with self._opened_lock:
            if connection not in self._opened:
                return  # close() has taken it, and closes it
            self._opened.remove(connection)
        connection.close()

    def close(self) -> None:
        """Closes every thread's connection, for when nothing uses the database any more (a thread
        that still does opens a new one)."""
        with self._opened_lock:
            opened, self._opened = self._opened, []
            self._local = threading.local()
        for connection in opened:
            connection.close()

    def migrate(self, module: str, scripts: list[str]) -> int:
        """Applies the numbered scripts not yet applied for ``module``; returns how many ran."""
        applied = 0
        with self.write_lock, self.connect() as connection:
            done = {row["version"] for row in connection.execute(
                "SELECT version FROM schema_migration WHERE module = ?", (module,))}
            for version, script in enumerate(scripts, start=1):
                if version in done:
                    continue
                connection.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _statements(script):
                        connection.execute(statement)
                    connection.execute("INSERT INTO schema_migration VALUES (?, ?, ?)", (module, version, time.time()))
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
                applied += 1
        return applied

    def migrate_dir(self, module: str, directory: Path) -> int:
        if not directory.is_dir():
            return 0
        scripts = [p.read_text(encoding="utf-8") for p in sorted(directory.glob("*.sql"))]
        return self.migrate(module, scripts)

    def execute(self, sql: str, params=()) -> sqlite3.Cursor:
        with self.write_lock:
            return self.connect().execute(sql, params)

    def query(self, sql: str, params=()) -> list[sqlite3.Row]:
        return list(self.connect().execute(sql, params))

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def transaction(self):
        return _Transaction(self)


class _Context:
    """Wraps a connection so ``with db.connect() as c`` works without closing the per-thread connection."""

    def __init__(self, connection: sqlite3.Connection):
        self._connection = connection

    def __enter__(self):
        return self._connection

    def __exit__(self, *exc):
        return False

    def __getattr__(self, name):
        return getattr(self._connection, name)


class _Transaction:
    """All that is written inside it, or none. One opened inside another is part of that one."""

    def __init__(self, database: Database):
        self.database = database

    def __enter__(self) -> sqlite3.Connection:
        self.database.write_lock.acquire()
        try:
            self.connection = self.database.connect()._connection
            if not self.database.depth:
                self.connection.execute("BEGIN IMMEDIATE")
        except BaseException:  # __exit__ is not called for it, and every later write would wait for ever
            self.database.write_lock.release()
            raise
        self.database.depth += 1
        return self.connection

    def __exit__(self, kind, value, traceback):
        self.database.depth -= 1
        try:
            if self.database.depth:
                return False  # the outer one ends it
            try:
                if kind is None:
                    self.connection.execute("COMMIT")
            finally:  # a commit that failed can leave it open, and an error can have ended it already (a full disk)
                if self.connection.in_transaction:
                    self.connection.execute("ROLLBACK")
        finally:
            self.database.write_lock.release()
        return False


def _statements(script: str) -> list[str]:
    statements, current = [], []
    for line in script.splitlines():
        current.append(line)
        candidate = "\n".join(current).strip()
        if candidate.endswith(";") and sqlite3.complete_statement(candidate):
            statements.append(candidate)
            current = []
    tail = "\n".join(current).strip()
    if tail:
        statements.append(tail)
    return [s for s in statements if s.strip(" ;\n")]


def dumps(value) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)
