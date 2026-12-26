"""A quiet play's two waits, for the GPU lease and for a quiet machine: what holds the machine's other jobs up and for
how long, and that the play gets its turn. The lease is the real one in a folder of the test's own with a short
cooldown; the daemon is a stand-in with the scheduler's rule for a claim, and no game starts."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO / "core"), str(REPO / "sdk" / "python"), str(REPO / "host"), str(REPO / "modules" / "lab")]

from wb import activity, play  # noqa: E402
from wb.client import WbError  # noqa: E402
from wb_host import lease  # noqa: E402

COOLDOWN = 0.1
POLL = 0.02


def until(check, seconds: float = 10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.005)
    raise AssertionError("it did not happen in time")


class Daemon:
    """The daemon as a play's beat sees it: running jobs, and claims granted one at a time once no job runs."""

    def __init__(self):
        self.guard = threading.RLock()
        self.jobs: set[str] = set()
        self.claims: dict[str, dict] = {}
        self.down = False
        self.revive: set[str] = set()   # claims whose next beat says the daemon had marked them lost
        self.log: list[tuple] = []      # (claimed | withdrawn | ended, activity)

    def held_up(self) -> list[str]:
        """The claims that keep a new job from starting now."""
        with self.guard:
            return [name for name, row in self.claims.items() if row["quiet"]]

    def _answer(self, ident: str) -> dict:
        row = self.claims[ident]
        if row["quiet"] and not row["granted"]:
            holder = next((n for n, r in self.claims.items() if r["quiet"] and r["granted"]), None)
            row["granted"] = time.time() if not self.jobs and holder is None else None
            if not row["granted"]:
                return {**row, "waiting_on": sorted(self.jobs), "held_by": holder}
        return dict(row)

    def _reach(self):
        if self.down:
            raise WbError("no answer")

    def open_activity(self, ident: str, **fields) -> dict:
        with self.guard:
            self._reach()
            self.claims[ident] = {"id": ident, "quiet": bool(fields.get("quiet")), "granted": None, "state": "running"}
            return self._answer(ident)

    def beat_activity(self, ident: str, **fields) -> dict:
        with self.guard:
            self._reach()
            row = self.claims[ident]
            quiet = fields.get("quiet", row["quiet"])
            if quiet != row["quiet"]:
                row.update(quiet=quiet, granted=None)
                self.log.append(("claimed" if quiet else "withdrawn", ident))
            row["state"] = fields.get("state", row["state"])
            answer = self._answer(ident)
            if ident in self.revive:
                self.revive.discard(ident)
                answer["revived"] = True
            return answer

    def end_activity(self, ident: str, **fields) -> dict:
        with self.guard:
            self._reach()
            self.claims[ident].update(quiet=False, granted=None, state="ended")
            self.log.append(("ended", ident))
            return {}


class QuietPlay(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-quiet-play-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.lock, self.lanes = self.root / "gpu.lock", self.root / "lanes"
        self.daemon = Daemon()
        self.over = threading.Event()
        self.threads: list[threading.Thread] = []
        self.failures: list[str] = []   # what went wrong in a thread
        self.looked = 0                 # how often a quiet play has asked which lanes its claim waits behind
        lanes_of = lease.lanes_of

        def looks(*args, **kwargs):
            try:
                return lanes_of(*args, **kwargs)
            finally:
                self.looked += 1
        for name, value in (("COOLDOWN", COOLDOWN), ("lanes_of", looks)):
            patcher = mock.patch.object(lease, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.said = io.StringIO()
        silence = contextlib.redirect_stderr(self.said)
        silence.__enter__()
        self.addCleanup(silence.__exit__, None, None, None)
        self.addCleanup(self.stop)

    def stop(self):
        self.over.set()
        for thread in self.threads:
            thread.join(10)
        self.assertEqual(self.failures, [])

    def start(self, work) -> threading.Thread:
        def run():
            try:
                work()
            except InterruptedError:
                if not self.over.is_set():
                    self.failures.append(traceback.format_exc())
            except Exception:  # noqa: BLE001 - a thread's failure is the test's
                self.failures.append(traceback.format_exc())
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)
        return thread

    def looks_again(self):
        """Waits until the one quiet play that claims has looked at the lanes as they are now, and acted on it: a look
        may be under way already, the next one sees them, and one more comes after what that led to."""
        seen = self.looked
        until(lambda: self.looked >= seen + 3)

    def command_inside(self, *worker: str) -> int:
        """The pid of a process that waits as the child of one with ``worker`` on its command line."""
        code = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import os; print(os.getpid(), " \
               "flush=True); input()'])"
        process = subprocess.Popen([sys.executable, "-c", code, *worker], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.communicate, "\n", timeout=10)
        return int(process.stdout.readline())

    def beat(self, ident: str) -> activity.Beat:
        beat = activity.Beat(ident, {"kind": "play"}, client=lambda: self.daemon, every=0.05)
        self.assertTrue(beat.start())
        self.addCleanup(beat._stop.set)
        return beat

    def turn(self, name: str, job: str, work, cancelled=None):
        """One turn of the lease as an ordinary taker takes it; ``work`` runs under it."""
        held = lease.acquire(self.lock, self.lanes, note=name, job=job, cancelled=cancelled or self.over,
                             lane_name=name, poll=POLL)
        try:
            work()
        finally:
            lease.release(held[0], held[1], self.lanes)

    def ordinary_plays(self, count: int, played: list, game: float = 0.05):
        """``count`` people who each play again as soon as their game ends, so one of them always waits. Each game
        appends its lane and the claims that held jobs up during it."""
        def person(index: int):
            turn = 0
            while not self.over.is_set():
                turn += 1
                name = f"play-{index}-{turn}"

                def game_runs(name=name):
                    held_up = set(self.daemon.held_up())
                    self.over.wait(game)
                    played.append((name, sorted(held_up | set(self.daemon.held_up()))))
                try:
                    self.turn(name, f"p_{index}_{turn}", game_runs)
                except InterruptedError:
                    return
        for index in range(count):
            self.start(lambda index=index: person(index))

    def quiet(self, beat, name: str, session, cancelled=None, parent=None):
        """A quiet play's turn; ``session`` runs once it holds both."""
        held, waited = play.quiet_turn(lease, self.lock, self.lanes, beat, note=name, job=beat.id, lane=name,
                                       cancelled=cancelled or self.over, parent=parent, poll=POLL)
        try:
            self.assertTrue(lease.occupied(self.lock))
            self.assertEqual(lease.owner(self.lock)["lane"], name)
            self.assertTrue(self.daemon.claims[beat.id]["granted"])
            self.assertEqual(self.daemon.jobs, set())
            session()
        finally:
            lease.release(held[0], held[1], self.lanes)
            beat.end(0)
        return waited

    def state(self, name: str) -> dict:
        return lease.read_entry(self.lanes / f"{name}.json")

    # --- the fault, through wb play's own session

    def session(self, beat, name: str, run, result: dict | None = None, kind: str = "measure", desktop: str = "",
                doc: dict | None = None, **args):
        """A play's session (play._session), a ``--measure``'s when nothing else is asked, with no instance built and ``run`` for the game."""
        from wb_lab import instance as instances
        from wb_lab import run as runs
        folder = self.root / name
        folder.mkdir()
        host = SimpleNamespace(lease=lease, lock=self.lock, coordination=self.lanes, aliases={"token": [], "lane": []},
                               context=lambda *a, **k: None)
        ctx = SimpleNamespace(outcome="ok", finding=lambda text: None)
        params = {"desktop": desktop, "kind": kind}

        def game(*_, **given):
            self.given = given
            run()
            (folder / runs.SESSION).write_text(json.dumps({"timings": {}, "state": "ok", "evidence": True}))
            return {"folder": str(folder), **(result or {})}
        with mock.patch.object(instances, "_lab_root", return_value=self.root), \
                mock.patch.object(instances, "build", return_value={"built": False, "reused": True, "template": "t"}), \
                mock.patch.object(runs, "sessions_root", return_value=self.root), \
                mock.patch.object(runs, "run", game), contextlib.redirect_stdout(io.StringIO()):
            return play._session(SimpleNamespace(configure=None, **args), host, ctx, beat.id, Path("launch.json"), name,
                                 {"project": "riven", "launch": "default", **(doc or {})}, kind, name, params, {}, folder,
                                 time.monotonic(), beat)

    def test_a_play_says_whether_its_game_ended_in_order_when_it_releases_the_lease(self):
        for name, result, clean in (("clean", {"clean_exit": True}, True), ("killed", {"clean_exit": False}, None),
                                    ("silent", {}, None)):
            beat = self.beat(f"p_{name}")
            self.assertEqual(self.session(beat, name, lambda: None, result), 0)
            beat.end(0)
            self.assertEqual(lease.owner(self.lock).get("clean"), clean, name)

    def test_a_driver_claims_a_quiet_machine_unless_its_launch_declares_it_functional(self):
        """A driver that says nothing is a measurement; one declared functional plays while jobs run."""
        entry = {"command": ["x"]}
        for name, driver, quiet in (("undeclared", entry, True), ("functional", {**entry, "functional": True}, False),
                                    ("timed", {**entry, "functional": False}, True), ("absent", None, True)):
            with self.subTest(driver=name):
                self.daemon.log.clear()
                self.daemon.jobs = set() if quiet else {"j_LONG"}  # a claim would wait for this job for ever
                beat = self.beat(f"p_{name}")
                played = []
                doc = {"drivers": {"proof": driver} if driver else {}}
                self.assertEqual(self.session(beat, name, lambda: played.append(
                    (lease.owner(self.lock)["lane"], bool(self.daemon.claims[beat.id]["granted"]))), kind="driver",
                    doc=doc, driver="proof"), 0)
                beat.end(0)
                self.assertEqual(played, [(f"play-{name}", quiet)])  # both play under the lease
                self.assertEqual(("claimed", beat.id) in self.daemon.log, quiet)
                record = json.loads((self.root / name / "session.json").read_text())
                self.assertEqual("quiet" in record, quiet)

    def test_a_driver_play_without_a_daemon_is_refused_unless_it_is_declared_functional(self):
        launch = self.root / "launch.json"
        for functional, code in ((False, 3), (True, 0)):
            launch.write_text(json.dumps({"project": "riven", "launch": "default", "drivers": {
                "proof": {"command": ["x"], "functional": functional}}}))
            args = SimpleNamespace(from_file=str(launch), driver="proof", measure=False, tour=None, name="n", jvm=[],
                                   edit=[], window="", debug="", fresh_world=False, no_rebuild=False)
            host = SimpleNamespace(context=lambda *a, **k: None, lab_home=self.root)
            from wb_lab import instance as instances
            with self.subTest(functional=functional), mock.patch.object(play, "driver_root", return_value=self.root), \
                    mock.patch.object(play, "replay_root", return_value=None), \
                    mock.patch.object(instances, "_lab_root", return_value=self.root), \
                    mock.patch.object(play, "_session", return_value=0) as session:
                self.assertEqual(play._play(args, host, 0.0, "s", "p_s", self.root, {}, {}, {},
                                            SimpleNamespace(known=False)), code)
                self.assertEqual(session.called, functional)
        self.assertIn("cannot claim a quiet machine: the daemon is not reachable (wb up)", self.said.getvalue())
        self.assertIn("this play is not listed in wb jobs", self.said.getvalue())

    def test_only_an_open_session_no_person_can_be_at_is_told_who_waits_for_the_lease(self):
        """The same play keeps the card on the person's own desktop, with a terminal, and as any other kind."""
        for number, (kind, desktop, terminal, told) in enumerate((
                ("open", "hidden", False, True), ("open", "hidden", True, False), ("open", "", False, False),
                ("tour", "hidden", False, False), ("measure", "hidden", False, False))):
            with self.subTest(kind=kind, desktop=desktop, terminal=terminal), \
                    mock.patch.object(play, "attended", return_value=terminal):
                name = f"told{number}"
                beat = self.beat(f"p_{name}")
                asked = []

                def game():
                    if "waiting" in self.given:
                        over = threading.Event()
                        with contextlib.suppress(InterruptedError):
                            waits = threading.Thread(target=lambda: self.waits(over), daemon=True)
                            waits.start()
                            until(lambda: self.state("later").get("state") == "waiting")
                            asked.extend(self.given["waiting"]())  # the other's note, never this play's own lane
                            over.set()
                            waits.join(10)
                            asked.append(self.given["waiting"]())
                self.assertEqual(self.session(beat, name, game, kind=kind, desktop=desktop), 0)
                beat.end(0)
                self.assertEqual("waiting" in self.given, told)
                self.assertEqual(asked, ["the later play", []] if told else [])

    def waits(self, over):
        with contextlib.suppress(InterruptedError):
            lease.acquire(self.lock, self.lanes, note="the later play", job="p_later", cancelled=over,
                          lane_name="later", poll=0.05)

    def test_a_play_with_any_terminal_may_have_a_person_at_it(self):
        no, yes = SimpleNamespace(isatty=lambda: False), SimpleNamespace(isatty=lambda: True)
        for streams, person in (((no, no, no), False), ((yes, no, no), True), ((no, no, yes), True),
                                ((None, no, no), True)):  # a stream that cannot be asked
            with mock.patch.multiple(sys, stdin=streams[0], stdout=streams[1], stderr=streams[2]):
                found = play.attended()
            self.assertIs(found, person)

    def test_no_job_is_held_up_while_ordinary_plays_have_the_lease(self):
        played: list = []
        self.ordinary_plays(3, played)
        until(lambda: len(played) >= 2)
        beat = self.beat("p_quiet")
        self.assertEqual(self.session(beat, "measure", lambda: played.append(("measure", []))), 0)
        beat.end(0)
        until(lambda: played[-1][0] != "measure")
        self.assertIn(("measure", []), played)
        self.assertEqual([game for game in played if game[1]], [])  # none played while a claim held jobs up

    # --- the turn

    def test_it_gets_its_turn_among_plays_that_never_stop_coming(self):
        played: list = []
        taken = self.grab("earlier")
        self.ordinary_plays(3, played)
        until(lambda: all(self.state(f"play-{index}-1").get("state") == "waiting" for index in range(3)))
        self.start(lambda: self.quiet(self.beat("p_quiet"), "measure", lambda: played.append(("measure", []))))
        until(lambda: self.state("measure").get("state") == "waiting")
        taken.close()
        until(lambda: ("measure", []) in played)
        ahead = played[:played.index(("measure", []))]
        self.assertEqual(sorted(name for name, _ in ahead), ["play-0-1", "play-1-1", "play-2-1"])  # who waited before

    def test_its_place_and_its_claim_hold_while_running_jobs_end_and_jobs_wait_only_for_those(self):
        self.daemon.jobs = {"j_LONG"}
        played: list = []
        order: list = []
        beat = self.beat("p_quiet")
        self.start(lambda: self.quiet(beat, "measure", lambda: order.append(list(played))))
        until(lambda: self.daemon.held_up())
        self.assertEqual(lease.owner(self.lock)["lane"], "measure")  # the claim is made under the lease
        self.ordinary_plays(2, played)
        until(lambda: all(self.state(f"play-{index}-1").get("state") == "waiting" for index in range(2)))
        self.looks_again()
        self.assertEqual((played, order), ([], []))
        self.assertEqual(lease.owner(self.lock)["lane"], "measure")
        self.assertNotIn("the GPU lease goes to", self.said.getvalue())
        self.daemon.jobs = set()
        until(lambda: order)
        self.assertEqual(order, [[]])  # it plays as soon as the jobs have ended, with nobody's game between
        self.assertIn("waiting for a quiet machine: 1 job still running (j_LONG)", self.said.getvalue())
        until(lambda: played)
        self.assertEqual([game for game in played if game[1]], [])

    def job_wants_the_lease(self, job: str, lane: str, done: list) -> threading.Thread:
        def run():
            self.turn(lane, job, lambda: (time.sleep(0.05), done.append((lane, lease.owner(self.lock)["lane"]))))
            with self.daemon.guard:
                self.daemon.jobs.discard(job)
        return self.start(run)

    def test_a_running_job_that_waits_for_the_lease_gets_it_ahead_of_the_plays_that_wait(self):
        self.daemon.jobs = {"j_GPU", "j_LATER"}
        played: list = []
        done: list = []
        beat = self.beat("p_quiet")
        self.start(lambda: self.quiet(beat, "measure", lambda: done.append(("measure", "measure"))))
        until(lambda: self.daemon.held_up())
        self.ordinary_plays(2, played)               # these waited longer than the jobs do
        until(lambda: len(lease.status(self.lock, self.lanes)["waiters"]) >= 2)
        self.job_wants_the_lease("j_GPU", "workbench", done)
        until(lambda: done)
        self.job_wants_the_lease("j_LATER", "check-riven", done)  # another job, once the first has had its turn
        until(lambda: len(done) == 3)
        self.assertEqual(done, [("workbench", "workbench"), ("check-riven", "check-riven"), ("measure", "measure")])
        until(lambda: played)
        self.assertEqual([game for game in played if game[1]], [])
        self.assertEqual([what for what, _ in self.daemon.log], ["claimed", "ended"])  # one claim, never given up
        self.assertIn("the GPU lease goes to workbench first", self.said.getvalue())

    def test_a_command_inside_a_host_job_is_known_by_the_job_its_worker_names(self):
        for name, worker in (("inside", ["-m", "wb_core.worker", "j_CHECK"]), ("outside", []),
                             ("another", ["-m", "wb_core.worker", "j_OTHER"]),
                             ("unnamed", ["-m", "wb_core.worker"])):  # an older release's worker
            pid = self.command_inside(*worker)
            lease.write_entry(self.lanes / f"{name}.json", {
                "state": "waiting", "waiting_since": lease.stamp(), "updatedUtc": lease.stamp(), "pid": pid,
                "pid_started": lease.started_at(pid)})
        self.assertEqual(lease.lanes_of(self.lanes, {"j_CHECK"}), ["inside"])
        self.assertEqual(lease.lanes_of(self.lanes, {"j_CHECK", "j_OTHER"}), ["another", "inside"])
        self.assertEqual(lease.lanes_of(self.lanes, set()), [])  # no job runs: nothing waits behind one

    def test_two_quiet_plays_take_their_turns_and_only_one_claims_at_a_time(self):
        self.daemon.jobs = {"j_ONE"}
        order: list = []
        first, second = self.beat("p_first"), self.beat("p_second")

        def session(name):
            order.append(name)
            self.assertEqual(self.daemon.held_up(), [f"p_{name}"])
        self.start(lambda: self.quiet(first, "first", lambda: session("first")))
        until(lambda: self.daemon.held_up())
        self.start(lambda: self.quiet(second, "second", lambda: session("second")))
        until(lambda: self.state("second").get("state") == "waiting")
        self.looks_again()
        self.assertEqual(self.daemon.held_up(), ["p_first"])  # the second waits for the lease and claims nothing
        self.assertNotIn("the GPU lease goes to", self.said.getvalue())
        self.daemon.jobs = set()
        until(lambda: ("ended", "p_second") in self.daemon.log)
        self.assertEqual(order, ["first", "second"])
        self.assertEqual(self.daemon.log, [("claimed", "p_first"), ("ended", "p_first"),
                                           ("claimed", "p_second"), ("ended", "p_second")])

    def test_a_play_inside_a_job_the_claim_does_not_wait_for_waits_its_turn(self):
        """The first play's claim waits for j_ONE; the second play runs inside another job's worker, so its lane is
        not j_ONE's and the lease is not lent to it: it would claim quiet while the first claim stands."""
        self.daemon.jobs = {"j_ONE"}
        first, second = self.beat("p_first"), self.beat("p_second")
        inside, real, there = self.command_inside("-m", "wb_core.worker", "j_OTHER"), os.getpid(), threading.local()

        def plays_there():
            there.pid = inside
            self.quiet(second, "second", lambda: None)
        with mock.patch.object(os, "getpid", lambda: getattr(there, "pid", real)):
            self.start(lambda: self.quiet(first, "first", lambda: None))
            until(lambda: self.daemon.held_up())
            self.start(plays_there)
            until(lambda: self.state("second").get("state") == "waiting")
            self.assertEqual(self.state("second")["pid"], inside)
            self.looks_again()
            self.assertNotIn("the GPU lease goes to", self.said.getvalue())
            self.assertEqual(lease.owner(self.lock)["lane"], "first")
            self.daemon.jobs = set()
            until(lambda: ("ended", "p_second") in self.daemon.log)
        self.assertEqual(self.daemon.log, [("claimed", "p_first"), ("ended", "p_first"),
                                           ("claimed", "p_second"), ("ended", "p_second")])

    def test_a_granted_claim_of_an_older_release_that_waits_for_the_lease_gets_it(self):
        old = self.beat("p_old")
        self.assertTrue(old.claim()["granted"])  # quiet first, then the lease, as wb play did before
        done: list = []
        self.start(lambda: self.quiet(self.beat("p_new"), "new", lambda: done.append("new")))
        until(lambda: "p_new" in self.daemon.held_up())
        self.start(lambda: (self.turn("old", "p_old", lambda: done.append("old")), old.end(0)))
        until(lambda: len(done) == 2)
        self.assertEqual(done, ["old", "new"])

    # --- handing back

    def test_it_hands_quiet_back_when_another_takes_the_lease_it_lent(self):
        self.daemon.jobs = {"j_GPU"}
        done: list = []
        beat = self.beat("p_quiet")
        self.start(lambda: self.quiet(beat, "measure", lambda: done.append("measure")))
        until(lambda: self.daemon.held_up())
        lease.write_entry(self.lanes / "workbench.json", {  # a job's lane that waits and never takes it
            "state": "waiting", "waiting_since": lease.stamp(), "updatedUtc": lease.stamp(), "pid": os.getpid(),
            "job": "j_GPU"})
        until(lambda: not lease.occupied(self.lock))
        taken = until(lambda: self.grab("stranger"))
        until(lambda: not self.daemon.held_up())  # jobs run again while the stranger plays
        self.assertIn("quiet is handed back: stranger took the GPU lease", self.said.getvalue())
        lease.leave(self.lanes, "workbench")
        self.daemon.jobs = set()
        until(lambda: "lease: held by stranger" in self.said.getvalue())  # it is back in the queue
        self.assertEqual((done, self.daemon.held_up()), ([], []))
        taken.close()
        until(lambda: done)
        self.assertEqual([what for what, _ in self.daemon.log if what != "ended"], ["claimed", "withdrawn", "claimed"])

    def grab(self, name: str):
        """The lease taken past the queue, as after PASS_AFTER."""
        try:
            return lease.Lease(self.lock, {"pid": os.getpid(), "lane": name})
        except OSError:
            return None

    def test_a_claim_the_daemon_lost_is_made_again_and_the_lease_is_not_kept_from_others(self):
        self.daemon.jobs = {"j_LONG"}
        done: list = []
        beat = self.beat("p_quiet")
        self.start(lambda: self.quiet(beat, "measure", lambda: done.append(beat.lost)))
        until(lambda: self.daemon.held_up())
        self.daemon.down = True
        with mock.patch.object(activity, "LOST_AFTER_S", 0.2):
            until(lambda: not lease.occupied(self.lock))  # a daemon that is gone: others play meanwhile
            self.daemon.jobs = set()
            self.turn("other", "p_other", lambda: None)
            self.assertEqual(done, [])
        self.daemon.down = False
        until(lambda: done)
        self.assertEqual(done, [None])  # the claim it plays under held from its grant on
        self.assertEqual([what for what, _ in self.daemon.log if what != "ended"], ["claimed", "withdrawn", "claimed"])

    def test_a_grant_that_lapsed_is_not_played_under(self):
        self.daemon.jobs = {"j_LONG"}
        done: list = []
        beat = self.beat("p_quiet")
        self.start(lambda: self.quiet(beat, "measure", lambda: done.append(beat.lost)))
        until(lambda: self.daemon.held_up())
        with self.daemon.guard:
            self.daemon.revive.add("p_quiet")
            self.daemon.jobs = set()
        until(lambda: done)
        self.assertEqual(done, [None])
        self.assertIn(("withdrawn", "p_quiet"), self.daemon.log)

    # --- cancelled

    def cancelled_while(self, reached, before=None):
        """A quiet play cancelled once ``reached``: neither the lease nor the machine stays held."""
        cancelled, ended = threading.Event(), []
        beat = self.beat("p_quiet")

        def run():
            try:
                self.quiet(beat, "measure", lambda: ended.append("played"), cancelled=cancelled)
            except InterruptedError:
                beat.end(None, "stopped", "interrupted")
                ended.append("cancelled")
        self.start(run)
        until(reached)
        cancelled.set()
        until(lambda: ended)
        self.assertEqual(ended, ["cancelled"])
        self.assertEqual(self.daemon.held_up(), [])
        self.assertEqual(self.state("measure")["state"], "idle")
        self.assertNotEqual((lease.owner(self.lock) or {}).get("lane") if lease.occupied(self.lock) else None, "measure")

    def test_cancelled_while_it_waits_for_the_lease(self):
        taken = self.grab("other")
        self.addCleanup(taken.close)
        self.cancelled_while(lambda: self.state("measure").get("state") == "waiting")
        self.assertEqual(self.daemon.log, [("ended", "p_quiet")])  # it never claimed

    def test_cancelled_while_it_waits_for_the_grant(self):
        self.daemon.jobs = {"j_LONG"}
        self.cancelled_while(self.daemon.held_up)
        self.assertFalse(lease.occupied(self.lock))

    def test_cancelled_while_the_lease_is_lent(self):
        self.daemon.jobs = {"j_GPU"}
        gone = threading.Event()
        self.addCleanup(gone.set)
        self.start(lambda: (until(self.daemon.held_up),
                            self.turn("workbench", "j_GPU", lambda: gone.wait(10))))
        self.cancelled_while(lambda: self.state("measure").get("lends_to") == ["workbench"]
                             and lease.occupied(self.lock))

    def test_an_interrupt_releases_both(self):
        beat = self.beat("p_quiet")
        with mock.patch.object(beat, "claim", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.quiet(beat, "measure", lambda: None)
        self.assertFalse(lease.occupied(self.lock))
        self.assertEqual(self.state("measure")["state"], "idle")


if __name__ == "__main__":
    unittest.main()
