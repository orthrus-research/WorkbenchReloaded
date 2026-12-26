"""The scheduler: parents that call children never deadlock, running memory never exceeds the budget, a queued job
says why it waits, a job that ends takes its descendants with it, inline calls need no job of their own, quiet can
depend on a param, named locks, and quiet claims: a measurement outside the daemon holds new root jobs, is granted
once the machine is quiet, leaves the job it runs under out, and records what overlapped it."""

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Daemon  # noqa: E402

from wb_core.manifest import Command  # noqa: E402
from wb_core.service import Running, Workbench  # noqa: E402

BUDGET = """
[core.budget]
cpu_cores = 3
mem_gb = 16
"""


def until(predicate, timeout=60.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


class Admission(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon(BUDGET).start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_parents_that_call_children_never_deadlock(self):
        # Six parents of 1 CPU each against a budget of 3: three run, three queue, and each running parent's child
        # must still start, ahead of the queued parents that wait for a parent's slot.
        jobs = [self.c.submit("selftest.nest", {"text": f"p{n}", "hold": "1s"}) for n in range(6)]
        for job in jobs:
            result = job.result(timeout=120)
            self.assertEqual((result.outcome, result.data.inner_outcome), ("ok", "ok"), result.summary)

    def test_locks_asked_at_submit_are_taken_all_or_none(self):
        from wb.client import WbError
        holder = self.c.submit("selftest.sleep", {"seconds": "5s"}, locks=["instance:demo"])
        until(lambda: holder.refresh().state == "running", 20)
        self.assertEqual(holder.refresh().get("locks"), ["instance:demo"])
        both = self.c.submit("selftest.echo", {"text": "both"}, locks=["set", "instance:demo", "set"])
        reason = until(lambda: (both.refresh().get("waiting") or {}).get("reason"), 20)
        self.assertEqual(reason, f"lock instance:demo held by {holder.id} (it takes instance:demo, set, all or none; "
                                 "asked at submit: instance:demo, set)")
        self.assertEqual(both.refresh().get("locks"), ["instance:demo", "set"])
        # A lock wait holds no budget and queues nothing behind it: a later job that needs only set takes it now,
        # since the job waiting for both takes neither until it can take both.
        other = self.c.submit("selftest.echo", {"text": "other"}, locks=["set"])
        self.assertEqual(other.result(timeout=60).outcome, "ok")
        self.assertEqual(both.refresh().state, "queued")
        self.assertEqual(both.result(timeout=60).outcome, "ok")
        self.assertEqual(holder.result(timeout=60).outcome, "ok")
        self.assertEqual(self.c.submit("selftest.echo", {"text": "none"}).refresh().get("locks"), [])
        with self.assertRaises(WbError) as raised:
            self.c.submit("selftest.echo", {"text": "bad"}, locks=["../x"])
        self.assertEqual(raised.exception.status, 400)
        self.assertIn("is not a lock name", str(raised.exception))

    def test_a_queued_job_says_why_it_waits(self):
        holders = [self.c.submit("selftest.nest", {"text": f"h{n}", "hold": "4s"}) for n in range(3)]
        waiting = self.c.submit("selftest.nest", {"text": "w", "hold": "0s"})
        reason = until(lambda: (waiting.refresh().get("waiting") or {}).get("reason"), 20)
        self.assertTrue(reason and reason.startswith(("budget", "behind")), reason)
        events = [e for e in self.c.events_json(waiting.id) if e.get("kind") == "waiting"] \
            if hasattr(self.c, "events_json") else None
        for job in holders + [waiting]:
            self.assertEqual(job.result(timeout=120).outcome, "ok")
        self.assertIsNone(waiting.refresh().get("waiting"))
        if events is not None:
            self.assertTrue(events)

    def test_cancelling_a_parent_cancels_its_child(self):
        parent = self.c.submit("selftest.nest", {"sleep": "30s"})
        child = until(lambda: [j for j in self.c.jobs(command="selftest.sleep")
                               if j.get("parent") == parent.id and j.get("state") == "running"], 30)
        self.assertTrue(child, "the child never started")
        parent.cancel()
        settled = until(lambda: self.c.job(child[0]["job"]).refresh().state in ("cancelled", "settled"), 60)
        self.assertTrue(settled)
        self.assertEqual(self.c.job(child[0]["job"]).refresh().state, "cancelled")

    def test_a_cancel_while_the_worker_starts_reaches_it(self):
        workbench, spawn = self.d.workbench, self.d.workbench._spawn

        def cancelled_meanwhile(spec):
            process = spawn(spec)
            workbench.cancel(Path(spec["work"]).parent.name)  # the job runs, and has no process on record yet
            return process
        with mock.patch.object(workbench, "_spawn", cancelled_meanwhile):
            result = self.c.submit("selftest.sleep", {"seconds": "20s"}).result(timeout=60)
        self.assertEqual(result.state, "cancelled")

    def test_an_inline_call_has_no_job_of_its_own(self):
        before = len(self.c.jobs(command="selftest.inline-echo"))
        result = self.c.submit("selftest.nest", {"text": "in", "inline": True}).result(timeout=60)
        self.assertEqual((result.outcome, result.data.inner_outcome, result.data.text), ("ok", "ok", "in"))
        self.assertEqual(result.children, [])
        self.assertEqual(len(self.c.jobs(command="selftest.inline-echo")), before)

    def test_only_an_inline_command_can_be_called_inline_and_only_by_a_running_job(self):
        from wb import WbError
        done = self.c.submit("selftest.echo", {"text": "x"}).result(timeout=60)
        with self.assertRaises(WbError) as raised:
            self.c.call_inline(done.job, "selftest.inline-echo", {})
        self.assertIn("not running", str(raised.exception))


    def test_a_drain_holds_new_jobs_and_lets_a_running_jobs_children_start(self):
        parent = self.c.submit("selftest.nest", {"text": "drained", "hold": "2s"})
        until(lambda: parent.refresh().state == "running", 20)
        self.c.request("POST", "/v1/drain", {"on": True})
        try:
            held = self.c.submit("selftest.echo", {"text": "after the deploy"})
            reason = until(lambda: (held.refresh().get("waiting") or {}).get("reason"), 20)
            self.assertTrue(reason and reason.startswith("draining"), reason)
            self.assertEqual(parent.result(timeout=60).data.inner_outcome, "ok")  # its child still ran
            self.assertEqual(held.refresh().state, "queued")
        finally:
            self.c.request("POST", "/v1/drain", {"on": False})
        self.assertEqual(held.result(timeout=60).outcome, "ok")

    def test_a_cli_on_other_code_is_refused_with_the_fix(self):
        from wb import WbError
        with self.assertRaises(WbError) as raised:
            self.c.request("POST", "/v1/jobs", {"command": "selftest.echo", "params": {}},
                           {"X-Wb-Commit": "0" * 40})
        self.assertEqual(raised.exception.status, 409)
        self.assertIn("wb deploy", str(raised.exception))
        self.assertEqual(raised.exception.body["reasons"][0]["kind"], "version")
        same = self.c.request("POST", "/v1/jobs", {"command": "selftest.echo", "params": {}},
                              {"X-Wb-Commit": self.d.workbench.commit or ""})
        self.assertTrue(same["job"])

    def test_an_mcp_server_on_other_code_is_told_to_reconnect_and_not_to_deploy(self):
        from wb import WbError
        for headers in ({"X-Wb-Via": "mcp"}, {"X-Wb-Caller": "mcp"}, {"X-Wb-Caller": "mcp:some-client"}):
            with self.subTest(headers=headers):
                with self.assertRaises(WbError) as raised:
                    self.c.request("POST", "/v1/jobs", {"command": "selftest.echo", "params": {}},
                                   {"X-Wb-Commit": "0" * 40, **headers})
                self.assertEqual(raised.exception.status, 409)
                self.assertIn("the release changed; reconnect the wb MCP server", str(raised.exception))
                self.assertNotIn("wb deploy", str(raised.exception))
                reason = raised.exception.body["reasons"][0]
                self.assertEqual((reason["kind"], reason["fix"]),
                                 ("version", "the release changed; reconnect the wb MCP server"))
        with self.assertRaises(WbError) as raised:  # a terminal named like one is still a terminal
            self.c.request("POST", "/v1/jobs", {"command": "selftest.echo", "params": {}},
                           {"X-Wb-Commit": "0" * 40, "X-Wb-Caller": "mcpx/tree"})
        self.assertIn("run wb deploy", str(raised.exception))
    def test_the_expiry_tick_marks_a_silent_activity_lost_and_holds_no_job_back(self):
        self.c.open_activity("v_tick1", quiet=True, gpu=True)
        self.d.workbench.db.execute("UPDATE activity SET beat = ? WHERE id = 'v_tick1'", (time.time() - 120,))
        self.assertEqual(until(lambda: self.c.activity("v_tick1")["state"] == "lost" or None, 20), True)
        self.assertEqual(self.c.submit("selftest.echo", {"text": "after"}).result(timeout=60).outcome, "ok")


class QuietClaims(unittest.TestCase):
    """A quiet activity (wb play --measure or --driver) claims a quiet machine through the daemon."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon(BUDGET).start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def setUp(self):
        # Each test starts on a quiet machine: what an earlier one left running would hold its claims back.
        self.assertTrue(until(lambda: not self.d.workbench.running and not self.c.jobs(state="queued"), 60))

    def claim(self, ident: str, **fields) -> dict:
        opened = self.c.open_activity(ident, quiet=True, state="waiting", **fields)
        self.addCleanup(lambda: self.c.end_activity(ident, code=0))
        return opened

    def reason(self, job):
        return until(lambda: (job.refresh().get("waiting") or {}).get("reason"), 20)

    def child_of(self, parent: str, command: str, params: dict):
        from wb.client import Job
        envelope = self.c.request("POST", "/v1/jobs", {"command": command, "params": params},
                                  {"X-Wb-Parent": parent, "Idempotency-Key": f"{parent}-{command}-{time.time()}"})
        return Job(self.c, envelope["job"], envelope)

    def test_a_claim_holds_new_root_jobs_and_is_granted_once_the_running_ones_end(self):
        parent = self.c.submit("selftest.nest", {"text": "before", "hold": "2s"})
        until(lambda: parent.refresh().state == "running", 20)
        self.claim("p_claim1", kind="play")
        root = self.c.submit("selftest.echo", {"text": "after"})
        self.assertEqual(self.reason(root), "quiet: play p_claim1 is a measurement")
        self.assertIn(parent.id, until(lambda: self.c.activity("p_claim1").get("waiting_on"), 20))
        self.assertIsNone(self.c.activity("p_claim1")["granted"])
        self.assertEqual(parent.result(timeout=60).data.inner_outcome, "ok")  # a running job's child still starts
        granted = until(lambda: self.c.activity("p_claim1")["granted"], 20)
        self.assertTrue(granted)
        self.assertEqual(root.refresh().state, "queued")  # a granted claim holds new root jobs too
        self.c.end_activity("p_claim1", code=0)
        self.assertEqual(root.result(timeout=60).outcome, "ok")
        self.assertEqual(self.c.activity("p_claim1")["overlapped"], [])  # nothing ran beside it

    def test_one_claim_holds_at_a_time(self):
        self.claim("p_first2")
        until(lambda: self.c.activity("p_first2")["granted"], 20)
        self.claim("p_second2")
        second = until(lambda: self.c.activity("p_second2").get("held_by"), 20)
        self.assertEqual((second, self.c.activity("p_second2")["waiting_on"]), ("p_first2", []))
        self.c.end_activity("p_first2", code=0)
        self.assertTrue(until(lambda: self.c.activity("p_second2")["granted"], 20))

    def test_a_claim_leaves_out_the_job_it_runs_under_and_a_quiet_job_waits_for_it(self):
        parent = self.c.submit("selftest.nest", {"text": "around", "hold": "6s"})
        until(lambda: parent.refresh().state == "running", 20)
        opened = self.claim("p_inside3", parent=parent.id)
        self.assertEqual(opened["parent"], parent.id)
        # Its parent waits for it, so it does not wait for its parent: granted while the parent runs.
        self.assertTrue(until(lambda: self.c.activity("p_inside3")["granted"], 20))
        self.assertEqual(parent.refresh().state, "running")
        quiet = self.child_of(parent.id, "selftest.quiet-echo", {"text": "a measurement"})
        self.assertEqual(self.reason(quiet), "quiet: play p_inside3 is a measurement")  # as for another measurement
        self.c.end_activity("p_inside3", code=0)
        self.assertEqual(quiet.result(timeout=60).outcome, "ok")
        self.assertEqual(parent.result(timeout=60).outcome, "ok")

    def test_a_job_that_starts_under_a_granted_claim_is_recorded_as_overlapping_it(self):
        parent = self.c.submit("selftest.nest", {"text": "around", "hold": "2s"})
        until(lambda: parent.refresh().state == "running", 20)
        self.claim("p_overlap7", parent=parent.id)
        self.assertTrue(until(lambda: self.c.activity("p_overlap7")["granted"], 20))
        # The parent's own child is a running job's descendant: it starts, and the claim's record says so.
        result = parent.result(timeout=60)
        self.assertEqual(result.data.inner_outcome, "ok")
        self.assertEqual(self.c.activity("p_overlap7")["overlapped"], [result.data.inner])

    def test_a_claim_nobody_beats_holds_the_queue_only_until_it_is_lost(self):
        self.claim("p_killed4")
        held = self.c.submit("selftest.echo", {"text": "held"})
        self.assertEqual(self.reason(held), "quiet: play p_killed4 is a measurement")
        # wb play killed with SIGKILL: no end, no beat. The expiry marks it lost after ACTIVITY_LOST_AFTER.
        self.d.workbench.db.execute("UPDATE activity SET beat = ? WHERE id = 'p_killed4'", (time.time() - 61,))
        self.assertEqual(self.d.workbench.expire_activities(), ["p_killed4"])
        self.assertEqual(held.result(timeout=60).outcome, "ok")

    def test_a_granted_claim_that_beats_back_from_lost_records_the_jobs_that_ran_meanwhile(self):
        self.claim("p_lost5")
        until(lambda: self.c.activity("p_lost5")["granted"], 20)
        self.d.workbench.db.execute("UPDATE activity SET beat = ? WHERE id = 'p_lost5'", (time.time() - 61,))
        self.assertEqual(self.d.workbench.expire_activities(), ["p_lost5"])
        meanwhile = self.c.submit("selftest.nest", {"text": "meanwhile", "hold": "3s"})
        until(lambda: meanwhile.refresh().state == "running", 20)
        back = self.c.beat_activity("p_lost5", state="running")
        self.assertTrue(back["revived"])
        self.assertTrue(back["granted"])  # it holds again: it is still playing
        self.assertEqual(back["overlapped"], [meanwhile.id])
        self.assertEqual(self.reason(self.c.submit("selftest.echo", {"text": "after"})),
                         "quiet: play p_lost5 is a measurement")

    def test_a_claim_handed_back_lets_jobs_start_and_is_made_again(self):
        from wb.activity import Beat
        beat = Beat("p_back8", {"kind": "play"}, client=lambda: self.c)
        self.assertTrue(beat.start())
        self.addCleanup(beat.end, 0)
        beat.claim()
        first = until(lambda: beat.beat()["granted"], 20)
        self.assertTrue(first)
        held = self.c.submit("selftest.echo", {"text": "held"})
        self.assertEqual(self.reason(held), "quiet: play p_back8 is a measurement")
        self.assertTrue(beat.withdraw())
        self.assertEqual(held.result(timeout=60).outcome, "ok")
        self.assertFalse(beat.beat()["quiet"])
        self.assertIsNone(beat.beat()["granted"])  # the grant went back with the claim
        # A grant of its own, not the one handed back; the dispatcher may grant it before the answer is read.
        self.assertNotEqual(beat.claim()["granted"], first)
        self.assertTrue(until(lambda: beat.beat()["granted"], 20))
        self.assertIsNone(beat.check())

    def test_a_beat_makes_a_claim_later_and_a_claim_names_a_job_as_its_parent(self):
        from wb.client import WbError
        self.c.open_activity("p_later6")
        self.addCleanup(lambda: self.c.end_activity("p_later6", code=0))
        self.assertFalse(self.c.activity("p_later6")["quiet"])
        claimed = self.c.beat_activity("p_later6", state="waiting", quiet=True)
        self.assertEqual((claimed["quiet"], claimed["state"]), (True, "waiting"))
        self.assertTrue(until(lambda: self.c.activity("p_later6")["granted"], 20))
        for body in ({"quiet": "yes"}, {"parent": "p_later6"}, {"parent": 3}):
            with self.subTest(body=body):
                with self.assertRaises(WbError) as refused:
                    self.c.request("POST", "/v1/activities/p_later6/beat", body)
                self.assertEqual(refused.exception.status, 400)
        with self.assertRaises(WbError) as refused:
            self.c.request("POST", "/v1/activities", {"id": "p_bad6", "parent": "v_x"})
        self.assertEqual(refused.exception.status, 400)


class Recorded(dict):
    """The scheduler's running jobs, with what they reserve after every change: one snapshot per start or end."""
    def __init__(self):
        super().__init__()
        self.snapshots: list[dict[str, float]] = []

    def __setitem__(self, job, running):
        super().__setitem__(job, running)
        self.snapshots.append({j: r.mem for j, r in self.items()})

    def pop(self, job, *default):
        value = super().pop(job, *default)
        self.snapshots.append({j: r.mem for j, r in self.items()})
        return value


class MemoryBudget(unittest.TestCase):
    """Memory is the budget that binds here (16 cores, 2 GB; every job reserves 0.5 GB): four parents fit, and each
    parent's child must start while the other parents still hold theirs."""

    def test_running_memory_never_exceeds_the_budget_with_parents_calling_children(self):
        d = Daemon("[core.budget]\ncpu_cores = 16\nmem_gb = 2\n").start()
        try:
            recorded = Recorded()
            d.workbench.running = recorded
            parents = [d.client.submit("selftest.nest", {"sleep": "1s", "hold": "0.5s"}) for _ in range(6)]
            for job in parents:
                result = job.result(timeout=180)
                self.assertEqual((result.outcome, result.data.inner_outcome), ("ok", "ok"), result.summary)
            parent_of = {row["job"]: row.get("parent") for row in d.client.jobs(limit=100)}
            peak = 0.0
            for snapshot in recorded.snapshots:
                # A parent that waits on a running child lends it its reservation (the scheduler admits the child
                # beside everything but its own ancestors), so it counts once, through that child.
                lending = {parent_of.get(job) for job in snapshot} & set(snapshot)
                held = sum(mem for job, mem in snapshot.items() if job not in lending)
                self.assertLessEqual(held, 2.0 + 1e-9, snapshot)
                peak = max(peak, held)
            self.assertEqual(peak, 2.0)  # the budget was reached, so it is what held the rest back
            self.assertGreater(max(len(s) for s in recorded.snapshots), 4)  # children ran beside four parents
        finally:
            d.stop()


class Rules(unittest.TestCase):
    def service(self):
        service = Workbench.__new__(Workbench)  # only the scheduling arithmetic
        service.cpu_budget, service.mem_budget = 8.0, 8.0
        service._lineage = lambda job: []
        return service

    def test_quiet_can_depend_on_a_param(self):
        command = Command(module="lab", name="play", summary="", handler="x:y", version="1",
                          resources={"gpu": True, "quiet_if": ["tour"]})
        service = self.service()
        self.assertFalse(service._resources(command, "host", {})[3])                # an open session
        self.assertTrue(service._resources(command, "host", {"tour": "/t.json"})[3])  # a tour is a measurement
        command.resources["quiet_if"] = ["kind=measure", "kind=driver"]
        self.assertFalse(service._resources(command, "host", {"kind": "open"})[3])
        self.assertTrue(service._resources(command, "host", {"kind": "measure"})[3])

    def test_a_named_lock_is_held_by_one_job_at_a_time(self):
        command = Command(module="ci", name="run", summary="", handler="x:y", version="1",
                          resources={"locks": ["project:{project}"]})
        service = self.service()
        locks = service._resources(command, "container", {"project": "demo"})[4]
        self.assertEqual(locks, {"project:demo"})
        service.running = {"j1": Running("j1", "container", 1.0, 1.0, set(), False, {"project:demo"})}
        self.assertEqual(service._blocker("container", 1.0, 1.0, set(), False, None, locks),
                         "lock project:demo held by j1")
        self.assertIsNone(service._blocker("container", 1.0, 1.0, set(), False, None, {"project:other"}))

    def test_a_submits_own_locks_are_named_with_the_rest_when_it_waits(self):
        service = self.service()
        service.running = {"j1": Running("j1", "container", 1.0, 1.0, set(), False, {"gradle-home"})}
        self.assertEqual(service._blocker("container", 1.0, 1.0, set(), False, None, {"set", "gradle-home"},
                                          {"gradle-home"}),
                         "lock gradle-home held by j1 (it takes gradle-home, set, all or none; asked at submit: "
                         "gradle-home)")
        self.assertIsNone(service._blocker("container", 1.0, 1.0, set(), False, None, {"set"}, {"set"}))

    def test_an_open_game_no_longer_blocks_the_machine(self):
        service = self.service()
        service.running = {"play": Running("play", "host", 0.0, 0.0, {"gpu@host"}, False)}
        self.assertIsNone(service._blocker("container", 2.0, 2.0, set(), False))      # CI runs beside it
        self.assertEqual(service._blocker("host", 0.0, 0.0, set(), True),
                         "quiet: waiting for 1 job(s) on this machine to end")    # a measurement still waits
        self.assertEqual(service._blocker("host", 0.0, 0.0, {"gpu@host"}, False), "gpu held by play")


class HostCancel(unittest.TestCase):
    def test_a_cancel_while_the_host_run_starts_reaches_it(self):
        service = Workbench.__new__(Workbench)
        running = Running("j1", "host", 0.0, 0.0, set(), False)
        told = []

        def start(command, spec):
            running.cancel_requested = time.time()  # the job runs, and has no host run on record yet
            return "run-1"
        done = {"kind": "done", "outcome": "cancelled", "summary": "cancelled", "data": {}}
        service.host = SimpleNamespace(start=start, cancel=told.append,
                                       events=lambda run, after, wait: {"events": [done], "finished": True})
        service.settings = SimpleNamespace(core={"host": {"heartbeat_timeout": 60}}, modules={})
        service.db = mock.Mock()
        entry = SimpleNamespace(command=SimpleNamespace(full="m.c", params={}), module=SimpleNamespace(name="m"))
        with mock.patch.object(service, "_absorb", lambda job, entry, event, collected, result: result.update(event)):
            result = service._execute_host("j1", entry, {}, None, None, "container", running, None)
        self.assertEqual(result["outcome"], "cancelled")
        self.assertEqual(told, ["run-1"])


class Restart(unittest.TestCase):
    def test_a_child_of_a_job_that_ended_is_cancelled_at_start(self):
        d = Daemon().start()
        try:
            db = d.workbench.db
            now = time.time()
            db.execute("INSERT INTO job (id, command, module, params, state, machine, path_style, fresh, source, "
                       "submitted, settled) VALUES ('j_PARENTPARENTPARENTPAREN', 'selftest.nest', 'selftest', '{}', "
                       "'interrupted', 'container', 'posix', 0, 'api', ?, ?)", (now, now))
            db.execute("INSERT INTO job (id, command, module, params, state, machine, path_style, fresh, source, "
                       "submitted, parent) VALUES ('j_CHILDCHILDCHILDCHILDCH', 'selftest.echo', 'selftest', '{}', "
                       "'queued', 'container', 'posix', 0, 'child', ?, 'j_PARENTPARENTPARENTPAREN')", (now,))
            d.workbench.recover()
            row = db.one("SELECT state, summary FROM job WHERE id = 'j_CHILDCHILDCHILDCHILDCH'")
            self.assertEqual((row["state"], row["summary"]), ("cancelled", "cancelled: its parent had ended"))
        finally:
            d.stop()


if __name__ == "__main__":
    unittest.main()
