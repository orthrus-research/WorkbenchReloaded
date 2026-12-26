"""The host runner: a container-side daemon sends a host routine to wb-host, which takes the GPU lease (the
same lock wb gpu shows), runs the handler natively with the turn token, and streams events back."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Daemon  # noqa: E402

from wb_core.hostclient import HostClient  # noqa: E402
from wb_host import lease  # noqa: E402
from wb import gpu  # noqa: E402
from wb_host.runner import HostServer, Runner  # noqa: E402


class Refresh(unittest.TestCase):
    def test_a_parked_modules_routine_is_refused_and_unparking_needs_no_restart(self):
        import copy
        from unittest import mock
        lab = Path(tempfile.mkdtemp(prefix="wb-lab-"))
        probe = Daemon(f"[runner]\nlab_home = '{lab}'\n[core.modules]\npark = ['selftest']\n")
        probe.hub.close()
        parked = probe.settings
        unparked = copy.copy(parked)
        unparked.core = {**parked.core, "modules": {"park": []}}
        stamps = iter([("a",), ("a",), ("b",)])
        runner = Runner(parked, probe.modules, reload=lambda: unparked, stamp=lambda: next(stamps), log=lambda _: None)
        with self.assertRaises(KeyError) as refused:
            runner.start("selftest.host-echo", {})
        self.assertIn("parked", str(refused.exception))
        with mock.patch.object(runner, "_run"):  # the config changed: the routine is the runner's again
            self.assertTrue(runner.start("selftest.host-echo", {}).startswith("r_"))

    def test_a_config_edit_reaches_the_next_run_without_a_restart(self):
        import dataclasses
        lab = Path(tempfile.mkdtemp(prefix="wb-lab-"))
        probe = Daemon(f"[runner]\nlab_home = '{lab}'\n")
        probe.hub.close()
        before = probe.settings
        after = dataclasses.replace(before, lab={**dict(before.lab or {}), "trusted": ["demo"]})
        stamps = iter([("a",), ("a",), ("b",), ("b",)])
        runner = Runner(before, probe.modules, reload=lambda: after, stamp=lambda: next(stamps), log=lambda _: None)
        self.assertFalse(runner.refresh())  # unchanged: nothing read
        self.assertTrue(runner.refresh())  # a file changed: read again
        self.assertEqual(runner.lab["trusted"], ["demo"])
        self.assertFalse(runner.refresh())


class Cooldown(unittest.TestCase):
    def test_a_waiter_reports_the_cooldown_once_per_hand_over(self):
        root = Path(tempfile.mkdtemp(prefix="wb-lease-"))
        lock, coordination = root / "gpu.lock", root / "lanes"
        coordination.mkdir()
        lease.Lease(lock, {"pid": os.getpid(), "lane": "first"}).close()  # released just now: the cooldown runs
        said, cancelled = [], threading.Event()
        with unittest.mock.patch.object(lease, "COOLDOWN", 1.6):
            held = lease.acquire(lock, coordination, note="test", job="j_test", cancelled=cancelled,
                                 report=said.append, lane_name="second", poll=0.05)
        lease.release(held[0], held[1], coordination)
        self.assertEqual(said, ["lease free; waiting out its 2 s cooldown"])  # one line, not one a poll


class ShortCooldown(unittest.TestCase):
    """The cooldown after a clean end: short only when the holder said so, the taker is not quiet, and the video
    memory is back."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-lease-"))
        self.lock, self.lanes = self.root / "gpu.lock", self.root / "lanes"
        self.lanes.mkdir()
        self.memory = [1000]
        for name, value in (("COOLDOWN", 3.0), ("CLEAN_COOLDOWN", 0.4), ("video_memory", lambda: self.memory)):
            patch = unittest.mock.patch.object(lease, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def hold(self, **info) -> lease.Lease:
        return lease.Lease(self.lock, {"pid": os.getpid(), "lane": "first", "memory": [1000], **info})

    def waited(self, quiet: bool = False, lane: str = "second") -> float:
        began = time.monotonic()
        self.said = []
        held = lease.acquire(self.lock, self.lanes, note="test", job="j_test", cancelled=threading.Event(),
                             report=self.said.append, lane_name=lane, poll=0.05, quiet=quiet)
        took = time.monotonic() - began
        self.taken = lease.owner(self.lock)
        lease.release(held[0], held[1], self.lanes)
        return took

    def test_a_clean_end_with_the_memory_back_is_followed_after_the_short_cooldown(self):
        self.hold().close(clean=True)
        took = self.waited()
        self.assertGreaterEqual(took, 0.35)
        self.assertLess(took, 2.0)

    def test_an_end_that_is_not_clean_gets_the_whole_cooldown(self):
        self.hold().close()
        self.assertGreaterEqual(self.waited(), 2.9)

    def test_a_quiet_taker_gets_the_whole_cooldown_after_a_clean_end(self):
        self.hold().close(clean=True)
        self.assertGreaterEqual(self.waited(quiet=True), 2.9)

    def test_a_holder_that_died_gets_the_whole_cooldown_from_the_first_look(self):
        """Its lock goes with its process and it writes nothing; it took the lease long before."""
        code = ("import os, sys; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nfrom wb_host import lease\n"
                "lease.Lease(Path(sys.argv[2]), {'pid': os.getpid(), 'lane': 'first', 'memory': [1000]})\n"
                "os.kill(os.getpid(), 9)")
        subprocess.run([sys.executable, "-c", code, str(Path(lease.__file__).parents[1]), str(self.lock)], check=False)
        self.assertNotIn("releasedUtc", lease.owner(self.lock))
        os.utime(self.lock, (time.time() - 60,) * 2)
        self.assertGreaterEqual(self.waited(), 2.9)

    def test_a_holder_killed_between_two_looks_gets_the_whole_cooldown_from_the_look_that_found_it_gone(self):
        """The last look that saw it held is up to one poll before its end, so it is not what the wait counts from."""
        code = ("import os, sys; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\nfrom wb_host import lease\n"
                "held = lease.Lease(Path(sys.argv[2]), {'pid': os.getpid(), 'lane': 'first', 'memory': [1000]})\n"
                "print('held', flush=True); sys.stdin.read()")
        for name, take in (("acquire", self.taken_at), ("turn", self.turned_at)):
            with self.subTest(taker=name):
                holder = subprocess.Popen([sys.executable, "-c", code, str(Path(lease.__file__).parents[1]),
                                           str(self.lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                self.addCleanup(holder.stdin.close)
                self.addCleanup(holder.stdout.close)
                holder.stdout.readline()
                found = []
                taker = threading.Thread(target=lambda take=take, found=found: found.append(take(poll=1.5)))
                taker.start()
                time.sleep(1.2)  # its first look saw the lease held; its second, at 1.5 s, finds the holder gone
                holder.kill()
                holder.wait()
                killed = time.time()
                taker.join(30)
                self.assertGreaterEqual(found[0] - killed, 2.95)

    def taken_at(self, poll: float) -> float:
        held = lease.acquire(self.lock, self.lanes, note="test", job="j_test", cancelled=threading.Event(),
                             lane_name="second", poll=poll)
        at = time.time()
        lease.release(held[0], held[1], self.lanes)
        return at

    def turned_at(self, poll: float) -> float:
        began = self.root / "began"
        lease.turn(self.lock, self.lanes, "third", [sys.executable, "-c", "import pathlib, sys, time; pathlib.Path("
                   "sys.argv[1]).write_text(str(time.time()))", str(began)], note="test", poll=poll,
                   log=lambda line: None)
        return float(began.read_text())

    def test_what_a_waiter_saw_of_a_free_lease_is_kept_per_holder(self):
        seen, dead = lease.Seen(), {"lane": "first", "startedUtc": "a"}
        seen.free(10.0, dead)
        seen.free(12.0, dead)
        self.assertEqual(seen.free_at, 10.0)
        seen.free(14.0, {**dead, "startedUtc": "b"})  # another came and died between two looks
        self.assertEqual(seen.free_at, 14.0)
        seen.held(16.0)
        seen.free(18.0, {**dead, "startedUtc": "b"})
        self.assertEqual((seen.held_at, seen.free_at), (16.0, 18.0))

    def test_memory_that_is_not_back_or_cannot_be_read_waits_the_whole_cooldown_and_no_longer(self):
        for memory in ([1000 + lease.MEMORY_SLACK + 1], None, [1000, 1000]):
            with self.subTest(memory=memory):
                self.memory = memory
                self.hold().close(clean=True)
                took = self.waited()
                self.assertGreaterEqual(took, 2.9)
                self.assertLess(took, 5.0)
                self.assertEqual(self.said[-1], "lease free; its video memory is not back, waiting 3 s at most")
        self.memory = [1000]
        self.hold(memory=None).close(clean=True)  # an owner that does not say what the card held
        self.assertGreaterEqual(self.waited(), 2.9)

    def test_memory_that_comes_back_ends_the_wait(self):
        self.memory = [5000]
        self.hold().close(clean=True)
        threading.Timer(1.0, lambda: setattr(self, "memory", [1100])).start()
        took = self.waited()
        self.assertGreaterEqual(took, 0.9)
        self.assertLess(took, 2.7)
        self.assertEqual(self.taken["memory"], [1000])  # what was not given back yet is not the next one's start

    def test_a_card_that_cannot_answer_does_not_hang_a_taker(self):
        folder = self.root / "bin"
        folder.mkdir()
        (folder / "nvidia-smi").write_text("#!/bin/sh\nexec sleep 30\n")
        (folder / "nvidia-smi").chmod(0o755)
        self.addCleanup(unittest.mock.patch.stopall)
        unittest.mock.patch.stopall()
        with unittest.mock.patch.object(lease, "MEMORY_TIMEOUT", 0.2), \
                unittest.mock.patch.dict(os.environ, {"PATH": f"{folder}:{os.environ['PATH']}"}):
            began = time.monotonic()
            self.assertIsNone(lease.video_memory())
        self.assertLess(time.monotonic() - began, 5)

    def test_a_look_that_another_holder_overtook_is_not_a_turn(self):
        self.hold().close(clean=True)
        seen = lease.owner(self.lock)
        self.hold(lane="between").close()
        with self.assertRaises(OSError):
            lease.Lease(self.lock, {"lane": "late"}, after=seen)
        self.assertEqual(lease.owner(self.lock)["lane"], "between")  # and what it left still stands
        self.assertFalse(lease.occupied(self.lock))

    def test_there_are_never_two_holders(self):
        inside, most, order = [], [], []

        def taker(number: int):
            for _ in range(3):
                held = lease.acquire(self.lock, self.lanes, note="test", job="j", cancelled=threading.Event(),
                                     lane_name=f"lane-{number}", poll=0.01)
                inside.append(number)
                most.append(len(inside))
                order.append(number)
                time.sleep(0.02)
                inside.remove(number)
                lease.release(held[0], held[1], self.lanes, clean=True)
        with unittest.mock.patch.object(lease, "CLEAN_COOLDOWN", 0.02):
            threads = [threading.Thread(target=taker, args=(number,)) for number in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertEqual((len(order), max(most)), (15, 1))

    def test_a_turn_says_whether_its_command_ended_in_order(self):
        for code, clean in ((0, True), (3, None)):
            with self.subTest(code=code), unittest.mock.patch.object(lease, "COOLDOWN", 0.1):
                lease.turn(self.lock, self.lanes, "command", [sys.executable, "-c", f"raise SystemExit({code})"],
                           log=lambda _: None, poll=0.05)
                self.assertEqual(lease.owner(self.lock).get("clean"), clean)
        with unittest.mock.patch.object(lease, "COOLDOWN", 0.1):
            lease.turn(self.lock, self.lanes, "command", [sys.executable, "-c", "import time; time.sleep(30)"],
                       log=lambda _: None, poll=0.05, limit=0.5)
        self.assertNotIn("clean", lease.owner(self.lock))

    def test_a_host_job_is_quiet_and_clean_by_its_command_and_its_result(self):
        from types import SimpleNamespace as Named
        from wb_host import runner

        def run(resources=None, params=None, **done):
            return Named(command=Named(resources=resources or {}), body={"params": params or {}},
                         cancelled=threading.Event(), events=[{"kind": "done", **done}, {"kind": "log"}])
        kinds = {"gpu": True, "quiet_if": ["kind=measure", "driver"]}
        self.assertTrue(runner._quiet(run({"quiet": True})))
        self.assertTrue(runner._quiet(run(kinds, {"kind": "measure"})))
        self.assertTrue(runner._quiet(run(kinds, {"driver": "x"})))
        self.assertFalse(runner._quiet(run(kinds, {"kind": "open", "driver": ""})))
        self.assertTrue(runner._ended_clean(run(outcome="ok", data={})))
        self.assertTrue(runner._ended_clean(run(outcome="ok", data={"clean_exit": True})))
        self.assertFalse(runner._ended_clean(run(outcome="ok", data={"clean_exit": False})))
        self.assertFalse(runner._ended_clean(run(outcome="finding", data={})))
        cancelled = run(outcome="ok", data={})
        cancelled.cancelled.set()
        self.assertFalse(runner._ended_clean(cancelled))


class HostRunner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lab = Path(tempfile.mkdtemp(prefix="wb-lab-"))
        cls.lock = cls.lab / "lease" / "gpu.lock"
        config = f"""
            [runner]
            lab_home = '{cls.lab}'
            lease_file = '{cls.lock}'
            coordination_dir = '{cls.lab / "coordination"}'
            token_env = ["LEGACY_TURN_TOKEN"]
            """
        probe = Daemon(config)  # only to resolve settings and modules the same way
        cls.runner = Runner(probe.settings, probe.modules)
        probe.hub.close()
        cls.token = "host-token-for-tests"
        cls.server = HostServer(cls.runner, cls.token, 0)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.d = Daemon(config, files={"core/host.toml": "enabled = true\n"},
                       host_client=HostClient(url, cls.token)).start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()
        cls.server.shutdown()

    def test_host_routine_runs_under_the_lease(self):
        result = self.c.submit("selftest.host-echo", {"text": "hi"}).result(timeout=120)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(result.data.machine, "host")
        self.assertTrue(result.data.lease_token)
        self.assertNotEqual(result.data.pid, os.getpid())
        lane = json.loads((self.lab / "coordination" / "workbench.json").read_text(encoding="utf-8"))
        self.assertEqual(lane["state"], "idle")
        self.assertFalse(lease.occupied(self.lock))
        self.assertIn("releasedUtc", lease.owner(self.lock))

    def test_a_worker_is_known_by_the_job_it_runs(self):
        """What tells the lane of a command inside this job from one inside another job (lease.lanes_of)."""
        named, popen = [], subprocess.Popen

        def spawn(command, *args, **kwargs):
            process = popen(command, *args, **kwargs)
            if "wb_core.worker" in command:
                # Popen returns as the child's program is being replaced, before the kernel shows its command line.
                until = time.monotonic() + 10
                while not Path(f"/proc/{process.pid}/cmdline").read_bytes() and time.monotonic() < until:
                    time.sleep(0.001)
                named.append(lease._host_jobs(process.pid))
            return process
        with unittest.mock.patch("wb_host.runner.subprocess.Popen", spawn):
            job = self.c.submit("selftest.host-echo", {"text": "named"})
            result = job.result(timeout=120)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(len(named), 1)
        self.assertIn(job.id, named[0])  # beside the job of a check that runs this test, when one does

    def test_a_jdk_installed_since_the_runner_started_reaches_the_next_run(self):
        from unittest import mock
        self.assertNotIn("99", self.runner.jdks)
        with mock.patch("wb_host.runner.find_jdks", return_value={"99": "/opt/jdk-99"}):  # no config file changed
            result = self.c.submit("selftest.host-echo", {"text": "jdk"}).result(timeout=120)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(self.runner.jdks.get("99"), "/opt/jdk-99")

    def test_waits_while_another_lane_holds_the_lease(self):
        other = lease.Lease(self.lock, {"pid": os.getpid(), "name": "someone", "lane": "quadrature"})
        job = self.c.submit("selftest.host-echo", {"text": "wait"})
        time.sleep(3)
        self.assertNotEqual(job.refresh().state, "settled")
        self.assertTrue(lease.occupied(self.lock))
        other.close()
        result = job.result(timeout=120)  # after the 15 s cooldown it takes its turn
        self.assertEqual(result.outcome, "ok", result.summary)

    def test_a_run_nobody_follows_is_cancelled_and_its_lease_wait_ends(self):
        """The daemon that started a run stopped asking about it (it crashed or restarted, and marked its job
        interrupted): the runner cancels the run instead of letting it take the GPU for nobody."""
        other = lease.Lease(self.lock, {"pid": os.getpid(), "name": "someone", "lane": "quadrature"})
        try:
            run = self.runner.start("selftest.host-echo", {"job": "j_gone", "params": {"text": "nobody"}})
            time.sleep(1)
            self.runner.events(run, 0, 0)  # followed just now: it stands
            self.assertEqual(self.runner.abandoned(), [])
            later = time.monotonic() + self.runner.abandon_after + 1
            self.assertEqual(self.runner.abandoned(now=later), [run])
            for _ in range(100):
                if self.runner.runs[run].finished:
                    break
                time.sleep(0.1)
            done = [e for e in self.runner.runs[run].events if e["kind"] == "done"]
            self.assertEqual(done[-1]["outcome"], "cancelled")
            self.assertEqual(self.runner.abandoned(now=later), [])  # an ended run is never cancelled again
        finally:
            other.close()

    def test_a_cancel_at_any_moment_of_a_host_runs_start_stops_it(self):
        from unittest import mock
        runner, popen = self.runner, subprocess.Popen
        spawned, tell_fails = [], []

        def end(run):
            for _ in range(300):
                if run.finished:
                    return [e for e in run.events if e["kind"] == "done"][-1]
                time.sleep(0.1)
            self.fail("the run did not end")

        def before(*args, **kwargs):  # the run is known, its worker is not started
            runner.cancel(only())
            return {}

        def during(command, *args, **kwargs):  # the worker is started, and the run does not know it yet
            process = popen(command, *args, **kwargs)
            if "wb_core.worker" in command:
                spawned.append(process.pid)
                if tell_fails:
                    runner.runs[only()].cancelled.set()
                else:
                    runner.cancel(only())
            return process

        def only():
            return next(r.id for r in runner.runs.values() if not r.finished)
        body = {"job": "j_early", "params": {"seconds": "20s"}}
        with mock.patch.object(runner, "_find_jdks", before), mock.patch("wb_host.runner.subprocess.Popen", during):
            done = end(runner.runs[runner.start("selftest.host-sleep", body)])
        self.assertEqual((done["outcome"], spawned), ("cancelled", []))
        with mock.patch("wb_host.runner.subprocess.Popen", during):
            done = end(runner.runs[runner.start("selftest.host-sleep", body)])
        self.assertEqual((done["outcome"], len(spawned)), ("cancelled", 1))
        # The worker is gone, whether or not the file that tells one could be written.
        with mock.patch("wb_host.runner.subprocess.Popen", during), \
                mock.patch.object(runner, "_tell", side_effect=OSError(28, "full")):
            spawned.clear()
            tell_fails.append(True)
            done = end(runner.runs[runner.start("selftest.host-sleep", body)])
        self.assertEqual(done["outcome"], "cancelled")
        self.assertFalse(Path(f"/proc/{spawned[0]}").exists())

    def test_a_host_worker_that_dies_of_a_cancel_is_cancelled(self):
        from unittest import mock
        popen = subprocess.Popen

        def dies(command, *args, **kwargs):  # interrupted before its handler ran: it ends without a result
            if "wb_core.worker" in command:
                run = next(r for r in self.runner.runs.values() if not r.finished)
                threading.Timer(0.5, run.cancelled.set).start()  # it has its job by then
                command = [sys.executable, "-c", "import sys, time; sys.stdin.read(); time.sleep(1.5); sys.exit(1)"]
            return popen(command, *args, **kwargs)
        with mock.patch("wb_host.runner.subprocess.Popen", dies):
            result = self.c.submit("selftest.host-sleep", {"seconds": "20s"}).result(timeout=60)
        self.assertEqual(result.state, "cancelled")

    def test_a_cancel_the_host_did_not_take_is_sent_again(self):
        from unittest import mock
        host, asked = self.d.workbench.host, []
        cancel, start = host.cancel, host.start

        def started(command, body):
            run = start(command, body)
            self.d.workbench.cancel(body["job"])  # no host run on record yet
            return run

        def refuses_once(run):
            asked.append(run)
            if len(asked) == 1:
                raise OSError("no answer")
            return cancel(run)
        with mock.patch.object(host, "start", started), mock.patch.object(host, "cancel", refuses_once):
            result = self.c.submit("selftest.host-sleep", {"seconds": "40s"}).result(timeout=90)
        self.assertEqual(result.state, "cancelled")
        self.assertEqual(len(asked), 2)

    def test_a_cancel_as_the_run_is_started_reaches_the_runner(self):
        """The runner has the run, and the daemon's job does not know its id yet."""
        workbench, start = self.d.workbench, self.d.workbench.host.start

        def started(command, body, *args, **kwargs):
            run = start(command, body, *args, **kwargs)
            workbench.cancel(body["job"])
            return run
        other = lease.Lease(self.lock, {"pid": os.getpid(), "name": "someone", "lane": "quadrature"})
        try:
            with unittest.mock.patch.object(workbench.host, "start", started):
                result = self.c.submit("selftest.host-echo", {"text": "never"}).wait(timeout=20)
        finally:
            other.close()
        self.assertEqual(result.state, "cancelled", result.summary)

    def test_health_never_waits_for_nvidia_smi_and_keeps_the_card_it_knew(self):
        import subprocess
        from unittest import mock
        said = subprocess.CompletedProcess([], 0, "NVIDIA GeForce RTX 3060, 610.88, 12288 MiB\n", "")
        release = threading.Event()

        def hangs(*_, **__):
            release.wait(10)  # a game holds the card
            raise subprocess.TimeoutExpired("nvidia-smi", 10)

        def settled(runner):
            for _ in range(200):
                if runner._gpu_asking.acquire(blocking=False):
                    runner._gpu_asking.release()
                    return
                time.sleep(0.05)

        with mock.patch("shutil.which", return_value="nvidia-smi"), mock.patch("subprocess.run", return_value=said):
            runner = Runner(self.runner.settings, list(self.runner.modules.values()), log=lambda _: None)
            settled(runner)
            self.assertEqual(runner.health()["gpu"]["name"], "NVIDIA GeForce RTX 3060")
        runner._gpu = (time.monotonic() - 1000, runner._gpu[1])  # stale: asked again, and it hangs
        with mock.patch("shutil.which", return_value="nvidia-smi"), \
                mock.patch("subprocess.run", side_effect=hangs) as asked:
            started = time.monotonic()
            answers = [runner.health() for _ in range(5)]
            self.assertLess(time.monotonic() - started, 1.0)  # health answered while nvidia-smi hung
            self.assertEqual({a["gpu"]["driver"] for a in answers}, {"610.88"})  # the card it knew
            release.set()
            settled(runner)
            self.assertEqual(asked.call_count, 1)  # one ask at a time, however many health calls came

    def test_auth_and_host_header(self):
        import urllib.error
        import urllib.request
        url = f"http://127.0.0.1:{self.server.server_address[1]}/v1/health"
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(url, timeout=5)
        self.assertEqual(raised.exception.code, 401)
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.token,
                                                       "Host": "host.docker.internal:" + url.split(":")[2].split("/")[0]})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertTrue(json.loads(response.read())["ok"])

    def test_a_retired_routine_is_an_unknown_command_and_a_turn_holds_one_lease(self):
        for name in ("lab.prepare", "lab.play"):
            with self.assertRaises(Exception) as raised:
                self.c.submit(name, {"name": "x"})
            self.assertIn(f"unknown command '{name}'", str(raised.exception))
            self.assertNotIn("retired", str(raised.exception))
        steps = [{"id": "one", "command": "lab.prepare", "params": {"name": "x"}}]
        with self.assertRaises(Exception) as by_hand:  # a turn is plan.run's plumbing
            self.c.submit("lab.turn", {"steps": steps})
        self.assertIn("lab.turn is plumbing of plan.run and is not run directly; use plan.run", str(by_hand.exception))
        # As plan.run submits it, for one group of its steps: a child of a plan.run job.
        import time as clock
        db = self.d.workbench.db
        db.execute("INSERT INTO job (id, command, module, command_version, module_version, params, state, machine, "
                   "path_style, fresh, source, submitted) VALUES ('j_planrun', 'plan.run', 'plan', '1', '1', '{}', "
                   "'running', 'container', 'posix', 0, 'api', ?)", (clock.time(),))
        try:
            answer = self.c.request("POST", "/v1/jobs", {"command": "lab.turn", "params": {"steps": steps}},
                                    {"X-Wb-Parent": "j_planrun"})
            turn = self.c.job(answer["job"]).result(timeout=120)
        finally:
            db.execute("UPDATE job SET state = 'settled', outcome = 'ok' WHERE id = 'j_planrun'")
        self.assertEqual(turn.outcome, "usage", turn.summary)
        self.assertFalse(lease.occupied(self.lock))  # released after the refusal

    def test_a_retired_command_is_an_unknown_command_with_its_nearest_names(self):
        for name in ("lab.queue", "lab.gpu", "lab.freeze", "lab.thaw"):
            with self.assertRaises(Exception) as raised:
                self.c.submit(name, {})
            self.assertIn(f"unknown command '{name}'. Did you mean ", str(raised.exception))
            self.assertIn("(wb ls lab lists the module)", str(raised.exception))


REPO = Path(__file__).resolve().parents[1]
SHELL = r"""
import os, signal, subprocess, sys
# a plain child of the shell, which the terminal's hangup must end, and the detached turn, which must outlive it
plain = subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(30); open(sys.argv[1], 'w')", sys.argv[2]])
done = subprocess.run([sys.executable, "-m", "wb", "gpu", "run", "--detach", "--lane", "detached", "--", sys.executable,
                       "-c", "import pathlib, sys, time; time.sleep(4); pathlib.Path(sys.argv[1]).write_text('ran')",
                       sys.argv[1]], capture_output=True, text=True)
print(done.stdout, done.stderr, flush=True)
os.killpg(0, signal.SIGHUP)  # the terminal closes: every process of its group is hung up
"""


class Lanes(unittest.TestCase):
    """wb gpu's parity list: waiters served in waiting_since order, a restarted waiter keeping its place, a detached
    turn outliving its shell, a turn limit, lanes whose holder is gone cleared (a reused pid included), stuck lanes
    and leave, and a quiet taker recorded."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-lanes-"))
        self.lock, self.lanes = self.root / "gpu.lock", self.root / "coordination"
        self.order = self.root / "order.txt"
        saved = lease.COOLDOWN
        lease.COOLDOWN = 0.3
        self.addCleanup(setattr, lease, "COOLDOWN", saved)

    def command(self, label: str) -> list[str]:
        return [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(sys.argv[2] + '\\n')",
                str(self.order), label]

    def take_turn(self, lane: str) -> threading.Thread:
        thread = threading.Thread(target=lease.turn, args=(self.lock, self.lanes, lane, self.command(lane)),
                                  kwargs={"poll": 0.1, "log": lambda line: None}, daemon=True)
        thread.start()
        return thread

    def play(self, lane: str) -> threading.Thread:
        """A session's taker, as wb-host and wb play take the lease."""
        def take():
            held, mine, _ = lease.acquire(self.lock, self.lanes, note="play", job="j", cancelled=threading.Event(),
                                          lane_name=lane, poll=0.1)
            with open(self.order, "a") as stream:
                stream.write(lane + "\n")
            lease.release(held, mine, self.lanes)
        thread = threading.Thread(target=take, daemon=True)
        thread.start()
        return thread

    def held(self):
        holder = lease.Lease(self.lock, {"pid": os.getpid(), "lane": "holder", "startedUtc": lease.stamp()})
        return holder

    def release(self, holder):
        holder.close()
        lease.write_entry(self.lanes / "last-release.json", {"utc": lease.stamp(), "lane": "holder"})

    def wait_for(self, predicate, timeout=30):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(predicate())

    def served(self) -> list[str]:
        return self.order.read_text().split() if self.order.exists() else []

    def test_two_run_waiters_and_a_play_are_served_in_waiting_since_order(self):
        holder = self.held()
        threads = []
        for taker in ("run-1", "play-1", "run-2"):
            threads.append(self.play(taker) if taker.startswith("play") else self.take_turn(taker))
            self.wait_for(lambda: (self.lanes / f"{taker}.json").is_file())
            time.sleep(0.05)
        report = lease.status(self.lock, self.lanes)
        self.assertEqual(report["waiters"], ["run-1", "play-1", "run-2"])
        self.assertEqual(report["lease"]["holder"]["lane"], "holder")
        self.release(holder)
        for thread in threads:
            thread.join(60)
        self.assertEqual(self.served(), ["run-1", "play-1", "run-2"])
        self.assertEqual(lease.status(self.lock, self.lanes)["waiters"], [])

    def test_a_restarted_waiter_keeps_its_place(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        early = lease.stamp(time.time() - 120)
        lease.write_entry(self.lanes / "first.json", {"state": "waiting", "waiting_since": early, "pid": gone.pid,
                                                      "updatedUtc": lease.stamp()})
        self.assertEqual(lease.status(self.lock, self.lanes)["waiters"], [])  # its process is gone: not live
        holder = self.held()
        later = self.take_turn("later")
        self.wait_for(lambda: (self.lanes / "later.json").is_file())
        first = self.take_turn("first")  # the first request, started again
        self.wait_for(lambda: lease.read_entry(self.lanes / "first.json").get("pid") == os.getpid())
        self.assertEqual(lease.read_entry(self.lanes / "first.json")["waiting_since"], early)
        self.assertEqual(lease.status(self.lock, self.lanes)["waiters"], ["first", "later"])
        self.release(holder)
        first.join(60)
        later.join(60)
        self.assertEqual(self.served(), ["first", "later"])

    def test_a_turn_past_its_limit_is_stopped_and_the_lease_released(self):
        started = time.monotonic()
        code = lease.turn(self.lock, self.lanes, "slow", [sys.executable, "-c", "import time; time.sleep(60)"],
                          limit=1, poll=0.1, log=lambda line: None)
        self.assertNotEqual(code, 0)
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(lease.occupied(self.lock))
        self.assertEqual(lease.read_entry(self.lanes / "slow.json")["state"], "idle")

    def test_a_running_lane_whose_holder_is_gone_is_cleared_when_the_lanes_are_read(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        # Written by an older release: no pid_started, so only a pid that is not alive at all clears it.
        lease.write_entry(self.lanes / "ghost.json", {"state": "running", "pid": gone.pid, "updatedUtc": lease.stamp(),
                                                      "note": "a crashed turn"})
        told = []
        report = lease.status(self.lock, self.lanes, log=told.append)
        self.assertEqual(told, [f"cleared lane ghost: its holder (pid {gone.pid}) is gone"])
        self.assertEqual(report["cleared"], [{"lane": "ghost", "pid": gone.pid}])
        self.assertIn(f"cleared lane ghost: its holder (pid {gone.pid}) is gone", gpu.show(report))
        entry = lease.read_entry(self.lanes / "ghost.json")
        self.assertEqual((entry["state"], entry["why"]), ("idle", f"its holder (pid {gone.pid}) is gone"))
        self.assertTrue(entry["cleared"])
        self.assertEqual(report["stuck"], [])
        self.assertEqual(lease.stuck(self.lock, self.lanes), [])
        self.assertEqual(lease.status(self.lock, self.lanes)["cleared"], [])  # cleared once

    def test_a_pid_given_to_another_process_is_not_the_holder(self):
        mine = lease.started_at(os.getpid())
        if mine is None:
            self.skipTest("no /proc here: a lane cannot tell a reused pid")
        alive = {"state": "running", "pid": os.getpid(), "updatedUtc": lease.stamp()}
        lease.write_entry(self.lanes / "reused.json", dict(alive, pid_started=str(int(mine) + 1)))  # another process
        lease.write_entry(self.lanes / "holder.json", dict(alive, pid_started=mine))              # this one
        lease.write_entry(self.lanes / "older.json", dict(alive))  # no start time: a live pid is taken as the holder
        report = lease.status(self.lock, self.lanes)
        self.assertEqual([c["lane"] for c in report["cleared"]], ["reused"])
        self.assertEqual(lease.read_entry(self.lanes / "reused.json")["state"], "idle")
        self.assertEqual({n: lease.read_entry(self.lanes / f"{n}.json")["state"] for n in ("holder", "older")},
                         {"holder": "running", "older": "running"})
        ok, why = lease.may_take("mine", time.time(), lease.entries(self.lanes), 60, time.time())
        self.assertFalse(ok)  # a live lane runs
        self.assertIn(why, ("holder is running", "older is running"))

    def test_stuck_names_a_running_lane_whose_holder_is_alive_but_silent_and_leave_clears_it(self):
        old = lease.stamp(time.time() - lease.LIVE_FOR - 120)
        lease.write_entry(self.lanes / "hung.json", {"state": "running", "pid": os.getpid(), "updatedUtc": old,
                                                     "pid_started": lease.started_at(os.getpid()), "note": "hung"})
        issues = lease.stuck(self.lock, self.lanes)
        self.assertEqual([(i["lane"], i["fix"]) for i in issues], [("hung", "wb gpu leave hung")])
        self.assertIn(f"its holder (pid {os.getpid()}) is alive, but it has not beaten for", issues[0]["problem"])
        self.assertEqual(lease.read_entry(self.lanes / "hung.json")["state"], "running")  # a person decides
        lease.leave(self.lanes, "hung")
        self.assertEqual(lease.stuck(self.lock, self.lanes), [])
        self.assertEqual(lease.read_entry(self.lanes / "hung.json")["state"], "idle")

    def test_a_quiet_taker_is_recorded_in_its_lane_and_the_lease(self):
        held, mine, _ = lease.acquire(self.lock, self.lanes, note="measure", job="p_q", cancelled=threading.Event(),
                                      lane_name="play-q", poll=0.1, quiet=True)
        try:
            entry = lease.read_entry(self.lanes / "play-q.json")
            self.assertEqual((entry["state"], entry["quiet"], entry["pid"], entry["pid_started"]),
                             ("running", True, os.getpid(), lease.started_at(os.getpid())))
            report = lease.status(self.lock, self.lanes)
            self.assertTrue(report["lease"]["holder"]["quiet"])
            self.assertTrue(report["lanes"]["play-q"]["quiet"])
            self.assertIn("quiet: measure", gpu.show(report))
        finally:
            lease.release(held, mine, self.lanes)

    def test_a_waiting_lane_that_lends_its_place_lets_only_those_lanes_go_first(self):
        now = time.time()

        def waiting(ago: float, **fields) -> dict:
            return {"state": "waiting", "waiting_since": lease.stamp(now - ago), "pid": os.getpid(),
                    "updatedUtc": lease.stamp(now), **fields}
        lanes = {"play-q": waiting(90, lends_to=["workbench"]), "play-x": waiting(60), "workbench": waiting(5)}

        def may(lane: str, free_for: float = 60):
            return lease.may_take(lane, lease.parse(lanes[lane]["waiting_since"]), lanes, free_for, now)
        self.assertTrue(may("workbench")[0])  # ahead of play-x too, which asked before it: at play-q's place
        self.assertTrue(may("play-x")[1].startswith("play-q has waited since"))
        self.assertFalse(may("workbench", free_for=0)[0])  # the cooldown is everyone's
        lanes["play-early"] = waiting(120)
        self.assertTrue(may("workbench")[1].startswith("play-early has waited since"))  # no further than that place
        del lanes["play-early"]
        lease.write_entry(self.lanes / "play-q.json", lanes["play-q"])
        self.assertIn("(lets workbench go first)", gpu.show(lease.status(self.lock, self.lanes)))
        lanes["play-q"]["lends_to"] = []
        self.assertTrue(may("workbench")[1].startswith("play-q has waited since"))
        lanes["play-q"].update(lends_to=["workbench"], updatedUtc=lease.stamp(now - lease.LIVE_FOR - 1))
        self.assertTrue(may("workbench")[1].startswith("play-x has waited since"))  # a dead lender lends nothing

    def test_a_taker_keeps_the_place_it_is_given(self):
        since = time.time() - 40
        held, mine, _ = lease.acquire(self.lock, self.lanes, note="measure", job="p_q", cancelled=threading.Event(),
                                      lane_name="play-q", poll=0.1, since=since)
        try:
            self.assertEqual(lease.read_entry(self.lanes / "play-q.json")["waiting_since"], lease.stamp(since))
        finally:
            lease.release(held, mine, self.lanes)

    def test_a_lane_written_again_since_it_was_read_is_not_removed(self):
        from unittest import mock
        old = lease.stamp(time.time() - lease.FORGET_AFTER - 60)
        lease.write_entry(self.lanes / "reused.json", {"state": "idle", "pid": 0, "updatedUtc": old})
        seen = lease.entries(self.lanes)
        lease.write_entry(self.lanes / "reused.json", {"state": "waiting", "pid": os.getpid(),
                                                       "updatedUtc": lease.stamp(), "waiting_since": lease.stamp()})
        with mock.patch.object(lease, "entries", return_value=seen):  # read before the new turn wrote it
            self.assertEqual(lease.forget(self.lanes), [])
        self.assertEqual(lease.read_entry(self.lanes / "reused.json")["state"], "waiting")

    def test_a_lane_silent_a_day_is_removed_when_a_turn_ends_and_a_running_one_is_cleared_first(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        old = lease.stamp(time.time() - lease.FORGET_AFTER - 60)
        for name, state in (("old-idle", "idle"), ("old-waiting", "waiting"), ("old-running", "running")):
            lease.write_entry(self.lanes / f"{name}.json", {"state": state, "pid": gone.pid, "updatedUtc": old,
                                                            "waiting_since": old if state == "waiting" else None})
        lease.write_entry(self.lanes / "new-idle.json", {"state": "idle", "pid": gone.pid, "updatedUtc": lease.stamp()})
        self.take_turn("mine").join(30)
        names = sorted(p.stem for p in self.lanes.glob("*.json") if p.stem != "last-release")
        self.assertEqual(names, ["mine", "new-idle", "old-running"])
        # The turn read the lanes, so the running one whose holder is gone was cleared, not left for a person.
        self.assertEqual(lease.read_entry(self.lanes / "old-running.json")["state"], "idle")
        self.assertEqual(lease.stuck(self.lock, self.lanes), [])
        shown = gpu.show(lease.status(self.lock, self.lanes))
        self.assertNotIn("new-idle", shown)  # an idle lane with no live process is counted, not listed
        self.assertIn("idle lane(s) with no live process not shown (wb gpu --all)", shown)
        self.assertIn("new-idle", gpu.show(lease.status(self.lock, self.lanes), every=True))

    def test_a_detached_turn_survives_its_shell(self):
        config = self.root / "config"
        config.mkdir()
        (config / "workbench.toml").write_text(
            f"[runner]\nlab_home = '{self.root.as_posix()}'\nlease_file = '{self.lock.as_posix()}'\n"
            f"coordination_dir = '{self.lanes.as_posix()}'\n", encoding="utf-8")
        marker, plain = self.root / "detached.txt", self.root / "plain.txt"
        env = dict(os.environ, WB_CONFIG=str(config),
                   PYTHONPATH=os.pathsep.join(str(REPO / p) for p in ("sdk/python", "core", "host")))
        shell = subprocess.run([sys.executable, "-c", SHELL, str(marker), str(plain)], env=env, capture_output=True,
                               text=True, timeout=60, start_new_session=True)  # the shell leads its terminal's group
        self.assertIn('"detached":', shell.stdout, shell.stdout + shell.stderr)
        # the hangup has ended the shell and what it started; the detached turn, in a session of its own, goes on
        # write_text makes the file before it writes to it: wait for the text, not the file
        self.wait_for(lambda: marker.is_file() and marker.read_text() == "ran", timeout=60)
        self.assertEqual(marker.read_text(), "ran")
        time.sleep(1)
        self.assertFalse(plain.exists())
        self.wait_for(lambda: lease.read_entry(self.lanes / "detached.json").get("state") == "idle")
        self.assertTrue(any((self.lanes / "logs").glob("detached-*.log")))


if __name__ == "__main__":
    unittest.main()
