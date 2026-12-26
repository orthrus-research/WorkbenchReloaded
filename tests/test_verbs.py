"""Host-side work under one identity: a verb's keeper (v_...) and a play (p_...) register with the daemon as
activities, beat while they run and end with their exit code; a heartbeat never takes the work down with it, comes
back when the daemon does, and registers again when the daemon has forgotten it. A --measure or --driver play claims
a quiet machine through its activity, and is refused when there is no daemon to claim from."""

import argparse
import contextlib
import io
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO, Daemon  # noqa: E402

from wb import activity, play, verbs  # noqa: E402
from wb.client import Client  # noqa: E402
from wb_host import lease  # noqa: E402

DEAD = "http://127.0.0.1:9"  # nothing listens here: a daemon that is not running
# A heartbeat that finds no daemon of the test's own finds none at all: never the one in service on this machine.
os.environ["WB_URL"], os.environ["WB_TOKEN"] = DEAD, "none"


def until(test, seconds=20.0):
    deadline = time.monotonic() + seconds
    while not test():
        if time.monotonic() > deadline:
            raise AssertionError("it never came about")
        time.sleep(0.05)


class Keeper(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-keeper-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.env = {**os.environ, "WB_URL": self.d.client.url, "WB_TOKEN": self.d.token, "WB_CALLER": "keeper-test",
                    "PYTHONPATH": os.pathsep.join(str(REPO / part) for part in ("sdk/python", "core"))}

    def start(self, code: str, env=None, limit=60.0):
        return verbs.start(["work", "--all"], str(self.root), limit, [sys.executable, "-c", code], env or self.env,
                           self.root)

    def test_a_verb_is_registered_beaten_and_ended_with_its_exit_code(self):
        verb = self.start("import time; time.sleep(1.0); print('done'); raise SystemExit(1)")
        until(lambda: activity.find(self.d.client, verb.id) is not None)
        record = self.d.client.activity(verb.id)
        self.assertEqual((record["kind"], record["state"], record["words"], record["caller"], record["host"]),
                         ("verb", "running", ["work", "--all"], "keeper-test", activity.this_host()))
        self.assertEqual(record["output"], str(verb.folder / verbs.OUTPUT))
        self.assertEqual((record["pid"], record["pid_started"]), verb.keeper())  # the keeper, which a cancel signals
        verb.wait(30)
        until(lambda: self.d.client.activity(verb.id)["state"] == "ended")
        self.assertEqual(self.d.client.activity(verb.id)["code"], 1)
        self.assertTrue((verb.folder / verbs.ENDED).is_file())  # the folder stays the verb's working store

    def test_a_cancelled_verb_ends_stopped_with_why(self):
        verb = self.start("import time; time.sleep(60)")
        until(lambda: activity.find(self.d.client, verb.id) is not None)
        said = activity.stop(self.d.client.activity(verb.id), self.root)
        self.assertIn("stop asked", said)
        until(lambda: self.d.client.activity(verb.id)["state"] == "stopped")
        self.assertEqual(self.d.client.activity(verb.id)["why"], "cancelled")

    def test_a_verb_runs_and_ends_without_a_daemon(self):
        verb = self.start("print('alone')", env={**self.env, "WB_URL": DEAD})
        ran = verb.wait(30)
        self.assertEqual((ran.state, ran.code, ran.output), ("ended", 0, "alone"))
        # With no daemon to ask, its folder alone says how it stands.
        found = activity.look(Client(DEAD, "none", timeout=2), verb.id, self.root)
        self.assertEqual((found["state"], found["code"], found["words"]), ("ended", 0, ["work", "--all"]))


class FlakyDaemon:
    """A client whose daemon goes away, comes back with nothing remembered, and answers again."""

    def __init__(self, daemon: Daemon):
        self.daemon, self.down = daemon, False

    def __call__(self):
        return Client(DEAD if self.down else self.daemon.client.url, self.daemon.token, timeout=2)


class Heartbeat(unittest.TestCase):
    def setUp(self):
        self.d = Daemon().start()
        self.addCleanup(self.d.stop)

    def test_a_beat_brings_a_lost_activity_back_and_one_the_daemon_forgot_is_registered_again(self):
        flaky = FlakyDaemon(self.d)
        beat = activity.Beat("v_flaky", {"kind": "verb", "words": ["check"]}, client=flaky, every=0.05)
        self.assertTrue(beat.start())
        self.d.workbench.db.execute("UPDATE activity SET state = 'lost' WHERE id = 'v_flaky'")
        until(lambda: self.d.client.activity("v_flaky")["state"] == "running")  # beaten back to life
        flaky.down = True
        time.sleep(0.2)  # refused beats: nothing raises, the beat goes on trying
        self.d.workbench.db.execute("DELETE FROM activity WHERE id = 'v_flaky'")  # a daemon with a new state folder
        flaky.down = False
        until(lambda: activity.find(self.d.client, "v_flaky") is not None)
        beat.end(3)
        self.assertEqual((self.d.client.activity("v_flaky")["state"], self.d.client.activity("v_flaky")["code"]),
                         ("ended", 3))

    def test_no_daemon_raises_nothing_and_says_it_was_not_reached(self):
        beat = activity.Beat("p_nodaemon", {"kind": "play"}, client=lambda: Client(DEAD, "none", timeout=1),
                             every=0.05)
        self.assertFalse(beat.start())
        time.sleep(0.15)
        beat.end(0)
        self.assertFalse(beat.reached)


class PlayRegistration(unittest.TestCase):
    def args(self, **given):
        values = {"target": "gtceur:default", "measure": False, "tour": None, "driver": None}
        return argparse.Namespace(**{**values, **given})

    def test_a_play_registers_its_session_gpu_and_note(self):
        d = Daemon().start()
        self.addCleanup(d.stop)
        with mock.patch.dict(os.environ, {"WB_CALLER": "play-test"}), contextlib.redirect_stderr(io.StringIO()) as err:
            beat = play.register("p_20261219101010abcdef", "20261219-101010-abcdef", Path("/lab/sessions/s"),
                                 self.args(tour="tour.json"), client=lambda: Client(d.client.url, d.token, timeout=2))
        self.addCleanup(beat.end, 0)
        self.assertEqual(err.getvalue(), "")
        record = d.client.activity("p_20261219101010abcdef")
        self.assertEqual((record["kind"], record["session"], record["gpu"], record["note"], record["output"],
                          record["pid"], record["caller"]),
                         ("play", "20261219-101010-abcdef", True, "tour session 20261219-101010-abcdef",
                          "/lab/sessions/s", os.getpid(), "play-test"))
        beat.end(1)
        self.assertEqual((d.client.activity("p_20261219101010abcdef")["state"],
                          d.client.activity("p_20261219101010abcdef")["code"]), ("ended", 1))

    def test_a_play_without_a_daemon_runs_and_says_so_once(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            beat = play.register("p_nodaemon2", "s", None, self.args())
            beat.end(0)
        self.assertEqual(err.getvalue(), "wb: the daemon is not reachable: this play is not listed in wb jobs\n")

    def test_a_quiet_play_without_a_daemon_is_left_to_refuse(self):
        for given in ({"measure": True, "tour": "t.json"}, {"driver": "check"}):
            with self.subTest(given=given), contextlib.redirect_stderr(io.StringIO()) as err:
                args = self.args(**given)
                beat = play.register("p_nodaemon3", "s", None, args)
                beat.end(3)
            self.assertTrue(play.quiet_kind(args))
            self.assertFalse(beat.known)  # wb play refuses: cannot claim a quiet machine
            self.assertEqual(err.getvalue(), "")  # and says nothing of running anyway
        self.assertFalse(play.quiet_kind(self.args(tour="t.json")))


class QuietPlay(unittest.TestCase):
    """wb play's claim on a quiet machine, against a daemon of the test's own."""

    def setUp(self):
        self.d = Daemon().start()
        self.addCleanup(self.d.stop)

    def beat(self, ident: str):
        beat = activity.Beat(ident, {"kind": "play", "gpu": True}, client=lambda: Client(self.d.client.url,
                                                                                         self.d.token, timeout=2))
        self.assertTrue(beat.start())
        self.addCleanup(beat.end, 0)
        return beat

    def turn(self, beat, parent: str | None = None) -> float:
        """The play's turn, on a GPU lease of the test's own; answers how long the machine took to become quiet."""
        folder = Path(tempfile.mkdtemp(prefix="wb-quiet-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        held, waited = play.quiet_turn(lease, folder / "gpu.lock", folder / "lanes", beat, note="measure", job=beat.id,
                                       lane="play-q", cancelled=threading.Event(), parent=parent, poll=0.1)
        self.addCleanup(lease.release, held[0], held[1], folder / "lanes")
        self.assertEqual(lease.owner(folder / "gpu.lock")["lane"], "play-q")
        return waited

    def test_a_claim_waits_for_the_running_jobs_saying_which_and_holds_new_ones(self):
        running = self.d.client.submit("selftest.sleep", {"seconds": "2s"})
        until(lambda: running.refresh().state == "running")
        beat = self.beat("p_quiet1")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            waited = self.turn(beat)
        said = err.getvalue()
        self.assertIn(f"wb: waiting for a quiet machine: 1 job still running ({running.id})\n", said)
        self.assertIn("wb: quiet machine: granted after", said)
        self.assertGreater(waited, 0.5)
        record = self.d.client.activity("p_quiet1")
        self.assertEqual((record["quiet"], record["state"], bool(record["granted"])), (True, "running", True))
        held = self.d.client.submit("selftest.echo", {"text": "held"})
        until(lambda: (held.refresh().get("waiting") or {}).get("reason") == "quiet: play p_quiet1 is a measurement")
        session = {"evidence": True, "not_evidence": []}
        self.assertEqual(play.quiet_record(session, beat, waited, "measure"), [])
        self.assertEqual(session["quiet"], {"held": True, "by": "play", "waited_s": round(waited, 1),
                                            "overlapped": []})
        self.assertTrue(session["evidence"])
        beat.end(0)
        self.assertEqual(held.result(timeout=60).outcome, "ok")

    def test_a_claim_the_daemon_marked_lost_is_said_to_have_lost_its_quiet(self):
        beat = self.beat("p_quiet2")
        with contextlib.redirect_stderr(io.StringIO()):
            self.turn(beat, parent="j_UNDERAJOB")
        self.assertEqual(self.d.client.activity("p_quiet2")["parent"], "j_UNDERAJOB")
        self.d.workbench.db.execute("UPDATE activity SET state = 'lost' WHERE id = 'p_quiet2'")
        self.assertTrue(beat.beat()["revived"])
        session = {"evidence": True, "not_evidence": []}
        problems = play.quiet_record(session, beat, 1.0, "measure")
        self.assertEqual(problems, ["quiet: the claim on a quiet machine may not have held throughout: the daemon "
                                    "marked it lost (no beat for a minute)"])
        self.assertEqual((session["quiet"]["held"], session["evidence"], session["not_evidence"]),
                         (False, False, problems))


if __name__ == "__main__":
    unittest.main()
