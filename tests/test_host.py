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

    def test_a_retired_routine_names_its_replacement_and_a_turn_holds_one_lease(self):
        for name in ("lab.prepare", "lab.play"):
            with self.assertRaises(Exception) as raised:
                self.c.submit(name, {"name": "x"})
            self.assertIn(f"{name} is retired; use vast.bundle-launch", str(raised.exception))
            self.assertIn("wb play", str(raised.exception))
        steps = [{"id": "one", "command": "lab.prepare", "params": {"name": "x"}}]
        turn = self.c.submit("lab.turn", {"steps": steps}).result(timeout=120)
        self.assertEqual(turn.outcome, "usage", turn.summary)
        self.assertFalse(lease.occupied(self.lock))  # released after the refusal

    def test_a_retired_command_answers_with_its_replacement(self):
        with self.assertRaises(Exception) as raised:
            self.c.submit("lab.queue", {})
        self.assertIn("lab.queue is retired; use wb gpu", str(raised.exception))


REPO = Path(__file__).resolve().parents[1]
SHELL = r"""
import ctypes, os, subprocess, sys
from ctypes import wintypes
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.CreateJobObjectW.restype = wintypes.HANDLE
kernel.GetCurrentProcess.restype = wintypes.HANDLE
class BASIC(ctypes.Structure):
    _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", wintypes.DWORD), ("f", ctypes.c_size_t),
                ("g", wintypes.DWORD), ("h", wintypes.DWORD)]
class EXTENDED(ctypes.Structure):
    _fields_ = [("basic", BASIC), ("io", ctypes.c_uint64 * 6), ("i", ctypes.c_size_t), ("j", ctypes.c_size_t),
                ("k", ctypes.c_size_t), ("l", ctypes.c_size_t)]
job = kernel.CreateJobObjectW(None, None)
info = EXTENDED()
info.basic.LimitFlags = 0x2000 | 0x800  # kill on close, breakaway allowed: a terminal's job
kernel.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
kernel.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(kernel.GetCurrentProcess()))
# a plain child of the shell, which the job's end must kill, and the detached turn, which must outlive it
plain = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30); open(sys.argv[1], 'w')", sys.argv[2]])
done = subprocess.run([sys.executable, "-m", "wb", "gpu", "run", "--detach", "--lane", "detached", "--", sys.executable,
                       "-c", "import pathlib, sys, time; time.sleep(4); pathlib.Path(sys.argv[1]).write_text('ran')",
                       sys.argv[1]], capture_output=True, text=True)
print(done.stdout, done.stderr, flush=True)
"""


class Lanes(unittest.TestCase):
    """wb gpu's parity list: waiters served in waiting_since order, a restarted waiter keeping its place, a detached
    turn outliving its shell, a turn limit, stuck lanes and leave."""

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

    def test_stuck_names_a_running_lane_whose_holder_is_gone_and_leave_clears_it(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        lease.write_entry(self.lanes / "ghost.json", {"state": "running", "pid": gone.pid, "updatedUtc": lease.stamp(),
                                                      "note": "a crashed turn"})
        issues = lease.stuck(self.lock, self.lanes)
        self.assertEqual([(i["lane"], i["fix"]) for i in issues], [("ghost", "wb gpu leave ghost")])
        lease.leave(self.lanes, "ghost")
        self.assertEqual(lease.stuck(self.lock, self.lanes), [])
        self.assertEqual(lease.read_entry(self.lanes / "ghost.json")["state"], "idle")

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

    def test_a_lane_silent_a_day_is_removed_when_a_turn_ends_and_a_stuck_running_one_stays(self):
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
        self.assertEqual([i["lane"] for i in lease.stuck(self.lock, self.lanes)], ["old-running"])
        shown = gpu.show(lease.status(self.lock, self.lanes))
        self.assertNotIn("new-idle", shown)  # an idle lane with no live process is counted, not listed
        self.assertIn("idle lane(s) with no live process not shown (wb gpu --all)", shown)
        self.assertIn("new-idle", gpu.show(lease.status(self.lock, self.lanes), every=True))

    @unittest.skipUnless(os.name == "nt", "a terminal's Job Object is Windows'")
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
                               text=True, timeout=60)
        self.assertIn('"left_job": true', shell.stdout, shell.stdout + shell.stderr)
        # the shell has exited and its job has killed what it started; the detached turn goes on
        # write_text makes the file before it writes to it: wait for the text, not the file
        self.wait_for(lambda: marker.is_file() and marker.read_text() == "ran", timeout=60)
        self.assertEqual(marker.read_text(), "ran")
        time.sleep(1)
        self.assertFalse(plain.exists())
        self.wait_for(lambda: lease.read_entry(self.lanes / "detached.json").get("state") == "idle")
        self.assertTrue(any((self.lanes / "logs").glob("detached-*.log")))


if __name__ == "__main__":
    unittest.main()
