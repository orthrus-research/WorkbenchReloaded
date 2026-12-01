"""A project's code as the step user beyond ci.run's steps: the core's step user (wb_core.steps) and the engine's held
to one prefix, the engine's CLI and the build receipt told the step user by ORTHRUS_STEP_USER (and keeping its own git
off the steps' home), Python environments built by the step user and then Workbench's, and lab.server, runs.at-commit,
probe and world's sampler starting their code as the step user. The step user is stood in for here; the real one is
tests/test_step_user.py's, in a container."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO  # noqa: E402

for folder in ("modules/tools/src", "modules/tools", "modules/lab", "modules/runs", "modules/probe", "modules/world"):
    sys.path.insert(0, str(REPO / folder))

from orthrus_tools import actions, receipt  # noqa: E402
from wb_core import environments, steps  # noqa: E402

REAL_RUN = subprocess.run
SETPRIV = "/usr/bin/setpriv"
STEP_ENV = {"WB_STEP_UID": "1100", "WB_STEP_GID": "1100", "WB_STEPS_DIR": "/var/lib/wb-steps"}


def git(cwd, *args):
    return REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd, check=True,
                    capture_output=True, text=True).stdout.strip()


class TheStepUser(unittest.TestCase):
    def setUp(self):
        steps._taken = None  # a job takes its user once; each test is a job of its own
        self.addCleanup(setattr, steps, "_taken", None)

    def test_only_a_posix_container_with_the_entrypoints_variables_has_one(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in (*STEP_ENV, "WB_STEP_UIDS"):
                os.environ.pop(key, None)
            self.assertIsNone(steps.user())
        # an older image's one user, for every run, as it was
        with mock.patch.dict(os.environ, STEP_ENV), mock.patch.object(steps.os, "name", "posix"):
            os.environ.pop("WB_STEP_UIDS", None)
            self.assertEqual(steps.user(), steps.StepUser(1100, 1100, Path("/var/lib/wb-steps"), 1100))
        steps._taken = None
        with mock.patch.dict(os.environ, STEP_ENV), mock.patch.object(steps.os, "name", "nt"):
            self.assertIsNone(steps.user())

    def test_a_pool_hands_each_job_a_user_and_a_group_of_its_own(self):
        self.assertEqual(steps.pool({"WB_STEP_UIDS": "1101-1104"}), [1101, 1102, 1103, 1104])
        self.assertEqual(steps.pool({"WB_STEP_UIDS": "1101"}), [1101])
        self.assertIsNone(steps.pool({}))
        from wb_core.module import EnvironmentProblem
        for bad in ("a-b", "0-3", "5-2"):
            with self.assertRaises(EnvironmentProblem, msg=bad):
                steps.pool({"WB_STEP_UIDS": bad})
        taken = steps.StepUser(1101, 1101, Path("/s"), 1100)
        pooled = {"WB_STEP_UIDS": "1101-1104", "WB_STEP_GID": "1100", "WB_STEPS_DIR": "/s"}
        with mock.patch.dict(os.environ, pooled), mock.patch.object(steps.os, "name", "posix"), \
                mock.patch.object(steps, "take", return_value=taken) as take:
            self.assertEqual(steps.user(), taken)
            self.assertEqual(steps.user(), taken, "a job asks once and keeps its user")
            take.assert_called_once_with(Path("/s"), [1101, 1102, 1103, 1104], 1100)
        self.assertEqual(taken.engine_user, (1101, 1101, 1100))
        self.assertEqual(steps.StepUser(1100, 1100, Path("/s"), 1100).engine_user, (1100, 1100))

    def test_what_a_run_before_left_running_as_a_user_is_found_by_its_uid(self):
        proc = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, proc, True)
        for pid, uid in ((10, 1101), (11, 1000), (12, 1101), (13, 1102)):
            (proc / str(pid)).mkdir()
            (proc / str(pid) / "status").write_text(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n",
                                                     encoding="ascii")
        (proc / "self").mkdir()
        self.assertEqual(sorted(steps.processes_of(1101, proc)), [10, 12])
        self.assertEqual(steps.processes_of(1200, proc), [])

    @unittest.skipUnless(os.name == "posix", "the pool's locks are POSIX file locks")
    def test_a_taken_user_is_not_taken_again_and_its_leftovers_are_stopped(self):
        area = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, area, True)
        killed = []
        with mock.patch.object(steps, "processes_of", side_effect=lambda uid, proc=None: [uid * 10]):
            first = steps.take(area, [1101, 1102], 1100, wait=0, kill=lambda pid, sig: killed.append(pid))
            second = steps.take(area, [1101, 1102], 1100, wait=0, kill=lambda pid, sig: killed.append(pid))
        self.assertEqual((first.uid, first.gid, first.group, second.uid), (1101, 1101, 1100, 1102))
        self.assertEqual(killed, [11010, 11020])
        from wb_core.module import EnvironmentProblem
        with self.assertRaises(EnvironmentProblem):
            steps.take(area, [1101, 1102], 1100, wait=0)
        self.assertEqual(oct((area / "pool").stat().st_mode & 0o777), "0o700")

    def test_the_core_and_the_engine_drop_to_the_step_user_the_same_way(self):
        step = steps.StepUser(1100, 1100, Path("/s"))
        with mock.patch.object(steps.shutil, "which", return_value=SETPRIV), \
                mock.patch.object(actions.shutil, "which", return_value=SETPRIV):
            self.assertEqual(steps.prefix(step), [*actions.step_prefix((1100, 1100)), "sh", "-c", steps.UMASK, "sh"])
            pooled = steps.StepUser(1101, 1101, Path("/s"), 1100)
            self.assertEqual(steps.prefix(pooled),
                             [*actions.step_prefix((1101, 1101, 1100)), "sh", "-c", steps.UMASK, "sh"])
            self.assertIn("--groups=1100", steps.prefix(pooled))
            self.assertIn("--clear-groups", steps.prefix(step))
            self.assertEqual(steps.command(["java", "-jar", "x.jar"], step)[-3:], ["java", "-jar", "x.jar"])
        self.assertEqual(steps.command(["java"], None), ["java"])
        from wb_core.module import EnvironmentProblem
        with mock.patch.object(steps.shutil, "which", return_value=SETPRIV), self.assertRaises(EnvironmentProblem):
            steps.prefix(steps.StepUser(0, 1100, Path("/s")))

    def test_a_step_users_environment_carries_none_of_workbenchs_variables(self):
        base = {"PATH": "/bin", "LANG": "C.UTF-8", "WB_TOKEN": "t", "WB_URL": "http://127.0.0.1:7377",
                "WB_STATE_DIR": "/var/lib/wb", "HTTPS_PROXY": "http://proxy:3128", "SECRET_THING": "x"}
        env = steps.environment(Path("/h"), {"JAVA_HOME": "/opt/jdk/25"}, base=base)
        self.assertEqual(env, {"PATH": "/bin", "LANG": "C.UTF-8", "HTTPS_PROXY": "http://proxy:3128",
                               "HOME": str(Path("/h")), "TMPDIR": str(Path("/h") / "tmp"), "JAVA_HOME": "/opt/jdk/25"})


class TheEngine(unittest.TestCase):
    def test_orthrus_step_user_names_a_user_and_its_steps_lose_the_callers_variables(self):
        self.assertIsNone(actions.step_user_from_env({}))
        self.assertEqual(actions.step_user_from_env({"ORTHRUS_STEP_USER": "1100:1101"}), (1100, 1101))
        self.assertEqual(actions.step_user_from_env({"ORTHRUS_STEP_USER": "1101:1101:1100"}), (1101, 1101, 1100))
        for bad in ("1100", "0:1100", "a:b", "1:2:3:4", "1101:1101:0"):
            with self.assertRaises(actions.ToolError, msg=bad):
                actions.step_user_from_env({"ORTHRUS_STEP_USER": bad})
        env = actions.step_environment({"PATH": "/bin", "WB_TOKEN": "t", "ORTHRUS_STEP_USER": "1:1",
                                        "ORTHRUS_STEP_HOME": "/steps/home", "HOME": "/opt/workbench-home"})
        self.assertEqual(env, {"PATH": "/bin", "HOME": "/steps/home", "TMPDIR": str(Path("/steps/home") / "tmp")})

    def test_the_clis_load_takes_the_step_user_and_execute_keeps_its_callers(self):
        root = Path(tempfile.mkdtemp(prefix="wb-steps-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / "actions.toml").write_text('[settings]\nname = "p"\n[workflows]\nci = ["a"]\n'
                                           '[jobs.a]\nsteps = [{ name = "a", run = ["{python}", "-c", "pass"] }]\n',
                                           encoding="utf-8")
        with mock.patch.dict(os.environ, {"ORTHRUS_STEP_USER": "1100:1100", "WB_TOKEN": "t"}):
            loaded = actions.load(root)
        self.assertEqual(loaded.step_user, (1100, 1100))
        self.assertNotIn("WB_TOKEN", loaded.env)
        self.assertNotIn("ORTHRUS_STEP_USER", loaded.env)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ORTHRUS_STEP_USER", None)
            self.assertIsNone(actions.load(root).step_user)

    def test_its_own_git_reads_no_global_config_when_steps_run_as_their_own_user(self):
        plain = SimpleNamespace(step_user=None, env={"HOME": "/h"})
        self.assertIs(actions.own_git_environment(plain), plain.env)
        guarded = actions.own_git_environment(SimpleNamespace(step_user=(1100, 1100), env={"HOME": "/steps/home"}))
        self.assertEqual(guarded["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertTrue(guarded["XDG_CONFIG_HOME"].startswith(os.devnull))
        self.assertEqual(guarded["HOME"], "/steps/home")


class TheReceipt(unittest.TestCase):
    def test_the_build_runs_as_the_step_user_with_none_of_the_callers_variables(self):
        root = Path(tempfile.mkdtemp(prefix="wb-receipt-"))
        self.addCleanup(shutil.rmtree, root, True)
        git(root, "init", "-q")  # a receipt records the Git state it built from
        (root / "README.md").write_text("r\n", encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "r")
        seen = []

        def run(cmd, *args, **kwargs):
            if cmd and cmd[0] == SETPRIV:
                seen.append((cmd, kwargs))
                return subprocess.CompletedProcess(cmd, 0)
            return REAL_RUN(cmd, *args, **kwargs)

        with mock.patch.dict(os.environ, {"ORTHRUS_STEP_USER": "1100:1100", "ORTHRUS_STEP_HOME": str(root / "h"),
                                          "WB_TOKEN": "t"}), \
                mock.patch.object(actions.shutil, "which", return_value=SETPRIV), \
                mock.patch.object(receipt.subprocess, "run", run), redirect_stdout(io.StringIO()):
            receipt.main(["run", "--root", str(root), "--run-id", "b1", "--out", str(root / "out"), "--",
                          sys.executable, "-c", "pass"])
            expected = actions.step_prefix((1100, 1100))
        self.assertEqual(len(seen), 1)
        cmd, kwargs = seen[0]
        self.assertEqual(cmd[:-3], expected)
        self.assertEqual(kwargs["umask"], 0o002)
        self.assertNotIn("WB_TOKEN", kwargs["env"])
        self.assertEqual(kwargs["env"]["HOME"], str(root / "h"))


class Environments(unittest.TestCase):
    def test_the_step_user_builds_it_and_workbench_takes_it_over_at_the_same_path(self):
        root = Path(tempfile.mkdtemp(prefix="wb-env-"))
        self.addCleanup(shutil.rmtree, root, True)
        requirements = root / "requirements.txt"
        requirements.write_text("# nothing\n", encoding="utf-8")
        ran = []

        class Ctx:
            machine = "container"

            def progress(self, *a, **k):
                pass

            def run(self, args, timeout=None, inherit=True, env=None, **kwargs):
                ran.append((list(args), inherit, env))
                if "venv" in args:  # the step user's venv, stood in for
                    folder = Path(args[-1])
                    (folder / "bin").mkdir(parents=True, exist_ok=True)
                    (folder / "bin" / "python").write_text("", encoding="ascii")
                    (folder / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="ascii")
                return subprocess.CompletedProcess(args, 0, "", "")

        step = steps.StepUser(1100, 1100, root / "steps")
        with mock.patch.object(steps, "user", return_value=step), \
                mock.patch.object(steps, "prefix", return_value=["SETPRIV"]), \
                mock.patch.object(steps, "shared_folder", side_effect=lambda p, s: p.mkdir(parents=True,
                                                                                           exist_ok=True) or p), \
                mock.patch.dict(os.environ, {"WB_TOKEN": "t"}):
            python = Path(environments.python_from(Ctx(), [requirements], root / "cache", "the test"))
        folder = python.parent.parent
        self.assertTrue((folder / "ready").is_file())
        self.assertTrue((folder / "pyvenv.cfg").is_file())
        self.assertFalse(folder.with_name(folder.name + ".taken").exists())
        self.assertFalse(folder.with_name(folder.name + ".home").exists())
        venv = [r for r in ran if "venv" in r[0]]
        self.assertEqual(len(venv), 1)
        args, inherit, env = venv[0]
        self.assertEqual(args[0], "SETPRIV")
        self.assertFalse(inherit)
        self.assertNotIn("WB_TOKEN", env)
        self.assertTrue(env["HOME"].endswith(".home"))

    def test_off_the_container_it_is_built_as_before(self):
        root = Path(tempfile.mkdtemp(prefix="wb-env-"))
        self.addCleanup(shutil.rmtree, root, True)
        ran = []

        class Ctx:
            machine = "host"

            def progress(self, *a, **k):
                pass

            def run(self, args, timeout=None, **kwargs):
                ran.append((list(args), kwargs))
                Path(args[-1]).mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(args, 0, "", "")

        (root / "r.txt").write_text("# nothing\n", encoding="utf-8")
        environments.python_from(Ctx(), [root / "r.txt"], root / "cache", "the test")
        self.assertEqual(ran[0][0][:3], [environments.console_python(), "-m", "venv"])
        self.assertNotIn("inherit", ran[0][1])


class ProjectCode(unittest.TestCase):
    """lab.server, runs.at-commit, probe and world's sampler start a project's code through the step user."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-project-code-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.step = steps.StepUser(1100, 1100, self.root / "steps")
        for target, value in (("user", mock.Mock(return_value=self.step)),
                              ("prefix", mock.Mock(return_value=["SETPRIV"])),
                              ("shared_folder", mock.Mock(side_effect=lambda p, s: p.mkdir(parents=True,
                                                                                           exist_ok=True) or p)),
                              ("open_to_steps", mock.Mock()),
                              ("remove", mock.Mock(side_effect=lambda p, s, run=None: shutil.rmtree(p, True)))):
            patcher = mock.patch.object(steps, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def context(self):
        from wb_core.module import Context
        return Context({"job": "j1", "command": "runs.at-commit", "module": "runs", "machine": "container",
                        "work": str(self.root / "work"), "out": str(self.root / "out"), "module_config": {}},
                       lambda *a, **k: None)

    def test_runs_at_commit_runs_its_steps_as_the_step_user_in_the_steps_area(self):
        from wb_runs import commands as runs
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "README.md").write_text("r\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "r")
        ctx = self.context()
        real = ctx.run
        seen = []

        def run(args, **kwargs):
            if args and args[0] == "SETPRIV":
                seen.append((list(args), kwargs))
                return subprocess.CompletedProcess(args, 0, "ok\n", "")
            return real(args, **kwargs)

        with mock.patch.object(ctx, "run", side_effect=run), mock.patch.dict(os.environ, {"WB_TOKEN": "t"}):
            result = runs.at_commit(ctx, str(repo), "HEAD", ["python -c pass"], keep=False)
        self.assertEqual([s["exit"] for s in result["steps"]], [0])
        args, kwargs = seen[0]
        self.assertEqual(args[1:], ["python", "-c", "pass"])
        self.assertFalse(kwargs["inherit"])
        self.assertNotIn("WB_TOKEN", kwargs["env"])
        self.assertTrue(Path(kwargs["cwd"]).is_relative_to(self.root / "steps"))
        steps.open_to_steps.assert_called_once()

    def test_probe_compiles_with_no_annotation_processing_and_runs_its_jvm_as_the_step_user(self):
        from wb_probe import jvm
        captured = []
        with mock.patch.object(jvm, "run", side_effect=lambda ctx, args, **k: captured.append(args) or None), \
                mock.patch.object(jvm, "major", return_value=25), mock.patch.object(jvm, "tool", return_value="javac"):
            jvm.javac(self.context(), self.root / "jdk", 21, [self.root / "P.java"], [], self.root / "classes",
                      self.root / "c.log")
        argfile = Path(captured[0][1][1:])
        self.assertIn("-proc:none", argfile.read_text(encoding="utf-8").split())
        ctx = self.context()
        work = self.root / "work" / "run"
        seen = {}

        class Process:
            stdout = io.StringIO("PROBE ok\n")
            returncode = 0

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        def popen(args, **kwargs):
            seen.update(args=args, env=kwargs["env"], cwd=kwargs["cwd"])
            return Process()

        with mock.patch.object(jvm.subprocess, "Popen", side_effect=popen), mock.patch.dict(os.environ, {"WB_TOKEN": "t"}):
            jvm.run(ctx, ["java", "-cp", "a.jar", "Main"], timeout=30, cwd=work, as_step=True)
        self.assertEqual(seen["args"][:2], ["SETPRIV", "java"])
        self.assertNotIn("WB_TOKEN", seen["env"])
        self.assertEqual(seen["env"]["HOME"], str(work))

    def test_probe_puts_what_its_jvms_read_and_write_in_the_steps_area_not_the_jobs_folders(self):
        # The step user cannot reach the job's own folders (the state is closed to it), so the classes it loads, the
        # folders its runs work in and the phases' shared state must all lie in the steps' area. Live, before this
        # held, a probe compiled and then could not load its own class.
        from wb_probe import commands as probes
        from wb_probe import jvm
        source = self.root / "src" / "P.java"
        source.parent.mkdir(parents=True)
        source.write_text("public class P { public static void main(String[] a) { System.out.println(\"PROBE_OK\"); } }",
                          encoding="utf-8")
        api = self.root / "api.jar"
        import zipfile
        with zipfile.ZipFile(api, "w") as jar:
            jar.writestr("api/A.class", b"")
        runs, compiled_into = [], []

        def javac(ctx, home, release, files, classpath, out, log, timeout=600):
            compiled_into.append(out)
            out.mkdir(parents=True, exist_ok=True)
            return jvm.Run(["javac"], 0, "", 0.1)

        def run(ctx, args, timeout=0, cwd=None, log=None, as_step=False):
            runs.append({"cp": args[args.index("-cp") + 1], "cwd": cwd, "args": args, "as_step": as_step})
            return jvm.Run(args, 0, "PROBE_OK\n", 0.1)

        steps_area = self.root / "steps"
        job_folders = (self.root / "work", self.root / "out")
        with mock.patch.object(jvm, "javac", side_effect=javac), mock.patch.object(jvm, "run", side_effect=run), \
                mock.patch.object(jvm, "available", return_value=["26"]), \
                mock.patch.object(jvm, "runtime", return_value="26"), mock.patch.object(jvm, "major", return_value=26),                 mock.patch.object(jvm, "tool", side_effect=lambda home, name: name):
            ctx = self.context()
            with mock.patch.object(ctx, "jdk", return_value=self.root / "jdk"):
                probes.jdk_matrix(ctx, [str(source)], [], 17, ["26"], "", "PROBE_OK", [], [], 30)
            ctx = self.context()
            with mock.patch.object(ctx, "jdk", return_value=self.root / "jdk"):
                probes.api_consumer(ctx, str(api), [str(source)], [], 17, "26", ["prepare", "resume"],
                                    ["{phase}", "{state}"], "PROBE_OK", [], [], False, 30, None)
        self.assertEqual(len(compiled_into), 2)
        self.assertTrue(all(c.is_relative_to(steps_area) for c in compiled_into), compiled_into)
        stepped = [r for r in runs if r["as_step"]]
        self.assertEqual(len(stepped), 3)  # one jdk-matrix run, two api-consumer phases
        for r in stepped:
            self.assertTrue(Path(r["cwd"]).is_relative_to(steps_area), r["cwd"])
            self.assertTrue(Path(r["cp"].split(os.pathsep)[0]).is_relative_to(steps_area), r["cp"])
            for folder in job_folders:
                self.assertFalse(any(str(a).startswith(str(folder)) for a in r["args"][1:]), (folder, r["args"]))
        self.assertEqual(steps.remove.call_count, 2, "each command clears its steps' area folder")

    def test_the_sampler_reads_its_windows_from_the_steps_area(self):
        from wb_world import sampler
        seen = {}

        def run(args, **kwargs):
            windows = Path(args[args.index("--windows") + 1])
            seen.update(windows=windows, text=windows.read_text(encoding="utf-8"))
            Path(args[args.index("--out") + 1]).write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")

        ctx = self.context()
        window = sampler.parse_window({"name": "w", "seed": 1, "columns": [0, 0, 8, 8], "layers": ["height"]}, {}, "test")
        with mock.patch.object(ctx, "run", side_effect=run):
            try:
                sampler.run(ctx, ["sample", "--windows", "{windows}", "--out", "{out}"], self.root, [window],
                            number=1, threads=1, order="forward", label="test")
            except Exception:  # an empty digests file breaks the contract; the windows file is what is under test
                pass
        self.assertTrue(seen["windows"].is_relative_to(self.root / "steps"), seen["windows"])
        self.assertIn('"name": "w"', seen["text"])


    def test_lab_server_keeps_what_a_server_left_without_following_a_link(self):
        from wb_lab import server
        secret = self.root / "only-workbench"
        secret.write_text("the secret", encoding="ascii")
        left = self.root / "copy" / "crash-reports"
        left.mkdir(parents=True)
        try:
            os.symlink(secret, left / "report.txt")
        except OSError:
            self.skipTest("this machine makes no symbolic links without privilege")
        kept = self.root / "out" / "crash-reports" / "report.txt"
        server._place(left / "report.txt", kept, False)
        self.assertTrue(kept.is_symlink(), "kept as a link, never as the file it points to")


if __name__ == "__main__":
    unittest.main()
