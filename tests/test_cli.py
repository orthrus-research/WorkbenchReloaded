"""The CLI: parameters parsed by their schema, a queued job's wait reason, the job id at once on stderr with stdout
one envelope, and JSON from the read verbs; and one identity for jobs (j_), verbs (v_) and plays (p_) in wb jobs,
wb job, wb logs, wb cancel and wb status."""

import argparse
import contextlib
import io
import json
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO, Daemon  # noqa: E402

from wb import cli  # noqa: E402

SCHEMA = {"properties": {"names": {"type": "array", "items": {"type": "string"}}, "spec": {"type": "object"},
                         "text": {"type": "string"}}}


class Params(unittest.TestCase):
    def test_a_list_or_table_that_is_not_json_is_refused(self):
        for pair in ("names=[a,b]", "spec={broken"):
            with self.subTest(pair=pair):
                with self.assertRaises(SystemExit) as raised:
                    cli.parse_params([pair], SCHEMA)
                self.assertIn("is not JSON", str(raised.exception))

    def test_a_string_may_start_with_a_bracket_and_a_list_may_repeat_its_key(self):
        self.assertEqual(cli.parse_params(["text=[draft]"], SCHEMA), {"text": "[draft]"})
        self.assertEqual(cli.parse_params(["names=a", "names=b"], SCHEMA), {"names": ["a", "b"]})
        self.assertEqual(cli.parse_params(['names=["a","b"]'], SCHEMA), {"names": ["a", "b"]})

    def test_a_queued_job_prints_what_it_waits_for(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.print_envelope({"state": "queued", "command": "ci.run", "job": "j_X", "summary": None,
                                "waiting": {"reason": "lock ci:demo held by j_Y", "since": None}}, False)
        self.assertIn("waiting: lock ci:demo held by j_Y", out.getvalue())

    def test_a_ci_run_shows_each_checks_and_steps_peak_memory(self):
        steps = [{"name": "compile", "exitCode": 0, "seconds": 12.0, "peakRssBytes": 3 * 2**30},
                 {"name": "test", "exitCode": 0, "seconds": 30.5, "peakRssBytes": 512 * 2**20}]
        engine = {"jobs": {"build": {"status": "passed", "steps": steps, "peakRssBytes": 3 * 2**30},
                           "docs": {"status": "skipped", "reason": "needs build"},
                           "old": {"status": "passed", "steps": [{"name": "x", "exitCode": 0, "seconds": 1.0}]}}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.print_envelope({"state": "settled", "outcome": "ok", "command": "ci.run", "job": "j_X",
                                "summary": "1 passed", "data": {"engine": engine}}, False)
        lines = out.getvalue().splitlines()
        self.assertIn("  check build: passed, 42.5 s, peak 3.00 GiB", lines)
        self.assertIn("    compile: exit 0, 12.0 s, peak 3.00 GiB", lines)
        self.assertIn("    test: exit 0, 30.5 s, peak 512 MiB", lines)
        self.assertIn("    x: exit 0, 1.0 s", lines)  # a summary from before peaks were kept shows none
        self.assertFalse([line for line in lines if "check docs" in line])  # it did not run
        # ci.host-run's engine is a list: one summary per lease
        self.assertEqual(cli.check_lines({"engine": [engine, {"jobs": {}}]})[0],
                         "  check build: passed, 42.5 s, peak 3.00 GiB")

    def test_a_run_of_jobs_that_ended_alike_is_one_row_with_its_count(self):
        from wb.client import alike, folded

        def job(number, command, summary, state="settled", outcome="ok", caller=None):
            return {"job": f"j_{number}", "command": command, "state": state, "outcome": outcome, "summary": summary,
                    "caller": caller, "timings": {"submitted": f"2026-01-02T03:{number:02d}:00.000Z"}}
        rounds = [job(n, "github.runner", "the gate has no run for this runner") for n in (59, 57, 55)]
        listed = [*rounds[:2], job(56, "ci.run", "1 passed", caller="wt"), rounds[2],
                  job(54, "github.runner", "ran a check"), job(53, "selftest.echo", None, state="running", outcome=None),
                  job(52, "selftest.echo", None, state="running", outcome=None)]
        rows = folded(listed)
        self.assertEqual([(env["job"], count, since) for env, count, since in rows],
                         [("j_59", 2, "2026-01-02 03:57"), ("j_56", 1, "2026-01-02 03:56"),
                          ("j_55", 1, "2026-01-02 03:55"), ("j_54", 1, "2026-01-02 03:54"),
                          ("j_53", 1, "2026-01-02 03:53"), ("j_52", 1, "2026-01-02 03:52")])  # only settled jobs fold
        self.assertEqual(alike(2, "2026-01-02 03:57"), "  [2 alike, since 2026-01-02 03:57Z]")
        self.assertEqual(alike(1, "2026-01-02 03:56"), "")

    def test_a_round_that_found_nothing_to_do_is_left_out_and_counted(self):
        from wb.client import idle, idle_note, quiet

        def job(number, outcome="ok", data=None, state="settled"):
            return {"job": f"j_{number}", "command": "github.runner", "state": state, "outcome": outcome,
                    "data": data or {}}
        listed = [job(1, data={"leased": None, "idle": True}), job(2, data={"leased": "r1", "conclusion": "success"}),
                  job(3, data={"leased": None, "idle": True}), job(4, outcome="environment", data={"idle": True}),
                  job(5, state="running", outcome=None, data={"idle": True}), job(6, data={"idle": "yes"})]
        kept, hidden = quiet(listed)
        self.assertEqual([env["job"] for env in kept], ["j_2", "j_4", "j_5", "j_6"])  # only settled ok idle rounds
        self.assertEqual(hidden, 2)
        self.assertFalse(idle({"state": "settled", "outcome": "ok"}))
        self.assertEqual(idle_note(2, "--all"), "2 idle round(s) not shown (a schedule that found nothing to do); "
                                                "--all shows them")
        self.assertEqual(idle_note(0, "--all"), "")

    def test_a_job_row_says_when_it_was_submitted_and_how_long_it_ran(self):
        import datetime
        from wb.client import timed
        at = datetime.datetime(2026, 1, 2, 3, 0, 0, tzinfo=datetime.timezone.utc).timestamp()

        def job(state, **timings):
            return {"state": state, "timings": {name: f"2026-01-02T{value}Z" for name, value in timings.items()}}
        settled = job("settled", submitted="02:58:20.000", started="02:58:21.000", settled="02:58:21.250")
        self.assertEqual(timed(settled, at), ("1m", "0.2s"))
        self.assertEqual(timed(job("settled", submitted="02:00:00", started="02:00:00", settled="02:04:01"), at),
                         ("1h", "4m01s"))
        self.assertEqual(timed(job("running", submitted="00:00:00", started="01:58:00"), at), ("3h", "1h02m"))
        self.assertEqual(timed(job("queued", submitted="02:59:48.000"), at), ("12s", ""))  # it has not started
        self.assertEqual(timed({"state": "settled", "timings": {"submitted": "long ago"}}, at), ("", ""))
        self.assertEqual(timed({"state": "settled"}, at), ("", ""))


class Restart(unittest.TestCase):
    """wb restart and wb config reload --restart reach deploy's draining restart; nothing here restarts anything."""

    def test_restart_drains_by_default_and_now_and_wait_are_one_or_the_other(self):
        from unittest import mock
        from wb import deploy
        args = cli.build_parser().parse_args(["restart"])
        self.assertEqual((args.wait, args.now), ("10m", False))
        args = cli.build_parser().parse_args(["restart", "--wait", "20m"])
        self.assertEqual((args.wait, args.now), ("20m", False))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["restart", "--now", "--wait", "1m"])
        with mock.patch.object(deploy, "restart", return_value=0) as restart:
            args = cli.build_parser().parse_args(["restart", "--now"])
            self.assertEqual(args.function(args), 0)
        self.assertTrue(restart.call_args.args[0].now)

    def test_config_reload_restart_is_the_draining_restart_and_goes_with_reload_alone(self):
        from unittest import mock
        from wb import deploy
        with mock.patch.object(deploy, "restart", return_value=0) as restart:
            args = cli.build_parser().parse_args(["config", "reload", "--restart"])
            self.assertEqual(args.function(args), 0)
            given = restart.call_args.args[0]
            self.assertEqual((given.wait, given.now), ("10m", False))
            args = cli.build_parser().parse_args(["config", "show", "--restart"])
            with contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertEqual(args.function(args), 2)
            self.assertIn("--restart goes with reload", said.getvalue())
            self.assertEqual(restart.call_count, 1)

    def test_the_help_no_longer_says_restart_stops_jobs(self):
        parser = cli.build_parser()
        verbs = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        said = next(c.help for c in verbs._choices_actions if c.dest == "restart")
        self.assertIn("drain", said)
        self.assertIn("no new release", said)


class Verbs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon().start()
        cls.env = {"WB_URL": cls.d.client.url, "WB_TOKEN": cls.d.token}

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def wb(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                args = cli.build_parser().parse_args(list(argv))
                code = args.function(args)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return code, out.getvalue(), err.getvalue()

    def test_run_prints_the_job_id_at_once_on_stderr_and_one_envelope_on_stdout(self):
        code, out, err = self.wb("run", "selftest.echo", "text=cli", "--json")
        self.assertEqual(code, 0)
        envelope = json.loads(out)
        self.assertIn(envelope["job"], err.splitlines()[0])
        quiet = self.wb("run", "selftest.echo", "text=cli", "--json", "--quiet")
        self.assertEqual(quiet[2], "")

    def test_jobs_and_logs_give_json(self):
        self.wb("run", "selftest.echo", "text=listed", "--quiet")
        code, out, _ = self.wb("jobs", "--json", "--limit", "3")
        self.assertEqual(code, 0)
        self.assertTrue(isinstance(json.loads(out), list))
        code, out, _ = self.wb("jobs", "--limit", "1", "--command", "selftest.echo")  # a row: when, and how long
        self.assertRegex(out, r"^j_\S+  job  +\d+[smhd] ago +[\d.hms]+  settled +ok +selftest\.echo")
        code, out, _ = self.wb("logs", "--json", "-n", "5")
        self.assertEqual(code, 0)
        self.assertTrue(isinstance(json.loads(out), list))

    def test_jobs_verbs_and_plays_are_one_table_with_their_kind(self):
        from wb import activity
        self.wb("run", "selftest.echo", "text=table", "--quiet")
        self.d.client.open_activity("p_clitable", words=["play", "gtceur"], host=activity.this_host(), pid=1,
                                    note="open session s1", caller="cli-tests")
        self.d.client.open_activity("v_clitable", words=["check"], host=activity.this_host(), pid=1,
                                    caller="cli-tests")
        self.d.client.end_activity("v_clitable", code=1)
        code, out, _ = self.wb("jobs", "--limit", "50")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"(?m)^p_clitable  play  +\d+s ago +[\d.]+s  running +wb play gtceur +open session s1$")
        self.assertRegex(out, r"(?m)^v_clitable  verb  +\d+s ago +[\d.]+s  ended +exit 1 +wb check$")
        self.assertRegex(out, r"(?m)^j_\S+  job  ")
        plays = self.wb("jobs", "--kind", "play", "--limit", "50")[1]
        self.assertIn("p_clitable", plays)
        self.assertNotRegex(plays, r"(?m)^[jv]_")
        self.assertNotRegex(self.wb("jobs", "--kind", "job", "--limit", "50")[1], r"(?m)^[vp]_")
        ended = self.wb("jobs", "--state", "ended", "--limit", "50")[1]  # a verb's state: no job has it
        self.assertIn("v_clitable", ended)
        self.assertNotIn("p_clitable", ended)
        self.assertNotRegex(ended, r"(?m)^j_")
        self.assertNotIn("_clitable", self.wb("jobs", "--state", "settled", "--limit", "50")[1])
        self.assertNotIn("_clitable", self.wb("jobs", "--command", "selftest.echo", "--limit", "50")[1])
        listed = json.loads(self.wb("jobs", "--json", "--limit", "50")[1])
        self.assertIn("p_clitable", [item.get("id") for item in listed])
        code, out, _ = self.wb("status")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"running: \d+ jobs?, 0 verbs, [1-9]\d* plays?; host: ")
        self.assertIn("running_by_kind", json.loads(self.wb("status", "--json")[1]))

    def test_job_takes_any_id_and_waits_for_it(self):
        from wb import activity
        code, out, _ = self.wb("run", "selftest.echo", "text=waited", "--detach")
        job = out.strip()
        code, out, _ = self.wb("job", job, "--wait", "30s")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"ok  selftest.echo  {job}"), out)
        self.d.client.open_activity("p_clijob", words=["play"], host=activity.this_host(), pid=1, session="s9",
                                    gpu=True, output="/nowhere/s9")
        code, out, _ = self.wb("job", "p_clijob")
        self.assertEqual(code, 5)  # still going, as a job that has not settled
        self.assertTrue(out.startswith("running  play  p_clijob  wb play"), out)
        self.assertIn("  output /nowhere/s9  (wb logs p_clijob)", out)
        code, out, _ = self.wb("job", "p_clijob", "--wait", "0.2s")  # a wait that ends leaves it going
        self.assertEqual(code, 5)
        self.d.client.end_activity("p_clijob", code=0)
        code, out, _ = self.wb("job", "p_clijob", "--wait")
        self.assertEqual((code, out.splitlines()[0]), (0, "ended  play  p_clijob  wb play  (exit 0)"))
        self.assertEqual(json.loads(self.wb("job", "p_clijob", "--json")[1])["session"], "s9")
        for unknown in ("p_nothere", "v_nothere", "j_nothere"):
            with self.subTest(id=unknown):
                code, _, err = self.wb("job", unknown)
                self.assertEqual((code, err.strip()), (2, f"wb: no job, verb or play has the id {unknown}"))
        code, _, err = self.wb("job", "nothing")
        self.assertEqual(code, 2)
        self.assertIn("is no id", err)

    def test_cancel_and_logs_take_a_verbs_or_a_plays_id_on_the_host_that_started_it(self):
        import subprocess
        import tempfile
        from wb import activity
        session = Path(tempfile.mkdtemp(prefix="wb-cli-session-"))
        (session / "server-console.log").write_text("[server] one\n[server] two\n", encoding="utf-8")
        (session / "client-console.log").write_text("[client] ready\n", encoding="utf-8")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        self.d.client.open_activity("p_clihere", words=["play"], host=activity.this_host(), pid=gone.pid,
                                    pid_started="1", output=str(session))
        self.d.client.open_activity("p_clithere", words=["play"], host="another-host", pid=1, caller="someone/else")
        code, out, _ = self.wb("logs", "p_clihere", "-n", "1")
        self.assertEqual(code, 0)
        self.assertIn("server-console.log\n[server] two", out)
        self.assertNotIn("[server] one", out)
        self.assertIn("[client] ready", out)
        code, _, err = self.wb("cancel", "p_clithere")
        self.assertEqual((code, err.strip()), (3, "wb: p_clithere was started by someone/else on another-host; it can "
                                                  "only be stopped there"))
        code, _, err = self.wb("logs", "p_clithere")
        self.assertEqual(code, 3)
        self.assertIn("ran on another-host", err)
        code, _, err = self.wb("cancel", "p_clihere")  # its pid is gone, or is another process's now
        self.assertEqual(code, 3)
        self.assertIn("nothing was signalled", err)
        for verb, unknown in (("cancel", "p_nothere"), ("logs", "v_nothere"), ("logs", "j_nothere"),
                              ("cancel", "j_nothere")):
            with self.subTest(verb=verb, id=unknown):
                code, _, err = self.wb(verb, unknown)
                self.assertEqual((code, err.strip()), (2, f"wb: no job, verb or play has the id {unknown}"))

    def test_a_play_with_an_open_session_is_closed_through_it_before_it_is_interrupted(self):
        import subprocess
        import tempfile
        from wb import activity, verbs
        session = Path(tempfile.mkdtemp(prefix="wb-cli-session-"))
        commands = session / "commands.txt"
        commands.write_text("", encoding="utf-8")
        # A stand-in for wb play: it ends when its session reads 'session close', as an open session does.
        play = subprocess.Popen([sys.executable, "-c", "import sys, time\nfrom pathlib import Path\n"
                                 "while 'session close' not in Path(sys.argv[1]).read_text(): time.sleep(0.05)\n",
                                 str(commands)])
        self.addCleanup(play.kill)
        self.d.client.open_activity("p_cliclose", words=["play"], host=activity.this_host(), pid=play.pid,
                                    pid_started=verbs.started_at(play.pid), output=str(session))
        code, out, _ = self.wb("cancel", "p_cliclose")
        self.assertEqual((code, out.strip()), (0, "p_cliclose closed through its session"))
        self.assertEqual(commands.read_text(encoding="utf-8"), "session close\n")
        self.assertEqual(play.wait(10), 0)  # it ended by itself: no signal reached it

    def test_show_wait_and_prune_are_gone_and_left_out_of_help(self):
        verbs = cli.build_parser()._subparsers._group_actions[0].choices
        for old in ("show", "wait", "prune"):
            self.assertNotIn(old, verbs)
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
                cli.main([old, "j_1"])
            self.assertEqual(stopped.exception.code, 2, old)
            self.assertIn(f"invalid choice: '{old}'", err.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["--help"])
        self.assertNotRegex(out.getvalue(), r"(?m)^ +(show|wait|prune) ")
        self.assertIn("wb job ", cli.__doc__)

    def test_the_hints_name_wb_job(self):
        code, _, err = self.wb("run", "selftest.echo", "text=hint")
        self.assertRegex(err.splitlines()[0], r"^wb: j_\S+  selftest\.echo  \(wb job j_\S+\)$")

    def test_ls_leaves_plumbing_out_unless_all(self):
        code, out, _ = self.wb("ls")
        self.assertEqual(code, 0)
        names = {line.split()[1] for line in out.splitlines() if line.startswith(("active", "inactive"))}
        self.assertIn("ci.run", names)
        for name in ("selftest.echo", "ci.gate", "github.runner"):
            self.assertNotIn(name, names)
        code, out, _ = self.wb("ls", "--all", "selftest")
        self.assertEqual(code, 0)
        self.assertIn(" selftest.echo ", out)
        listed = json.loads(self.wb("ls", "--all", "--json")[1])
        self.assertIn("ci.gate", [item["name"] for item in listed])

    def test_an_unknown_command_names_the_closest_and_wb_ls(self):
        code, _, err = self.wb("run", "ci.stats")
        self.assertEqual(code, 2)
        self.assertEqual(err.strip(), "wb: unknown command 'ci.stats'. Did you mean ci.status? (wb ls ci lists the module)")


    def test_a_caller_label_is_kept_and_filters_jobs(self):
        os.environ["WB_CALLER"] = "session-a"
        try:
            code, out, _ = self.wb("run", "selftest.echo", "text=mine", "--json", "--quiet")
            self.assertEqual(json.loads(out)["caller"], "session-a")
            code, out, _ = self.wb("jobs", "--mine", "--json")
            self.assertTrue(json.loads(out) and all(j["caller"] == "session-a" for j in json.loads(out)))
            code, out, _ = self.wb("job", "--json")
            self.assertEqual(json.loads(out)["caller"], "session-a")
        finally:
            os.environ.pop("WB_CALLER", None)

    def test_without_wb_caller_a_job_is_labelled_with_the_worktree_it_came_from(self):
        saved, here = os.environ.pop("WB_CALLER", None), os.getcwd()
        os.chdir(REPO / "sdk")  # a folder inside the worktree: the label is the worktree's
        try:
            code, out, _ = self.wb("run", "selftest.echo", "text=labelled", "--json", "--quiet")
            label = json.loads(out)["caller"]
            self.assertEqual(label, "/".join(part for part in (REPO.parent.name, REPO.name) if part))
            code, out, _ = self.wb("jobs", "--mine", "--json")
            self.assertTrue(json.loads(out) and all(j["caller"] == label for j in json.loads(out)))
        finally:
            os.chdir(here)
            if saved is not None:
                os.environ["WB_CALLER"] = saved

    def test_a_folder_named_outside_latin_1_still_labels_its_jobs(self):
        import tempfile
        saved, here = os.environ.pop("WB_CALLER", None), os.getcwd()
        folder = Path(tempfile.mkdtemp(prefix="wb-label-")) / "\u0141ukasz" / "proj"
        folder.mkdir(parents=True)
        os.chdir(folder)
        try:
            code, out, _ = self.wb("run", "selftest.echo", "text=labelled", "--json", "--quiet")
            self.assertEqual((code, json.loads(out)["caller"]), (0, "\\u0141ukasz/proj"))
        finally:
            os.chdir(here)
            if saved is not None:
                os.environ["WB_CALLER"] = saved

    def test_doctor_is_a_verb_status_doctor_its_alias_and_migration_asks_the_daemon_only_for_old_names(self):
        from unittest import mock
        from wb import doctor
        seen = []

        def main(args, workspace=None, daemon=None, settings=None, uses=None):
            seen.append((bool(getattr(args, "migration", False)), bool(getattr(args, "prose", False)),
                         (daemon or {}).get("version"), uses))
            return 0
        self.d.workbench.note_shim("ci.store-refill", "worker/a", "store.refill")
        with mock.patch.object(doctor, "main", side_effect=main):
            for argv in (["doctor"], ["status", "--doctor"], ["doctor", "--migration", "--prose"]):
                self.assertEqual(self.wb(*argv)[0], 0, argv)
        version = self.d.client.health()["version"]
        self.assertEqual([s[:3] for s in seen], [(False, False, version), (False, False, version), (True, True, None)])
        self.assertEqual([s[3] for s in seen[:2]], [None, None])
        self.assertEqual([(u["name"], u["uses"], u["last_by"]) for u in seen[2][3]],
                         [("ci.store-refill", 1, "worker/a")])
        args = cli.build_parser().parse_args(["setup", "--stubs"])
        self.assertTrue(args.stubs and not args.yes)

    def test_wb_dev_runs_the_working_tree_on_purpose_past_the_version_handshake(self):
        from unittest import mock
        from wb import WbError, client
        saved = os.getcwd()
        os.chdir(REPO)
        try:
            with mock.patch.object(client, "_COMMIT", ["0" * 40]), mock.patch.dict(os.environ, {}):
                os.environ.pop("WB_DEV", None)
                with self.assertRaises(WbError) as raised:  # a CLI on other code than the daemon's
                    self.wb("run", "selftest.echo", "text=refused", "--quiet")
                self.assertIn("wb dev", str(raised.exception))
                code, out, _ = self.wb("dev", "run", "selftest.echo", "text=dev", "--json", "--quiet")
                self.assertEqual((code, json.loads(out)["outcome"]), (0, "ok"))
                self.assertEqual(os.environ.get("WB_DEV"), "1")
        finally:
            os.chdir(saved)


class SessionVerb(unittest.TestCase):
    """wb session: a session by its id, its state read against its holder, and the lines it reads written whole."""

    def setUp(self):
        import tempfile
        from wb import session as sessions
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name) / "sessions"
        self.root.mkdir()

        class Host:  # the lab's settings as wb play's Host gives them
            def context(host, job, command, params, folder, printer=None):
                from wb_core.module import Context
                return Context({"job": job, "command": command, "module": "lab", "params": params,
                                "work": str(folder / "work"), "out": str(folder / "out"),
                                "module_config": {"sessions": str(self.root)}, "lab": {}}, lambda event: None)
        self.sessions = sessions.Sessions(root=self.root, host=Host())
        self.verb = sessions

    def make(self, ident: str, kind: str = "open", state: str = "running", holder=None, commands: bool = True,
             **extra) -> Path:
        from wb import verbs
        folder = self.root / ident
        (folder / "channel" / "responses").mkdir(parents=True)
        holder = holder if holder is not None else {"pid": os.getpid(), "started": verbs.started_at(os.getpid()),
                                                     "host": __import__("socket").gethostname()}
        instance = Path(self.folder.name) / "instances" / ident
        (instance / "client").mkdir(parents=True)
        record = {"id": ident, "kind": kind, "state": state, "started": "2026-12-19T10:15:00+00:00", "ended": None,
                  "job": "p_" + ident.replace("-", ""), "holder": holder,
                  "instance": {"name": "game", "path": str(instance), "template": "k", "receipt_sha256": "r"},
                  "launch": {"project": "game", "launch": "default", "commit": "a" * 40, "sha256": "l"},
                  "inputs": {"desktop": None}, "channel": {"requests": []}, **extra}
        (folder / "session.json").write_text(json.dumps(record), encoding="utf-8")
        if commands:
            (folder / "commands.txt").write_text("", encoding="utf-8")
        return folder

    def run_verb(self, *words) -> tuple[int, str, str]:
        args = cli.build_parser().parse_args(["session", *words])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            action = args.action or "list"
            try:
                code = getattr(self.verb, {"list": "listing"}.get(action, action))(args, self.sessions)
            except self.verb.Refused as error:
                print(f"wb: refused: {error}", file=sys.stderr)
                code = 2
        return code, out.getvalue(), err.getvalue()

    def gone_pid(self) -> int:
        import subprocess
        done = subprocess.Popen([sys.executable, "-c", "pass"])
        done.wait()
        return done.pid

    def test_the_list_names_each_sessions_state_and_one_whose_holder_is_gone_is_lost(self):
        self.make("20261219-101500-aaaaaa")
        self.make("20261219-101400-bbbbbb", holder={"pid": self.gone_pid(), "started": "1", "host":
                                                    __import__("socket").gethostname()})
        self.make("20261219-101300-cccccc", kind="tour", state="ended")
        code, out, _ = self.run_verb()
        self.assertEqual(code, 0)
        rows = {line.split()[0]: line.split() for line in out.splitlines()[1:]}
        self.assertEqual(rows["20261219-101500-aaaaaa"][1:4], ["open", "game", "running"])
        self.assertEqual(rows["20261219-101400-bbbbbb"][3], "lost")
        self.assertIn("(gone)", out)
        self.assertEqual(rows["20261219-101300-cccccc"][1:4], ["tour", "game", "ended"])
        for n in range(12):
            self.make(f"20261218-1000{n:02d}-dddddd", state="ended")
        code, out, _ = self.run_verb()
        self.assertIn("... and 4 older (wb session --all)", out)  # the running two, and the newest ten that ended
        self.assertIn("20261219-101500-aaaaaa", out)
        code, out, _ = self.run_verb("--all")
        self.assertNotIn("older", out)
        self.assertEqual(len(out.splitlines()), 16)

    def test_show_reads_session_json_in_a_few_lines(self):
        ident = "20261219-101500-aaaaaa"
        self.make(ident, kind="tour", progress={"views": 5, "captured": 2, "last": "east"},
                  world={"from": "instance", "label": None, "written_by": "c" * 64, "writer_mismatch": True,
                         "writer": {"sha256": "d" * 64}},
                  failure={"summary": "the client exited 1", "line": "Description: boom", "next": "read it"})
        code, out, _ = self.run_verb("show", ident)
        self.assertEqual(code, 0)
        self.assertIn(f"session   {ident}  (tour, running)", out)
        self.assertIn("tour      2 of 5 views captured (last: east)", out)
        self.assertIn("written by cccccccccccc, this build is dddddddddddd", out)
        self.assertIn("FAILED    the client exited 1", out)
        self.assertIn(f"reach     wb session send {ident} ACTION [JSON]", out)
        code, out, _ = self.run_verb("show", ident, "--json")
        self.assertEqual(json.loads(out)["state_now"], "running")
        code, _, err = self.run_verb("show", "20261219-101500-ffffff")
        self.assertEqual(code, 2)
        self.assertIn("no session 20261219-101500-ffffff", err)

    def test_console_and_close_append_the_lines_an_open_session_reads(self):
        ident = "20261219-101500-aaaaaa"
        folder = self.make(ident)
        self.assertEqual(self.run_verb("console", ident, "time set day")[0], 0)
        self.assertEqual(self.run_verb("close", ident)[0], 0)
        self.assertEqual((folder / "commands.txt").read_text(), "time set day\nsession close\n")
        for line, says in (("session close", "wb session close"), ("client status", "wb session send"),
                           ("two\nlines", "one line")):
            code, _, err = self.run_verb("console", ident, line)
            self.assertEqual(code, 2)
            self.assertIn(says, err)
        tour = "20261219-101400-bbbbbb"
        self.make(tour, kind="tour", commands=False)
        code, _, err = self.run_verb("close", tour)
        self.assertEqual(code, 2)
        self.assertIn(f"a tour session, which reads no close: it ends by itself (wb cancel p_{tour.replace('-', '')}",
                      err)
        lost = "20261219-101300-cccccc"
        self.make(lost, holder={"pid": self.gone_pid(), "started": "1", "host": __import__("socket").gethostname()})
        code, _, err = self.run_verb("console", lost, "say hi")
        self.assertEqual(code, 2)
        self.assertIn("is lost", err)

    def test_a_verb_that_names_an_open_session_uses_it_and_says_when_it_was_about_to_give_up_the_card(self):
        ident = "20261219-101500-aaaaaa"
        folder = self.make(ident, idle={"gives_up": True, "held": False,
                                        "warned": {"at": "now", "for": ["wb play riven:default driver"]}})
        for words in (["show", ident], ["show", ident, "--json"], ["console", ident, "list"], ["hold", ident]):
            with self.subTest(words=words):
                (folder / "touched").unlink(missing_ok=True)
                code, _, err = self.run_verb(*words)
                self.assertEqual(code, 0)
                self.assertTrue((folder / "touched").is_file())
                self.assertIn("was about to give the graphics card to wb play riven:default driver", err)
        self.assertEqual(self.run_verb("hold", ident, "--off")[0], 0)
        self.assertEqual((folder / "commands.txt").read_text(), "list\nsession hold\nsession unhold\n")

    def test_a_session_that_gave_up_the_card_says_who_has_it_and_that_its_world_is_kept(self):
        ident = "20261219-101500-aaaaaa"
        released = {"at": "2026-12-26T10:00:00+00:00", "idle_s": 121.0, "for": ["wb play riven:default driver"]}
        folder = self.make(ident, state="ended", released=released, world={"from": "instance", "kept": "main"})
        for words in (["console", ident, "list"], ["send", ident, "status"], ["close", ident], ["hold", ident]):
            with self.subTest(words=words):
                code, _, err = self.run_verb(*words)
                self.assertEqual(code, 2)
                self.assertIn("gave up the graphics card at 2026-12-26T10:00:00+00:00, after 121 s without use, to wb "
                              "play riven:default driver; its world is kept as main", err)
        self.assertEqual((folder / "commands.txt").read_text(), "")
        self.assertIn("released  session", self.run_verb("show", ident)[1])

    def test_a_session_whose_play_ended_while_it_gave_up_the_card_is_lost_and_its_world_is_not_called_kept(self):
        ident = "20261219-101500-aaaaaa"
        self.make(ident, released={"at": "now", "idle_s": 121.0, "for": ["another"]},
                  holder={"pid": self.gone_pid(), "started": "1", "host": __import__("socket").gethostname()})
        for words in (["console", ident, "list"], ["send", ident, "status"], ["close", ident], ["hold", ident]):
            with self.subTest(words=words):
                code, _, err = self.run_verb(*words)
                self.assertEqual(code, 2)
                self.assertIn("is lost", err)
                self.assertNotIn("world", err)
        shown = self.run_verb("show", ident)[1]
        self.assertIn("whether its world was kept is not known", shown)
        self.assertNotIn("saved and kept", shown)

    def test_reading_a_live_plays_logs_uses_its_session_on_this_host_only(self):
        from wb import activity
        here, there = activity.this_host(), "another-host"
        for number, (changes, host, used) in enumerate((
                ({}, here, True), ({"state": "ended"}, here, False), ({"kind": "tour"}, here, False),
                ({}, there, False), ({}, None, False))):
            with self.subTest(changes=changes, host=host):
                folder = self.make(f"20261219-10150{number}-aaaaaa", **changes)
                play = {"id": f"p_logs{number}", "output": str(folder), "host": host}
                try:
                    activity.log_text(play)
                except activity.Refused:
                    self.assertEqual(host, there)
                self.assertIs((folder / "touched").is_file(), used)
        bare = Path(self.folder.name) / "bare"  # a play whose session has no record yet
        bare.mkdir()
        self.assertIn("no session log yet", activity.log_text({"id": "p_bare", "output": str(bare), "host": here}))
        self.assertEqual(list(bare.iterdir()), [])

    def test_a_line_that_came_as_the_session_gave_up_the_card_is_not_called_sent(self):
        ident = "20261219-101500-aaaaaa"
        folder = self.make(ident)
        whole = self.verb.append

        def late(path, line):  # the session gave up the card between this verb's look and its line
            whole(path, line)
            record = json.loads((folder / "session.json").read_text(encoding="utf-8"))
            record["released"] = {"at": "now", "idle_s": 120.0, "for": ["another"]}
            (folder / "session.json").write_text(json.dumps(record), encoding="utf-8")
        self.addCleanup(setattr, self.verb, "append", whole)
        self.verb.append = late
        code, out, err = self.run_verb("console", ident, "list")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("to another; its world is saved", err)

    def test_requests_to_an_open_session_go_through_its_commands_file_and_take_turns(self):
        import threading
        import time
        from wb_lab import channel as channels
        ident = "20261219-101500-aaaaaa"
        folder = self.make(ident)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def relay():  # an open session: reads client lines, sends them one at a time, its fixture answers
            done = 0
            while not stop.is_set():
                lines = (folder / "commands.txt").read_text().splitlines()
                for line in lines[done:]:
                    request = channels.parse(line[len("client "):])
                    time.sleep(0.05)
                    answer = folder / "channel" / "responses" / f"{request['id']}.json"
                    answer.write_text(json.dumps({"ok": request["action"] != "fail", "result": request,
                                                  "error": "asked to fail"}))
                done = len(lines)
                time.sleep(0.01)
        threading.Thread(target=relay, daemon=True).start()
        codes = {}

        def send(n):  # four senders at once (stdout is one for the process: read the answers together below)
            args = cli.build_parser().parse_args(["session", "send", ident, "echo", json.dumps({"n": n}), "--json"])
            codes[n] = self.verb.send(args, self.sessions)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            threads = [threading.Thread(target=send, args=(n,)) for n in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(codes, {n: 0 for n in range(4)})
        answered = sorted(int(n) for n in re.findall(r'"n": (\d+)', out.getvalue()))
        self.assertEqual(answered, [0, 1, 2, 3])  # each its own answer, once
        lines = (folder / "commands.txt").read_text().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(all(line.startswith('client {"') and line.endswith("}") for line in lines))  # whole lines
        code, out, _ = self.run_verb("send", ident, "fail")
        self.assertEqual(code, 1)
        self.assertIn("fail: not ok: asked to fail", out)
        code, _, err = self.run_verb("send", ident, "echo", "[1]")
        self.assertEqual(code, 2)
        self.assertIn("is not a JSON object", err)

    def test_a_tour_sessions_request_goes_to_its_channel_and_one_to_the_agent_to_its_clients_inbox(self):
        import threading
        import time
        ident = "20261219-101500-aaaaaa"
        folder = self.make(ident, kind="tour", commands=False)
        record = json.loads((folder / "session.json").read_text())
        client = Path(record["instance"]["path"]) / "client"
        stop = threading.Event()
        self.addCleanup(stop.set)

        def fixture_and_agent():
            while not stop.is_set():
                request = folder / "channel" / "request.json"
                if request.exists():
                    query = json.loads(request.read_text())
                    request.unlink()
                    (folder / "channel" / "responses" / f"{query['id']}.json").write_text(
                        json.dumps({"ok": True, "result": {"fixture": query["action"]}}))
                for asked in sorted((client / "wb-inbox").glob("*.json")) if (client / "wb-inbox").is_dir() else []:
                    body = json.loads(asked.read_text())
                    (client / "wb-outbox").mkdir(exist_ok=True)
                    (client / "wb-outbox" / asked.name).write_text(json.dumps({"ok": True, "result": {
                        "agent": body["action"]}}))
                    asked.unlink()
                time.sleep(0.02)
        threading.Thread(target=fixture_and_agent, daemon=True).start()
        code, out, err = self.run_verb("send", ident, "status", "--timeout", "10")
        self.assertEqual(code, 0, err)
        self.assertIn('"fixture": "status"', out)
        code, out, err = self.run_verb("send", ident, "--agent", "screenshot", '{"name": "a.png"}', "--timeout", "10")
        self.assertEqual(code, 0, err)
        self.assertIn('"agent": "screenshot"', out)

    def test_keep_keeps_the_session_as_lab_keep_does(self):
        ident = "20261219-101500-aaaaaa"
        folder = self.make(ident, state="ended")
        code, out, _ = self.run_verb("keep", ident, "--reason", "cited in the report")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((folder / "kept.json").read_text())["reason"], "cited in the report")

    def test_a_drivers_arguments_are_the_words_after_the_double_dash(self):
        from wb import play
        self.assertEqual(play.split_driver_args(["play", "game", "--driver", "d", "--", "a", "--fast", "--"]),
                         (["play", "game", "--driver", "d"], ["a", "--fast", "--"]))
        self.assertEqual(play.split_driver_args(["play", "game"]), (["play", "game"], None))
        self.assertEqual(play.split_driver_args(["run", "x", "--", "y"]), (["run", "x", "--", "y"], None))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["play", "game", "--", "a"]), 2)
        self.assertIn("give --driver NAME", err.getvalue())


class OldVerbs(unittest.TestCase):
    """An old name the CLI still serves (none since 0.1.0; the machinery stays for the next rename) says what it is
    now and is counted."""

    class Counter:
        def __init__(self, fails=False):
            self.seen, self.fails = [], fails

        def shim_used(self, name, instead=""):
            if self.fails:
                raise OSError("Workbench is not reachable")
            self.seen.append((name, instead))
            return True

    def test_a_use_is_said_and_counted_unless_counting_is_off(self):
        from unittest import mock
        from wb import shims
        counter = self.Counter()
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"WB_SHIM_COUNT": "1"}), contextlib.redirect_stderr(err):
            shims.used("wb old", "wb new", "wb old is now wb new", client=counter)
        self.assertEqual(counter.seen, [("wb old", "wb new")])
        self.assertEqual(err.getvalue(), "wb: wb old is now wb new\n")
        quiet = self.Counter()
        with mock.patch.dict(os.environ, {"WB_SHIM_COUNT": "0"}), contextlib.redirect_stderr(io.StringIO()):
            shims.used("wb old", "wb new", "wb old is now wb new", client=quiet)
        self.assertEqual(quiet.seen, [])
        with mock.patch.dict(os.environ, {"WB_SHIM_COUNT": "1"}), contextlib.redirect_stderr(io.StringIO()):
            shims.used("wb old", "wb new", client=self.Counter(fails=True))  # no daemon: uncounted, no error


class StatusGpu(unittest.TestCase):
    """wb status names the card, its driver, memory and PCIe link and the lease, as lab.gpu did."""

    def test_the_card_and_the_lease_as_the_host_runner_saw_them(self):
        host = {"commit": "c" * 40, "lease": {"held": True, "by": "measure"},
                "gpu": {"name": "NVIDIA GeForce RTX 3060", "driver": "610.88", "memory": "12288 MiB",
                        "pcie": "gen4 x16"}}
        self.assertEqual(cli.gpu_line(host), "  gpu: NVIDIA GeForce RTX 3060, driver 610.88, 12288 MiB, PCIe gen4 "
                                             "x16; lease held by measure (wb gpu shows its lanes)")
        self.assertEqual(cli.gpu_line({"gpu": None, "lease": {"held": False}}),
                         "  gpu: none seen on the host (no nvidia-smi, or not asked yet); lease free")
        self.assertIsNone(cli.gpu_line({"error": "no answer"}))
        self.assertIsNone(cli.gpu_line({}))


class StoreWords(unittest.TestCase):
    """wb store's first word is its action (show, path, add); another first word is refused, naming the actions."""

    class Found:  # the projects a workspace registers, by name
        def __init__(self, *names):
            self.names = names

        def projects(self):
            return {name: object() for name in self.names}

    def action(self, workspace, *argv):
        from wb import store
        args = cli.build_parser().parse_args(["store", *argv])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            found = store._action(workspace, args)
        return found, err.getvalue()

    def test_the_first_word_is_the_action_and_another_is_refused(self):
        plain = self.Found("cubature")
        self.assertEqual(self.action(plain), (("show", []), ""))  # bare wb store is show
        self.assertEqual(self.action(plain, "show", "cubature", "HEAD~1"), (("show", ["cubature", "HEAD~1"]), ""))
        self.assertEqual(self.action(plain, "path", "cubature", "HEAD", "mod"),
                         (("path", ["cubature", "HEAD", "mod"]), ""))
        from wb.workspace import WorkspaceError
        with self.assertRaises(WorkspaceError) as refused:
            self.action(plain, "cubature", "HEAD")
        self.assertEqual(str(refused.exception), "cubature is no action of wb store (show, path, add); a project's "
                                                 "Store is wb store show cubature HEAD")

    def test_a_project_named_like_an_action_is_warned_of_and_shown_by_show(self):
        named = self.Found("add", "path")
        for word in ("add", "path"):
            with self.subTest(word=word):
                found, said = self.action(named, word, "x")
                self.assertEqual(found[0], word)
                self.assertIn(f"a project is named {word}, and wb store {word} is the action: its Store is "
                              f"wb store show {word}", said)
        self.assertEqual(self.action(named, "show", "add"), (("show", ["add"]), ""))

    def test_seeding_words_belong_to_add(self):
        from unittest import mock
        from wb import store
        err = io.StringIO()
        with mock.patch.object(store, "Workspace", lambda: self.Found()), contextlib.redirect_stderr(err):
            code = store.main(cli.build_parser().parse_args(["store", "show", "--reason", "why"]))
        self.assertEqual(code, 2)
        self.assertIn("--as, --source and --reason are wb store add's", err.getvalue())


class Dev(unittest.TestCase):
    """wb dev: the working tree's own CLI, found from the folder you stand in."""

    def setUp(self):
        import subprocess
        import tempfile
        self.folder = tempfile.TemporaryDirectory()
        self.tree = Path(self.folder.name) / "wb-topic"
        for name in ("sdk/python/wb/cli.py", "core/wb_core/__init__.py"):
            (self.tree / name).parent.mkdir(parents=True, exist_ok=True)
            (self.tree / name).write_text("", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.tree)], check=True)
        self.saved = os.getcwd()

    def tearDown(self):
        os.chdir(self.saved)
        self.folder.cleanup()

    def test_the_tree_is_a_workbench_checkout_or_worktree_and_nothing_else(self):
        self.assertEqual(cli.dev_tree(self.tree / "sdk").resolve(), self.tree.resolve())
        self.assertEqual(cli.dev_tree(REPO / "tests").resolve(), REPO.resolve())
        other = Path(self.folder.name) / "other"
        other.mkdir()
        import subprocess
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.assertIsNone(cli.dev_tree(other))

    def test_another_working_tree_runs_its_own_cli_with_wb_dev_set(self):
        import subprocess
        from unittest import mock
        real, started = subprocess.run, []

        def run(command, **kwargs):  # git answers for real; the working tree's CLI is only recorded
            if command[0] == "git":
                return real(command, **kwargs)
            started.append((command, kwargs["env"]))
            return subprocess.CompletedProcess(command, 0)

        os.chdir(self.tree)
        with mock.patch("subprocess.run", side_effect=run), mock.patch.object(cli, "main") as in_process, \
                mock.patch.dict(os.environ, {}):
            args = cli.build_parser().parse_args(["dev", "status", "--json"])
            self.assertEqual(args.function(args), 0)
        in_process.assert_not_called()  # not this CLI: the tree's own
        [(command, env)] = started
        self.assertEqual(command[1:], ["-m", "wb", "status", "--json"])
        self.assertEqual((env["WB_DEV"], Path(env["WB_REPO"]).resolve()), ("1", self.tree.resolve()))
        self.assertEqual(Path(env["PYTHONPATH"].split(os.pathsep)[0]).resolve(),
                         (self.tree / "sdk" / "python").resolve())

    def test_no_verb_is_a_usage_error(self):
        args = cli.build_parser().parse_args(["dev"])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(args.function(args), 2)


if __name__ == "__main__":
    unittest.main()
