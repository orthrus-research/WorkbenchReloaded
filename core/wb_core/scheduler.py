"""The scheduler (spec 6.2): which queued job starts next and why the rest waits, as a part of the Workbench service.

One GPU job per machine, CPU and memory within the budget, a measurement on a quiet machine, named locks all or none,
and a running job's descendants ahead of the jobs that wait for its slot.

A quiet claim is a measurement that runs outside the daemon (a ``wb play --measure`` or ``--driver``, a quiet
activity): while one waits or holds, no new root job starts on this machine (a running job's descendants still do),
and it is granted, one at a time, once no job runs here but the job it runs under and that job's ancestors. A quiet
job waits for a granted claim to end as for another measurement, and a job that does start here under a granted claim
is recorded in the claim's ``overlapped``. Quiet covers what Workbench starts, never what it did not: an IDE, a build
by hand.

Lock discipline: ``self.cond`` (a ``_Condition``) guards ``running``, ``waiting``, ``sized`` and ``stalled``. A dispatch
pass reads the database and runs memory sizers in ``_snapshot`` without it, then decides under it in
``_dispatch_once``; the only read under the lock is the check that a job about to start is still queued, and the only
writes are a claim's grant and what overlapped it (one row each). Whatever
changes the queue notifies the condition, and a change notified while a snapshot is read starts the next pass at once.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .manifest import Command, Module

if TYPE_CHECKING:
    from .service import Entry

LOCAL_MACHINES = {"container", "host"}  # one physical machine; a rental is another
PASS_RETRY = 5.0  # seconds a loop of the daemon waits after a pass that failed


class _Condition(threading.Condition):
    """A condition that remembers it was notified, so the dispatcher, which reads the database outside the lock,
    misses no change made while it read."""

    def __init__(self):
        super().__init__()
        self.changed = False

    def notify_all(self):
        self.changed = True
        super().notify_all()

    def notify(self, n: int = 1):
        self.changed = True
        super().notify(n)


@dataclass
class Running:
    job: str
    machine: str
    cpu: float
    mem: float
    exclusive: set[str]
    quiet: bool
    locks: set[str] = field(default_factory=set)
    process: subprocess.Popen | None = None
    host_run: str | None = None
    cancel_requested: float | None = None
    cancel_passed: bool = False  # its host run was told
    thread: threading.Thread | None = None


class _Params(dict):
    """A job's params for a lock template: a param that is not set names nothing."""
    def __missing__(self, key):
        return ""



class Scheduling:
    """The scheduling half of ``wb_core.service.Workbench``: it reads the service's db, registry, settings, budget and
    the state the lock guards, and starts each job with ``_run_job``."""

    def _size(self, job: str, entry: Entry, params: dict) -> float:
        """The memory a job of a sized command reserves: what its manifest's ``mem_from`` function answers from the
        job's params (ci.run: the largest single claim of the jobs file it will run, or the project's declared
        reserve), at most the machine's budget; the manifest's ``mem_gb`` when it has no answer. Recorded as the
        job's ``reservation`` event, with why."""
        fallback = float(entry.command.resources.get("mem_gb", 0.5))
        target = entry.command.resources["mem_from"]
        try:
            answer = self._sizer(entry.module, target)(self.settings.modules.get(entry.module.name, {}),
                                                        list(self.settings.roots), dict(params))
        except Exception as error:  # noqa: BLE001 - a sizer that fails leaves the manifest's reservation
            answer = None
            why = f"{target} failed ({type(error).__name__}: {error}); the manifest's {fallback:g} GB"
        else:
            why = f"{target} had no answer; the manifest's {fallback:g} GB"
        if answer:
            mem, why = float(answer[0]), str(answer[1])
            if mem > self.mem_budget:
                why += f", held to the budget of {self.mem_budget:g} GB"
                mem = float(self.mem_budget)
        else:
            mem = fallback
        with self.cond:
            self.sized[job] = mem
        self.add_event(job, "reservation", {"mem_gb": mem, "why": why})
        return mem

    def _sizer(self, module: Module, target: str):
        """The function ``target`` ('<package>.<file>:<function>') names, loaded from the module's own folder."""
        if target not in self.sizers:
            import importlib.util
            name, _, function = target.partition(":")
            parts = name.split(".")
            path = module.directory.joinpath(*parts[1:]).with_suffix(".py")
            spec = importlib.util.spec_from_file_location(f"_wb_sizer_{module.name}_{'_'.join(parts[1:])}", path)
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)
            self.sizers[target] = getattr(loaded, function)
        return self.sizers[target]

    def _resources(self, command: Command, machine: str, params: dict | None = None, job: str | None = None
                   ) -> tuple[float, float, set[str], bool, set[str]]:
        """What a job claims: CPU and memory on the container, exclusive keys (the GPU), quiet, and named locks.
        ``quiet_if`` names params that make a run a measurement when set, or ``param=value`` when they have that
        value; a lock may name a param as ``{name}``. A sized command's memory is what ``_size`` found for ``job``."""
        res = command.resources
        params = params or {}
        cpu = float(res.get("cpu", 1)) if machine == "container" else 0.0
        mem = float(res.get("mem_gb", 0.5)) if machine == "container" else 0.0
        if machine == "container" and job and res.get("mem_from"):
            mem = self.sized[job] if job in self.sized else self._size(job, self.registry[command.full], params)
        exclusive = {f"gpu@{machine}"} if res.get("gpu") else set()
        def when(entry: str) -> bool:
            name, sep, value = entry.partition("=")
            return str(params.get(name)) == value if sep else params.get(name) not in (None, "", False)
        quiet = bool(res.get("quiet")) or any(when(entry) for entry in res.get("quiet_if", []))
        locks = {str(lock).format_map(_Params(params)) for lock in res.get("locks", [])}
        return cpu, mem, exclusive, quiet, locks

    def _lineage(self, job: str) -> list[str]:
        """The job's parent, its parent's parent and so on, nearest first."""
        out, current = [], job
        for _ in range(32):
            row = self.db.one("SELECT parent FROM job WHERE id = ?", (current,))
            if not row or not row["parent"]:
                break
            current = row["parent"]
            out.append(current)
        return out

    def _ancestors(self, job: str) -> set[str]:
        return set(self._lineage(job))

    def _blocker(self, machine: str, cpu: float, mem: float, exclusive: set[str], quiet: bool,
                 job: str | None = None, locks: set[str] | None = None, own: set[str] | None = None,
                 ancestors: set[str] | None = None) -> str | None:
        """Why a job cannot start now, or None when it can. A parent waiting on this child holds nothing back.
        ``locks`` are every lock the job takes, all or none; ``own`` are those its submit asked for, which a lock
        wait names, with the rest it takes."""
        waiting = ancestors if ancestors is not None else (self._ancestors(job) if job else set())
        others = [r for r in self.running.values() if r.job not in waiting]
        # The container runs on the host: for a measurement's quiet they are one machine.
        on_machine = [r for r in others if r.machine == machine or {r.machine, machine} <= LOCAL_MACHINES]
        measuring = [r.job for r in on_machine if r.quiet]
        if measuring:
            return f"quiet: {measuring[0]} is a measurement"
        if quiet and on_machine:
            return f"quiet: waiting for {len(on_machine)} job(s) on this machine to end"
        for r in others:
            if exclusive & r.exclusive:
                return f"{sorted(exclusive & r.exclusive)[0].split('@')[0]} held by {r.job}"
        for r in others:
            if (locks or set()) & r.locks:
                reason = f"lock {sorted((locks or set()) & r.locks)[0]} held by {r.job}"
                if own or len(locks) > 1:
                    reason += f" (it takes {', '.join(sorted(locks))}, all or none" + (
                        f"; asked at submit: {', '.join(sorted(own))}" if own else "") + ")"
                return reason
        if machine == "container" and others:
            used_cpu = sum(r.cpu for r in others)
            used_mem = sum(r.mem for r in others)
            if used_cpu + cpu > self.cpu_budget + 1e-9 or used_mem + mem > self.mem_budget + 1e-9:
                return (f"budget: {used_cpu:g} of {self.cpu_budget:g} CPU and {used_mem:g} of {self.mem_budget:g} GB "
                        f"in use; this job needs {cpu:g} and {mem:g}")
        return None

    def _fits(self, machine: str, cpu: float, mem: float, exclusive: set[str], quiet: bool,
              job: str | None = None, locks: set[str] | None = None, own: set[str] | None = None) -> bool:
        return self._blocker(machine, cpu, mem, exclusive, quiet, job, locks, own) is None

    def expire_activities(self, now: float | None = None) -> list[str]:
        """Marks lost every waiting or running activity that has not beaten for ACTIVITY_LOST_AFTER seconds, and
        returns their ids. Liveness is the heartbeat alone: the daemon cannot see a host's processes."""
        from .service import ACTIVITY_LOST_AFTER
        now = time.time() if now is None else now
        cutoff = now - ACTIVITY_LOST_AFTER
        with self.db.transaction() as connection:
            lost = [row["id"] for row in connection.execute(
                "SELECT id FROM activity WHERE state IN ('waiting', 'running') AND beat < ?", (cutoff,))]
            if lost:
                marks = ",".join("?" * len(lost))
                connection.execute(f"UPDATE activity SET state = 'lost', why = ? WHERE id IN ({marks})",
                                   (f"no beat for {ACTIVITY_LOST_AFTER:g} s", *lost))
        for activity in lost:
            self.hub.info(f"activity {activity} lost: no beat for {ACTIVITY_LOST_AFTER:g} s", module="core")
        if lost:
            with self.cond:
                self.cond.notify_all()  # what waited on them may move
        return lost

    def _wait_reason(self, job: str, reason: str | None):
        """Records why a queued job waits, once per change, as an event and in its envelope."""
        if reason is None:
            self.waiting.pop(job, None)
            return
        if self.waiting.get(job, {}).get("reason") == reason:
            return
        self.waiting[job] = {"reason": reason, "since": time.time()}
        self.add_event(job, "waiting", {"reason": reason})

    def _snapshot(self) -> dict:
        """What one dispatch pass needs from the database, read without holding self.cond: the queued jobs, each
        one's lineage (in a few batched queries, not a walk per job), which spending jobs hold an approved quote,
        and the memory of each sized job (its sizer imported and run here, never under the lock)."""
        rows = [dict(r) for r in self.db.query("SELECT id, command, machine, params, submitted, locks FROM job "
                                               "WHERE state = 'queued'")]
        parents: dict[str, str | None] = {}
        submitted: dict[str, float] = {r["id"]: r["submitted"] for r in rows}
        frontier = [r["id"] for r in rows]
        for _ in range(33):  # as deep as _lineage looks
            frontier = [j for j in dict.fromkeys(frontier) if j not in parents]
            if not frontier:
                break
            found = []
            for start in range(0, len(frontier), 500):
                chunk = frontier[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for r in self.db.query(f"SELECT id, parent, submitted FROM job WHERE id IN ({marks})", chunk):
                    parents[r["id"]] = r["parent"] or None
                    submitted[r["id"]] = r["submitted"]
                    if r["parent"]:
                        found.append(r["parent"])
            for job in frontier:
                parents.setdefault(job, None)
            frontier = found
        lineage = {}
        for row in rows:
            out, current = [], row["id"]
            for _ in range(32):
                current = parents.get(current)
                if not current:
                    break
                out.append(current)
            lineage[row["id"]] = out
        approved: set[str] = set()
        ids = [r["id"] for r in rows]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            approved |= {r["job"] for r in self.db.query(
                f"SELECT DISTINCT a.job FROM approval a JOIN quote q ON q.id = a.quote WHERE q.status = 'approved' "
                f"AND a.job IN ({marks})", chunk)}
        registry = self.registry
        for row in rows:
            row["params"] = json.loads(row["params"]) if row["params"] else {}
            entry = registry.get(row["command"]) or self.lookup(row["command"])  # a row older than a rename
            if entry is not None and row["machine"] == "container" and entry.command.resources.get("mem_from") \
                    and row["id"] not in self.sized and row["id"] not in self.quoting:
                self._size(row["id"], entry, row["params"])  # once; a restart sizes it again
        claims = [dict(r) for r in self.db.query(
            "SELECT id, kind, granted FROM activity WHERE quiet = 1 AND state IN ('waiting', 'running') "
            "ORDER BY started")]
        for claim in claims:  # the job a claim runs under, and its ancestors: they wait for it, so it waits for none
            parent = self.claim_parents.get(claim["id"])
            claim["exempt"] = {parent, *self._lineage(parent)} if parent else set()
        return {"rows": rows, "lineage": lineage, "submitted": submitted, "approved": approved, "claims": claims}

    def _grant(self, claims: list[dict]):
        """Grants the oldest waiting claim once no other holds and no job runs on this machine but those it is exempt
        from (under self.cond); records what each waiting claim still waits for."""
        holding = [c for c in claims if c["granted"]]
        for claim in claims:
            if claim["granted"]:
                self.claim_waiting.pop(claim["id"], None)
                continue
            jobs = sorted(r.job for r in self.running.values()
                          if r.machine in LOCAL_MACHINES and r.job not in claim["exempt"])
            self.claim_waiting[claim["id"]] = {"jobs": jobs, "claim": holding[0]["id"] if holding else None}
            if jobs or holding:
                continue
            now = time.time()
            if self.db.execute("UPDATE activity SET granted = ? WHERE id = ? AND granted IS NULL AND state IN "
                               "('waiting', 'running')", (now, claim["id"])).rowcount:
                claim["granted"] = now
                holding.append(claim)
                self.claim_waiting.pop(claim["id"], None)
                self.hub.info(f"quiet granted to {claim['kind']} {claim['id']}: no job runs on this machine",
                              module="core")
        for gone in set(self.claim_waiting) - {c["id"] for c in claims}:
            self.claim_waiting.pop(gone, None)

    def _record_overlap(self, activity: str, ids: list[str]):
        """Adds ``ids`` (jobs, or claims) to what overlapped a claim's quiet."""
        if not ids:
            return
        with self.db.transaction() as connection:
            row = connection.execute("SELECT overlapped FROM activity WHERE id = ?", (activity,)).fetchone()
            if row is None:
                return
            have = json.loads(row["overlapped"]) if row["overlapped"] else []
            added = [i for i in dict.fromkeys(ids) if i not in have]
            if added:
                connection.execute("UPDATE activity SET overlapped = ? WHERE id = ?",
                                   (json.dumps(have + added), activity))
        if added:
            self.hub.warning(f"{', '.join(added)} ran on this machine while {activity} held quiet: recorded as "
                             "overlapping it", module="core")

    def _queue(self, snapshot: dict | None = None) -> list[dict]:
        """Queued jobs in the order they are considered: a descendant of a running job first, so it never waits
        behind jobs that wait for its own ancestor; then by when the job's root was submitted, then its own.
        Ordered under self.cond from a snapshot (``_snapshot``), so whether an ancestor runs is current."""
        snapshot = snapshot or self._snapshot()
        order = []
        for row in snapshot["rows"]:
            lineage = snapshot["lineage"][row["id"]]
            under_running = any(a in self.running for a in lineage)
            started = snapshot["submitted"].get(lineage[-1], row["submitted"]) if lineage else row["submitted"]
            order.append(((0 if under_running else 1, started, row["submitted"]), row, under_running))
        order.sort(key=lambda item: item[0])
        return [dict(row, under_running=under) for _, row, under in order]

    def _dispatch_loop(self):
        while not self.stopping.is_set():
            with self.cond:
                if not self.cond.changed:
                    self.cond.wait(0.5)
                self.cond.changed = False
                if self.stopping.is_set():
                    return
            self._guarded("dispatch", self._dispatch_pass)

    def _dispatch_pass(self):
        snapshot = self._snapshot()  # the database reads and the sizing, outside the lock
        with self.cond:
            if not self.stopping.is_set():
                self._dispatch_once(snapshot)

    def _guarded(self, name: str, once, *args):
        """One pass of a loop that lasts as long as the daemon: a pass that fails (nothing can be stored on a full disk)
        is logged, and the next one comes after a pause."""
        try:
            once(*args)
        except Exception as error:  # noqa: BLE001
            self.hub.error(f"{name}: a pass failed: {type(error).__name__}: {error}")
            self.stopping.wait(PASS_RETRY)

    def _dispatch_once(self, snapshot: dict | None = None):
        """One pass over the queue (under self.cond): start what fits, record why the rest waits. ``snapshot`` is
        what _snapshot read outside the lock; a job about to start is checked to be queued still."""
        blocked: dict[str, str] = {}
        queued, started = 0, 0
        snapshot = snapshot or self._snapshot()
        rows = self._queue(snapshot)
        lineage = snapshot["lineage"]
        for gone in set(self.waiting) - {row["id"] for row in rows}:
            self.waiting.pop(gone, None)  # started, cancelled or settled since
        claims = snapshot.get("claims") or []
        if claims or self.claim_waiting:
            self._grant(claims)
        holding = [c for c in claims if c["granted"]]
        first = (holding or claims or [None])[0]
        for row in rows:
            job = row["id"]
            if job in self.quoting or job in self.running:
                continue
            queued += 1
            if self.draining and not row["under_running"]:
                self._wait_reason(job, "draining: Workbench is being deployed; it starts after the deploy")
                continue
            local = row["machine"] in LOCAL_MACHINES
            if first and local and not row["under_running"]:
                self._wait_reason(job, f"quiet: {first['kind']} {first['id']} is a measurement")
                continue
            entry = self.lookup(row["command"])  # by a former name too: a row queued before a rename
            if entry is None:
                self._wait_reason(job, f"{row['command']} is not a known command")
                continue
            if entry.command.spends and job not in snapshot["approved"]:
                self._wait_reason(job, "approval")
                continue
            if row["machine"] == "container" and entry.command.resources.get("mem_from") and job not in self.sized:
                continue  # not sized yet (it was quoting when the snapshot was read): the next pass sizes it
            params = row["params"]
            cpu, mem, exclusive, quiet, locks = self._resources(entry.command, row["machine"], params, job)
            own = set(json.loads(row["locks"])) if row.get("locks") else set()
            locks = locks | own  # the command's and the submit's, taken together or not at all
            if quiet and local and holding:
                self._wait_reason(job, f"quiet: {holding[0]['kind']} {holding[0]['id']} is a measurement")
                continue
            key = row["machine"] + ("|" + ",".join(sorted(exclusive)) if exclusive else "")
            if key in blocked and not row["under_running"]:
                self._wait_reason(job, f"behind {blocked[key]}")
                continue  # first in, first out per resource; a running job's descendants go ahead
            reason = self._blocker(row["machine"], cpu, mem, exclusive, quiet, job, locks, own,
                                   ancestors=set(lineage.get(job, [])))
            if reason is not None:
                self._wait_reason(job, reason)
                if not row["under_running"] and not reason.startswith("lock "):
                    blocked.setdefault(key, job)  # a lock wait holds no budget, so nothing queues behind it
                continue
            now = self.db.one("SELECT state FROM job WHERE id = ?", (job,))
            if now is None or now["state"] != "queued":
                continue  # cancelled since the snapshot was read
            self._wait_reason(job, None)
            started += 1
            if local:
                for claim in holding:  # a running job's descendant: it starts, and the claim's record says so
                    self._record_overlap(claim["id"], [job])
            running = Running(job, row["machine"], cpu, mem, exclusive, quiet, locks)
            self.running[job] = running
            running.thread = threading.Thread(target=self._then_release, args=(self._run_job, job, entry, running),
                                              name=f"job-{job}", daemon=True)
            try:
                running.thread.start()
            except RuntimeError:  # no thread to be had: it holds nothing and stays queued
                del self.running[job]
                raise
        self._check_stalled(queued, started, lineage)

    def _check_stalled(self, queued: int, started: int, lineage: dict | None = None):
        """Nothing can move: jobs are queued, none started, and every running job has a queued descendant (it waits
        for one). Health names them; the dispatcher itself never cancels anything."""
        from .service import iso
        stalled: list[dict] = []
        lineage = lineage or {}
        if queued and not started and self.running:
            waiting_parents = set()
            # A dispatched job that says how its input digest goes (it is in running) waits for nothing.
            held = {job: info for job, info in self.waiting.items()
                    if info["reason"] != "approval" and job not in self.running}
            for job in held:
                waiting_parents |= set(lineage[job]) if job in lineage else self._ancestors(job)
            if set(self.running) <= waiting_parents:
                stalled = [{"job": job, "reason": info["reason"], "since": iso(info["since"])}
                           for job, info in held.items()]
        if stalled and not self.stalled:
            self.hub.error(f"stalled: {len(stalled)} queued job(s) cannot start while every running job waits "
                           "on them", module="core")
        self.stalled = stalled
