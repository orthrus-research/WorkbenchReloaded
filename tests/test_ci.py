"""The ci module: a project's jobs from clean clones, pinned repositories at their pins, records kept in Workbench, the
push gate over them, and the Gradle home that serves toolchain's rescue repository. The source checkouts are only ever
read."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO, Daemon  # noqa: E402

JOBS = """
[settings]
name = "demo"

[repositories.lib]
path = "../lib"
pin = { file = "lib.lock.json", key = "commit" }

[workflows]
ci = ["hello", "pinned"]

[jobs.hello]
steps = [{ name = "say", run = ["{python}", "-c", "import pathlib; print(pathlib.Path('src/a.txt').read_text())"] }]

[jobs.pinned]
steps = [{ name = "lib", run = ["{python}", "-c", "import pathlib, sys; t = pathlib.Path('../lib/lib.txt').read_text(); sys.exit(0 if t == 'v1' else 3)"] }]

[jobs.built]
artifacts = ["build/out.jar"]
steps = [{ name = "build", run = ["{python}", "-c", "import pathlib; p = pathlib.Path('build'); p.mkdir(exist_ok=True); (p / 'out.jar').write_bytes(b'built bytes')"] }]

[jobs.clean-env]
steps = [{ name = "env", run = ["{python}", "-c", "import os, sys; sys.exit(3 if [k for k in os.environ if k.startswith('WB_') and k not in ('WB_PIN_CACHE', 'WB_COLD', 'WB_GRADLE', 'WB_BUILD_CACHE')] else 0)"] }]

[jobs.cache-env]
steps = [{ name = "env", run = ["{python}", "-c", "import os; print('cache', os.environ.get('WB_BUILD_CACHE', '')); print('opts', os.environ.get('GRADLE_OPTS', ''))"] }]

[jobs.slow-built]
artifacts = ["build/slow.jar"]
steps = [{ name = "build", run = ["{python}", "-c", "import pathlib, time; time.sleep(3); p = pathlib.Path('build'); p.mkdir(exist_ok=True); (p / 'slow.jar').write_bytes(b'slow bytes')"] }]

[jobs.unbuilt]
artifacts = ["build/missing.jar"]
steps = [{ name = "nothing", run = ["{python}", "-c", "pass"] }]

[jobs.lines]
steps = [{ name = "lines", run = ["{python}", "-c", "import pathlib, sys; t = pathlib.Path('src/a.txt').read_text().splitlines(); sys.exit(0 if t == ['line one', 'line two'] else 3)"] }]
"""


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def host_tree(repo: Path, excludes: Path) -> str:
    """The tree `git add --all` would commit in repo on a host whose git converts CRLF (Git for Windows' default)."""
    env = {**os.environ, "GIT_INDEX_FILE": str(repo.parent / "expected-index")}
    settings = ["-c", "core.autocrlf=true", "-c", f"core.excludesFile={excludes.as_posix()}"]
    for args in (["read-tree", "HEAD"], ["add", "--all"]):
        subprocess.run(["git", *settings, *args], cwd=repo, env=env, check=True, capture_output=True)
    tree = subprocess.run(["git", "write-tree"], cwd=repo, env=env, check=True, capture_output=True, text=True)
    Path(env["GIT_INDEX_FILE"]).unlink()
    return tree.stdout.strip()


# What the check script prints for the interpreter running these tests: a host check runs them in its own venv.
OWN_KIND = "venv" if sys.prefix != sys.base_prefix else "bare"

class Ci(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-ci-"))
        base = root / "data"  # the harness's read-only data root
        cls.lib, cls.demo = base / "lib", base / "demo"
        for repo in (cls.lib, cls.demo):
            repo.mkdir(parents=True)
            git(repo, "init", "-q", "-b", "main")
        (cls.lib / "lib.txt").write_text("v1", encoding="utf-8")
        git(cls.lib, "add", "-A")
        git(cls.lib, "commit", "-q", "-m", "v1")
        cls.lib_v1 = git(cls.lib, "rev-parse", "HEAD")
        (cls.lib / "lib.txt").write_text("v2", encoding="utf-8")  # the lib's HEAD moves on; the pin stays at v1
        git(cls.lib, "commit", "-q", "-am", "v2")
        (cls.demo / "src").mkdir()
        (cls.demo / "src" / "a.txt").write_text("hello", encoding="utf-8")
        (cls.demo / "actions.toml").write_text(JOBS, encoding="utf-8")
        (cls.demo / "requirements.txt").write_text("", encoding="utf-8")
        (cls.demo / "lib.lock.json").write_text(json.dumps({"commit": cls.lib_v1}), encoding="utf-8")
        (cls.demo / ".gitignore").write_text("build/\n", encoding="utf-8")  # .local is not ignored: ci must keep its links out
        git(cls.demo, "add", "-A")
        git(cls.demo, "commit", "-q", "-m", "demo")
        cls.head = git(cls.demo, "rev-parse", "HEAD")
        cls.d = Daemon(f"""
            [core.budget]
            cpu_cores = 16
            mem_gb = 64

            [modules.ci]
            excludes = ["NOTES.local.md"]
            git_config = {{ "core.autocrlf" = "true" }}

            [modules.ci.projects.demo]
            repo = '{cls.demo}'
            config = "actions.toml"
            jdk = ""
            python = ["requirements.txt"]

            [modules.toolchain.substitutions]
            "com.example:vanished:1.0" = "com.example:retained:1.0"
            """, root=root).start()
        cls.c = cls.d.client

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_runs_from_a_clean_clone_and_gates_on_the_records(self):
        first = self.c.submit("ci.run", {"project": "demo"}).result(timeout=600)
        self.assertEqual(first.outcome, "ok", first.summary)
        self.assertEqual(sorted(first.data.passed), ["hello", "pinned"])
        hello = first.data.engine["jobs"]["hello"]
        self.assertGreater(hello["steps"][0]["peakRssBytes"], 2**20)  # the step's process tree, sampled as it ran
        self.assertEqual(hello["peakRssBytes"], hello["steps"][0]["peakRssBytes"])
        self.assertEqual(first.data.pinned["lib"], self.lib_v1)  # the pinned commit, not the lib's HEAD
        self.assertEqual(first.data.trees["demo"], git(self.demo, "rev-parse", "HEAD^{tree}"))  # the commit's own tree
        self.assertFalse((self.demo / ".local").exists())          # the checkout was only read
        self.assertEqual(git(self.demo, "status", "--porcelain"), "")
        again = self.c.submit("ci.run", {"project": "demo"}).result(timeout=600)
        self.assertEqual(again.outcome, "ok", again.summary)
        self.assertEqual(again.data.passed, [])                    # already passed for these trees
        status = self.c.submit("ci.status", {"project": "demo"}).result(timeout=120)
        self.assertEqual((status.outcome, status.data.missing), ("ok", []), status.summary)
        line = f"refs/heads/main {self.head} refs/heads/main {'0' * 40}"
        passed = self.c.submit("ci.gate", {"project": "demo", "refs": [line]}).result(timeout=120)
        self.assertEqual(passed.outcome, "ok", passed.summary)
        (self.demo / "src" / "a.txt").write_text("changed", encoding="utf-8")
        git(self.demo, "commit", "-q", "-am", "untested")
        untested = git(self.demo, "rev-parse", "HEAD")
        refs = self.d.data / "refs.txt"
        refs.write_text(f"refs/heads/main {untested} refs/heads/main {self.head}\n", encoding="utf-8")
        refused = self.c.submit("ci.gate", {"project": "demo", "refs_file": str(refs)}).result(timeout=120)
        self.assertEqual(refused.outcome, "finding", refused.summary)
        self.assertIn("has not passed", refused.data.refused[0]["reason"])
        for line, said in ((f"HEAD@{{0 seconds ago}} {untested} refs/heads/x {'0' * 40}", "has not passed"),
                           ("words", "cannot be read")):
            refused = self.c.submit("ci.gate", {"project": "demo", "refs": [line]}).result(timeout=120)
            self.assertIn(said, refused.data.refused[0]["reason"])
        git(self.demo, "reset", "-q", "--hard", self.head)

    def test_status_and_the_gate_read_each_commits_own_jobs_file(self):
        ran = self.c.submit("ci.run", {"project": "demo"}).result(timeout=600)  # HEAD passes (or already had)
        self.assertEqual(ran.outcome, "ok", ran.summary)
        git(self.demo, "rm", "-q", "actions.toml")
        git(self.demo, "commit", "-q", "-m", "no jobs file")
        bare = git(self.demo, "rev-parse", "HEAD")
        try:  # the checkout now has no jobs file, but the commit asked about does
            status = self.c.submit("ci.status", {"project": "demo", "commit": self.head}).result(timeout=120)
            self.assertEqual((status.outcome, status.data.missing), ("ok", []), status.summary)
            nothing = self.c.submit("ci.run", {"project": "demo"}).result(timeout=300)  # HEAD has none
            self.assertEqual(nothing.outcome, "usage", nothing.summary)
            self.assertIn("name another with commit=", nothing.summary)
            missing = self.c.submit("ci.status", {"project": "demo", "commit": bare}).result(timeout=120)
            self.assertEqual(missing.outcome, "usage", missing.summary)
            lines = [f"refs/heads/main {self.head} refs/heads/main {'0' * 40}",
                     f"refs/heads/side {bare} refs/heads/side {'0' * 40}"]
            gated = self.c.submit("ci.gate", {"project": "demo", "refs": lines}).result(timeout=120)
            self.assertEqual(gated.outcome, "finding", gated.summary)
            self.assertEqual([r["commit"] for r in gated.data.refused], [bare])  # the tested commit still passes
            self.assertIn("it has no actions.toml", gated.data.refused[0]["reason"])
            self.assertIn("ask the owner", gated.summary)  # what to fix, never a run that cannot take the refusal
            self.assertNotIn("ci.run", gated.summary)
            self.assertNotIn("--no-verify", gated.summary)
        finally:
            git(self.demo, "reset", "-q", "--hard", self.head)

    def test_a_linked_worktree_runs_its_own_working_tree(self):
        other = self.demo.parent / "demo-wt"
        git(self.demo, "worktree", "add", "-q", "-b", "side", str(other))
        try:
            (other / "src" / "a.txt").write_text("from the side worktree", encoding="utf-8")
            result = self.c.submit("ci.run", {"project": "demo", "commit": "worktree", "checkout": str(other),
                                              "checks": ["hello"]}).result(timeout=600)
            self.assertEqual(result.outcome, "ok", result.summary)
            stranger = self.c.submit("ci.run", {"project": "demo", "commit": "worktree", "checkout": str(self.lib),
                                                "checks": ["hello"]}).result(timeout=120)
            self.assertEqual(stranger.outcome, "usage")  # another repository's checkout is refused
        finally:
            git(self.demo, "worktree", "remove", "--force", str(other))
            git(self.demo, "branch", "-q", "-D", "side")

    def test_checks_by_name_and_the_old_names_are_refused(self):
        named = self.c.submit("ci.run", {"project": "demo", "checks": ["hello"], "dry_run": True})
        self.assertEqual(named.result(timeout=600).outcome, "ok")
        for old in ({"workflow": "hello"}, {"jobs": ["lines"]}):  # cut after 0.1.0: checks= alone
            with self.subTest(old=old):
                refused = self.c.submit("ci.run", {"project": "demo", **old, "dry_run": True}).result(timeout=120)
                self.assertEqual(refused.outcome, "usage", refused.summary)
                self.assertIn(next(iter(old)), refused.summary)

    def test_status_answers_for_the_head_of_the_checkout_it_is_given(self):
        ran = self.c.submit("ci.run", {"project": "demo"}).result(timeout=600)  # HEAD passes (or already had)
        self.assertEqual(ran.outcome, "ok", ran.summary)
        other = self.demo.parent / "demo-status"
        git(self.demo, "worktree", "add", "-q", "-b", "status-side", str(other))
        try:
            (other / "src" / "a.txt").write_text("not run", encoding="utf-8")
            git(other, "commit", "-q", "-am", "untested on the side")
            side = git(other, "rev-parse", "HEAD")
            # Without checkout=, HEAD is the registered checkout's, which passed; with it, the worktree's: not run.
            registered = self.c.submit("ci.status", {"project": "demo"}).result(timeout=120)
            self.assertEqual((registered.outcome, registered.data.commit), ("ok", self.head), registered.summary)
            self.assertIn(f"HEAD of {self.demo} is {self.head[:12]}", registered.summary)
            theirs = self.c.submit("ci.status", {"project": "demo", "checkout": str(other)}).result(timeout=120)
            self.assertEqual((theirs.outcome, theirs.data.commit), ("finding", side), theirs.summary)
            self.assertIn(f"HEAD of {other} is {side[:12]}", theirs.summary)
            self.assertEqual(sorted(theirs.data.missing), ["hello", "pinned"])
            stranger = self.c.submit("ci.status", {"project": "demo", "checkout": str(self.lib)}).result(timeout=120)
            self.assertEqual(stranger.outcome, "usage", stranger.summary)
            self.assertIn("is not a checkout of demo's repository", stranger.summary)
        finally:
            git(self.demo, "worktree", "remove", "--force", str(other))
            git(self.demo, "branch", "-q", "-D", "status-side")

    def test_a_working_tree_run_tests_the_tree_the_host_would_commit(self):
        (self.demo / "src" / "gone.txt").write_text("tracked, then deleted", encoding="utf-8")
        git(self.demo, "add", "src/gone.txt")
        git(self.demo, "commit", "-q", "-m", "gone")
        try:
            (self.demo / "src" / "gone.txt").unlink()
            (self.demo / "src" / "a.txt").write_bytes(b"line one\r\nline two\r\n")  # what autocrlf leaves on disk
            (self.demo / "src" / "new.txt").write_bytes(b"untracked\r\n")
            (self.demo / "NOTES.local.md").write_text("local only", encoding="utf-8")  # kept out by the excludes
            excludes = self.demo.parent / "expected-excludes"
            excludes.write_text("NOTES.local.md\n", encoding="utf-8")
            expected = host_tree(self.demo, excludes)
            result = self.c.submit("ci.run", {"project": "demo", "commit": "worktree", "checks": ["lines"]}) \
                .result(timeout=600)
            self.assertEqual(result.outcome, "ok", result.summary)
            # The blobs are LF and the clone checks them out as any checkout on this machine would.
            self.assertEqual(result.data.trees["demo"], expected)
        finally:
            (self.demo / "src" / "new.txt").unlink(missing_ok=True)
            (self.demo / "NOTES.local.md").unlink(missing_ok=True)
            git(self.demo, "reset", "-q", "--hard", self.head)

    def test_the_overlay_takes_the_hosts_blobs_not_the_bytes_on_disk(self):
        sys.path.insert(0, str(REPO / "modules" / "tools"))
        sys.path.insert(0, str(REPO / "modules" / "ci"))
        from wb_ci import commands

        class Ctx:  # runs git as the module would
            spec = {}

            @staticmethod
            def run(args, cwd=None, env=None, log_output=True):
                return subprocess.run(args, cwd=cwd, env={**os.environ, **(env or {})}, text=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        clone = self.demo.parent / "overlay-clone"
        git(self.demo.parent, "clone", "-q", "--shared", "--no-checkout", str(self.demo), str(clone))
        git(clone, "config", "core.autocrlf", "false")  # a clone that converts nothing, like a Linux container's
        git(clone, "checkout", "-q", "--detach", self.head)
        (self.demo / "src" / "a.txt").write_bytes(b"line one\r\nline two\r\n")
        try:
            commands._overlay_worktree(Ctx(), self.demo, clone, ["NOTES.local.md"], {"core.autocrlf": True})
            self.assertEqual((clone / "src" / "a.txt").read_bytes(), b"line one\nline two\n")
            excludes = self.demo.parent / "expected-excludes"
            excludes.write_text("NOTES.local.md\n", encoding="utf-8")
            self.assertEqual(git(clone, "add", "--all", "--dry-run"), "add 'src/a.txt'")  # uncommitted over HEAD
            self.assertEqual(host_tree(clone, excludes), host_tree(self.demo, excludes))
        finally:
            git(self.demo, "checkout", "--", "src/a.txt")

    def test_a_producing_jobs_artifacts_are_kept_in_the_store_by_tree(self):
        import hashlib
        sys.path.insert(0, str(REPO / "core"))
        from wb_core import artifacts
        result = self.c.submit("ci.run", {"project": "demo", "checks": ["built"]}).result(timeout=600)
        self.assertEqual(result.outcome, "ok", result.summary)
        digest = hashlib.sha256(b"built bytes").hexdigest()
        self.assertEqual(result.data.stored["out.jar"]["sha256"], digest)
        store = self.d.state / "store"
        tree = git(self.demo, "rev-parse", "HEAD^{tree}")
        index = artifacts.find(store, "demo", tree)
        self.assertEqual(index["artifacts"]["out.jar"]["sha256"], digest)
        self.assertIn(self.head, index["commits"])
        self.assertEqual(artifacts.path_of(store, digest, "out.jar").read_bytes(), b"built bytes")
        self.assertTrue((self.d.state / "cache" / "pins" / digest).is_file())  # where WB_PIN_CACHE readers look
        # A cold rebuild of what the Store keeps comes out to the same bytes, and the build says so.
        verified = self.c.submit("store.verify", {"project": "demo", "commit": self.head}).result(timeout=600)
        self.assertEqual(verified.outcome, "ok", verified.summary)
        self.assertTrue(artifacts.find(store, "demo", tree)["verified"]["reproduced"])
        self.assertEqual(len(verified.children), 1)  # one ci.run, cold
        # The cold builds read no Gradle build cache: every build's Gradle home has the script that turns it off.
        self.assertIn("WB_COLD", (self.d.state / "cache" / "gradle" / "init.d" / "workbench-cold.gradle").read_text())

    def test_two_checks_of_one_project_at_once_both_complete(self):
        from wb_core import artifacts
        git(self.demo, "commit", "-q", "--allow-empty", "-m", "the same tree again")
        again = git(self.demo, "rev-parse", "HEAD")
        try:
            jobs = [self.c.submit("ci.run", {"project": "demo", "commit": commit, "checks": ["slow-built"],
                                             "if_needed": False}) for commit in (self.head, again)]
            for job in jobs:
                result = job.result(timeout=600)
                self.assertEqual(result.outcome, "ok", result.summary)
                self.assertEqual(result.data.passed, ["slow-built"])
            first, second = (self.d.workbench.db.one("SELECT started, settled FROM job WHERE id = ?", (job.id,))
                             for job in jobs)
            self.assertLess(first["started"], second["settled"])  # side by side: neither waited for the other
            self.assertLess(second["started"], first["settled"])
            # Both wrote the one index entry of their shared tree, and neither's commit was lost.
            index = artifacts.find(self.d.state / "store", "demo", git(self.demo, "rev-parse", "HEAD^{tree}"))
            self.assertTrue({self.head, again} <= set(index["commits"]), index["commits"])
            self.assertEqual(index["artifacts"]["slow.jar"]["sha256"], hashlib.sha256(b"slow bytes").hexdigest())
            self.assertNotIn("disagreements", index)
        finally:
            git(self.demo, "reset", "-q", "--hard", self.head)

    def cache_env(self, params: dict) -> dict:
        result = self.c.submit("ci.run", {"project": "demo", "checks": ["cache-env"], "if_needed": False,
                                          **params}).result(timeout=600)
        self.assertEqual(result.outcome, "ok", result.summary)
        log = next(p for root in (self.d.out, self.d.state) for p in root.rglob(f"{result.job}/cache-env/*.log"))
        return dict(line.split(" ", 1) if " " in line else (line, "")
                    for line in log.read_text(encoding="utf-8").splitlines() if line.startswith(("cache", "opts")))

    def test_a_clean_commits_run_gets_the_gradle_homes_build_cache(self):
        sys.path.insert(0, str(REPO / "modules" / "ci"))
        from wb_ci import commands
        home = self.d.state / "cache" / "gradle"
        clean = self.cache_env({"commit": self.head})
        self.assertEqual(clean["cache"].strip(), str(home / "caches" / "workbench-build-cache"))
        self.assertIn("-Dorg.gradle.caching=true", clean["opts"])  # the Gradle property that turns the cache on
        script = (home / "init.d" / "workbench-build-cache.gradle").read_bytes()
        self.assertEqual(script, commands.CACHE_INIT)
        text = script.decode("utf-8")
        self.assertIn('System.getenv("WB_BUILD_CACHE")', text)       # only a run that names the folder
        self.assertIn('!System.getenv("WB_COLD")', text)             # never a cold rebuild
        self.assertIn("settings.buildCache.local.directory = new File(cacheFolder)", text)
        self.assertNotIn("startParameter", text)                      # deprecated in Gradle 9: the property does it
        # A working tree's run, and a cold rebuild, get no cache.
        for params in ({"commit": "worktree"}, {"commit": self.head, "cold": True}):
            with self.subTest(params=params):
                other = self.cache_env(params)
                self.assertEqual(other["cache"].strip(), "")
                self.assertNotIn("org.gradle.caching", other["opts"])

    def test_two_runs_of_one_commit_wait_for_each_other(self):
        entry = self.d.workbench.registry.get("ci.run")
        locks = lambda **params: self.d.workbench._resources(entry.command, "container", params)[4]  # noqa: E731
        self.assertEqual(locks(project="demo", commit="abc"), {"ci:demo@abc"})
        self.assertNotEqual(locks(project="demo", commit="abc"), locks(project="demo", commit="def"))

    def test_a_step_gets_none_of_workbenchs_own_environment(self):
        result = self.c.submit("ci.run", {"project": "demo", "checks": ["clean-env"]}).result(timeout=600)
        self.assertEqual(result.outcome, "ok", result.summary)

    def test_a_job_that_fails_after_its_steps_says_why(self):
        result = self.c.submit("ci.run", {"project": "demo", "checks": ["unbuilt"]}).result(timeout=600)
        self.assertEqual(result.outcome, "finding", result.summary)
        job = [r for r in result.reasons if r["kind"] == "job"]
        self.assertTrue(job and "no file matches its artifact build/missing.jar" in job[0]["detail"], result.reasons)

    def test_working_tree_run_and_a_failing_job(self):
        (self.demo / "src" / "a.txt").write_text("uncommitted", encoding="utf-8")
        try:
            result = self.c.submit("ci.run", {"project": "demo", "commit": "worktree", "checks": ["hello"]}) \
                .result(timeout=600)
            self.assertEqual(result.outcome, "ok", result.summary)
            self.assertTrue(result.data.worktree)
        finally:
            git(self.demo, "checkout", "--", "src/a.txt")
        (self.demo / "lib.lock.json").write_text(json.dumps({"commit": git(self.lib, "rev-parse", "HEAD")}),
                                                 encoding="utf-8")
        git(self.demo, "commit", "-q", "-am", "pin v2")
        try:
            failed = self.c.submit("ci.run", {"project": "demo", "checks": ["pinned"]}).result(timeout=600)
            self.assertEqual(failed.outcome, "finding", failed.summary)  # v2 makes the pinned job exit 3
            self.assertEqual(failed.data.failed, ["pinned"])
            step = [r for r in failed.reasons if r["kind"] == "step"]  # the cause in the envelope, with where to look
            self.assertTrue(step and step[0]["name"].startswith("pinned / "), failed.reasons)
            self.assertIn("exited 3", step[0]["detail"])
            self.assertTrue(step[0]["fix"].startswith("read the step log: "), step[0])
        finally:
            git(self.demo, "reset", "-q", "--hard", self.head)

    def test_every_build_gets_toolchains_rescue_repository_in_the_gradle_home(self):
        home = self.d.state / "cache" / "gradle"
        stale = home / "init.d" / "workbench-repository.gradle"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("// an earlier run's script\n", encoding="utf-8")
        # A dry run records no pass, so the other tests still see HEAD untested; it prepares the Gradle home all the same.
        result = self.c.submit("ci.run", {"project": "demo", "checks": ["hello"], "dry_run": True}).result(timeout=600)
        self.assertEqual(result.outcome, "ok", result.summary)
        script = stale.read_text(encoding="utf-8")  # written afresh from toolchain's config, every run
        self.assertTrue(script.startswith("// Written by Workbench (toolchain.repo-init)"), script[:200])
        self.assertIn("['com.example:vanished:1.0', 'com.example:retained:1.0']", script)
        served = result.data.repository
        self.assertEqual((served["substitutions"], served["versions"]), (1, 0))
        self.assertEqual(served["script"], hashlib.sha256(script.encode("utf-8")).hexdigest())
        # Asked inline, in the run's own reservation: no child job that could queue behind the run's peers.
        self.assertNotIn("job", served)
        self.assertEqual(result.children, [])

    def test_a_failed_steps_reason_names_why_it_failed_not_the_logs_last_lines(self):
        sys.path.insert(0, str(REPO / "modules" / "tools"))
        sys.path.insert(0, str(REPO / "modules" / "ci"))
        from wb_ci.commands import decisive
        footer = ["", "* Try:", "> Run with --stacktrace option to get the stack trace.", "",
                  "BUILD FAILED in 11s", "4 actionable tasks: 4 executed"]
        gradle = ["> Task :compileJava", "src/main/java/a/B.java:12: error: cannot find symbol", "  B.c();",
                  "", "FAILURE: Build failed with an exception.", "", "* What went wrong:",
                  "Execution failed for task ':compileJava'.", "> Compilation failed; see the compiler output."]
        self.assertEqual(decisive(gradle + footer), [
            "src/main/java/a/B.java:12: error: cannot find symbol",
            "Execution failed for task ':compileJava'.", "> Compilation failed; see the compiler output."])
        tests = ["> Task :test", "", "BTest > adds() FAILED", "    org.opentest4j.AssertionFailedError at BTest.java:9",
                 "", "* What went wrong:", "Execution failed for task ':test'.", "> There were failing tests."]
        self.assertEqual(decisive(tests + footer)[0], "BTest > adds() FAILED")
        python = ["working", "Traceback (most recent call last):", '  File "x.py", line 3, in <module>',
                  "    raise ValueError('no')", "ValueError: no", "after the traceback"]
        self.assertEqual(decisive(python), python[1:5])
        unit = ["....F", "======", "FAIL: test_x (t.T.test_x)", "------", "AssertionError: 1 != 2", "------",
                "Ran 5 tests in 0.1s", "FAILED (failures=1)"]
        self.assertEqual(decisive(unit), ["FAIL: test_x (t.T.test_x)", "AssertionError: 1 != 2"])
        plain = [f"line {n}" for n in range(30)]
        self.assertEqual(decisive(plain), plain[-12:])  # nothing to pick: the log's last lines, as before


SIZED = """schema = 1
gate = ["small"]

[project]
name = "sized"

[checks.small]
steps = [["{python}", "-c", "pass"]]

[checks.big]
memory = 12
steps = [["{python}", "-c", "pass"]]

[checks.on-gpu]
gpu = true
memory = 30
steps = [["{python}", "-c", "pass"]]
"""

RESERVED = """schema = 1
gate = ["small"]

[project]
name = "sized"
reserve = 20

[checks.small]
steps = [["{python}", "-c", "pass"]]
"""


class Reservation(unittest.TestCase):
    """ci.run reserves what the jobs file of the commit it runs asks for, not a fixed 8 GB: the project's declared
    reserve, else its largest single claim (a host or GPU check is not ci.run's), at most the machine's budget."""

    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-reserve-"))
        cls.repo = root / "data" / "sized"
        cls.repo.mkdir(parents=True)
        git(cls.repo, "init", "-q", "-b", "main")
        (cls.repo / "project.toml").write_text(SIZED, encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "claims")
        cls.claims = git(cls.repo, "rev-parse", "HEAD")
        (cls.repo / "project.toml").write_text(RESERVED, encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "a declared reserve")
        cls.reserved = git(cls.repo, "rev-parse", "HEAD")
        cls.d = Daemon(f"""
            [core.budget]
            cpu_cores = 16
            mem_gb = 16

            [modules.ci.projects.sized]
            repo = '{cls.repo}'
            jdk = ""
            """, root=root).start()

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def reservation(self, params: dict) -> dict:
        job = self.d.client.submit("ci.run", {"project": "sized", "dry_run": True, **params})
        job.result(timeout=300)
        found = [e["data"] for e in self.d.workbench.events(job.id) if e["kind"] == "reservation"]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_the_largest_single_claim_of_the_commits_jobs_file(self):
        found = self.reservation({"commit": self.claims})
        self.assertEqual(found["mem_gb"], 12.0)  # big; the GPU check's 30 is the host's
        self.assertIn("largest claim in project.toml: big", found["why"])

    def test_a_declared_reserve_wins_and_is_held_to_the_budget(self):
        found = self.reservation({"commit": self.reserved})
        self.assertEqual(found["mem_gb"], 16.0)
        self.assertIn("[project] reserve = 20 in project.toml", found["why"])
        self.assertIn("held to the budget of 16 GB", found["why"])

    def test_the_working_tree_is_read_for_commit_worktree(self):
        found = self.reservation({"commit": "worktree"})
        self.assertEqual(found["mem_gb"], 16.0)  # project.toml, from the checkout's files

    def test_a_commit_it_cannot_read_leaves_the_manifests_eight(self):
        found = self.reservation({"commit": "0" * 40})
        self.assertEqual(found["mem_gb"], 8.0)
        self.assertIn("had no answer; the manifest's 8 GB", found["why"])

    def test_the_worker_is_given_the_reservation_and_a_restart_sizes_again(self):
        job = self.d.client.submit("ci.run", {"project": "sized", "dry_run": True, "commit": self.claims})
        job.result(timeout=300)
        end = time.time() + 10
        while job.id in self.d.workbench.sized and time.time() < end:
            time.sleep(0.02)
        self.assertNotIn(job.id, self.d.workbench.sized)  # forgotten once the job ended
        entry = self.d.workbench.registry["ci.run"]
        params = {"project": "sized", "commit": self.claims}
        spec = self.d.workbench._spec(job.id, entry, params, None, "run", entry.command.handler, None)
        self.assertEqual(spec["reservation"], {"cpu": 4.0, "mem_gb": 12.0})  # as after a restart: read again
        self.d.workbench.sized.pop(job.id)

    def test_the_claims_match_the_engines(self):
        sys.path.insert(0, str(REPO / "modules" / "tools" / "src"))
        sys.path.insert(0, str(REPO / "modules" / "ci"))
        from orthrus_tools import actions
        from wb_ci import reserve
        self.assertEqual(reserve.DEFAULT_MEMORY, actions.DEFAULT_MEMORY)
        self.assertEqual(reserve.JOBS_FILES, actions.config_names())
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "project.toml").write_text(SIZED, encoding="utf-8")
            config = actions.load(Path(folder), Path(folder) / "project.toml")
        budget = actions.Budget(config.jobs, 0, 64.0)
        engine = max(budget.claim(n)[1] for n, job in config.jobs.items() if not actions.on_host(job))
        import tomllib
        self.assertEqual(reserve.claim(tomllib.loads(SIZED), "project.toml")[0], engine)


CHECK = """import sys
print("on", sys.version.split()[0], "venv" if sys.prefix != sys.base_prefix else "bare")
sys.exit({code})
"""


class Tools(unittest.TestCase):
    """A check's tools (another project's files it reads) are laid beside the clone at the commit the set names."""

    @classmethod
    def setUpClass(cls):
        for module in ("tools", "build", "lab", "ci"):
            sys.path.insert(0, str(REPO / "modules" / module))
        from wb_ci import commands
        cls.commands = commands

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="wb-tools-"))
        self.cube = self.base / "Cube"
        self.cube.mkdir()
        git(self.cube, "init", "-q", "-b", "main")
        for name, text in {"tools/a.py": "a1", "tools/sub/b.py": "b1", "lab/run.properties": "v=1", "README": "r"}.items():
            (self.cube / name).parent.mkdir(parents=True, exist_ok=True)
            (self.cube / name).write_text(text, encoding="utf-8")
        git(self.cube, "add", "-A")
        git(self.cube, "commit", "-q", "-m", "one")
        self.line = git(self.cube, "rev-parse", "HEAD")
        (self.cube / "tools/a.py").write_text("a2", encoding="utf-8")  # the checkout moves on; the line does not
        git(self.cube, "commit", "-q", "-am", "two")
        self.store = self.base / "out" / "store"
        self.store.mkdir(parents=True)
        export = self.base / "out" / "sets" / "r1" / "set.json"
        export.parent.mkdir(parents=True)
        export.write_text(json.dumps({"schema": 1, "projects": {"cube": {"commit": self.line, "artifacts": {}}}}),
                          encoding="utf-8")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.base, ignore_errors=True)

    def lay_out(self, tools):
        from unittest import mock
        from wb_core.module import Context
        ctx = Context({"job": "direct", "command": "ci.run", "module": "ci", "work": str(self.base / "job" / "work"),
                       "out": str(self.base / "job" / "out"), "module_config": {}}, lambda *a, **k: None)
        config = type("C", (), {"jobs": {"quality": {"tools": tools}, "build": {}}})()
        work = self.base / "trees" / "run"
        with mock.patch.object(self.commands, "_store_root", return_value=self.store), \
                mock.patch.object(self.commands, "_project", return_value={"source": self.cube}):
            return self.commands._tools(ctx, config, work, "r1"), work / "Cube"

    def test_the_lines_files_matching_each_glob_are_laid_beside_the_clone(self):
        laid, folder = self.lay_out(["cube:tools/**", "cube:lab/run.properties"])
        self.assertEqual(laid, {"cube": self.line})
        self.assertEqual((folder / "tools/a.py").read_text(encoding="utf-8"), "a1")
        self.assertTrue((folder / "tools/sub/b.py").is_file())
        self.assertTrue((folder / "lab/run.properties").is_file())
        self.assertFalse((folder / "README").exists())

    def test_a_project_with_no_line_follows_its_branch_not_its_checkout(self):
        main = git(self.cube, "rev-parse", "HEAD")
        git(self.cube, "checkout", "-q", "-b", "parked", self.line)  # the home checkout sits elsewhere
        laid, folder = self.lay_out(["other:tools/**"])  # _project gives the same repository: no line for "other"
        self.assertEqual(laid, {"other": main})
        self.assertEqual((folder / "tools/a.py").read_text(encoding="utf-8"), "a2")

    def test_no_tools_lays_out_nothing(self):
        self.assertEqual(self.lay_out([])[0], {})


class EngineInProcess(unittest.TestCase):
    """ci runs the actions engine as a library inside its job: the steps start from the allow-listed environment and
    what ci gives them, {python} is the project's interpreter, the identities are given, not exported, and cancelling
    the job kills the running step."""

    @classmethod
    def setUpClass(cls):
        for module in ("tools", "build", "lab", "ci"):
            sys.path.insert(0, str(REPO / "modules" / module))
        from wb_ci import commands
        cls.commands = commands

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="wb-ci-engine-"))
        self.addCleanup(__import__("shutil").rmtree, self.base, True)
        self.root = self.base / "demo"
        self.root.mkdir()
        show = ('["{python}", "-c", "import os, sys; print(sorted(k for k in os.environ if k.startswith(\'WB_\')), '
                'os.environ.get(\'GIVEN\'), sys.executable)"]')
        sleep = '["{python}", "-c", "import time; time.sleep(60)"]'
        (self.root / "actions.toml").write_text(
            f'[settings]\nname = "demo"\n\n[workflows]\nci = ["show"]\n\n'
            f'[jobs.show]\nsteps = [{{ name = "show", run = {show} }}]\n\n'
            f'[jobs.slow]\nsteps = [{{ name = "sleep", run = {sleep} }}]\n', encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "jobs"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        self.records = self.base / "records"
        self.records.mkdir()

    def context(self):
        from wb_core.module import Context
        return Context({"job": "direct", "command": "ci.run", "module": "ci", "work": str(self.base / "job" / "work"),
                        "out": str(self.base / "job" / "out"), "module_config": {}}, lambda *a, **k: None)

    def test_the_steps_get_what_ci_gives_them_and_the_identity_is_given(self):
        from unittest import mock
        ctx = self.context()
        options = self.commands._engine_options(ctx, ["ci"], "run-1", self.records, False, False, False)
        with mock.patch.dict(os.environ, {"WB_TOKEN": "secret", "GIVEN": "leaked"}):
            document = self.commands._engine(ctx, self.root, self.root / "actions.toml", options,
                                             {"GIVEN": "given"}, sys.executable,
                                             identity={"set": "a" * 64, "jdk": "b" * 64, "tools": {}})
        self.assertEqual(document["status"], "ok", document)
        self.assertEqual(document["result"]["trees"]["@set"], "a" * 64)
        log = next((self.records / "run-1" / "show").glob("*.log")).read_text(encoding="utf-8")
        self.assertIn("[] given", log)  # no WB_ variable reached the step: neither the token nor the identities
        self.assertIn(str(Path(sys.executable)), log)

    def test_a_step_starts_from_the_names_a_linux_process_reads(self):
        from unittest import mock
        from wb_ci import host
        ctx = self.context()
        given = {"TMPDIR": "scratch", "DISPLAY": ":1", "TEMP": "t", "USERPROFILE": "u", "SYSTEMROOT": "s",
                 "USERNAME": "n"}
        for names, kept in ((self.commands.STEP_ENV, {"TMPDIR"}), (host.HOST_ENV, {"TMPDIR", "DISPLAY"})):
            with mock.patch.dict(os.environ, given), \
                    mock.patch.object(self.commands.engine, "execute", return_value={}) as execute:
                self.commands._engine(ctx, self.root, self.root / "actions.toml", {"targets": []}, {},
                                      sys.executable, names)
            self.assertEqual(set(given) & set(execute.call_args.kwargs["environ"]), kept)

    def test_steps_add_to_a_view_of_the_pin_cache_and_only_true_files_are_taken_into_it(self):
        import hashlib
        from types import SimpleNamespace

        def named(data: bytes) -> str:
            return hashlib.sha256(data).hexdigest()
        pins, view = self.base / "pins", self.base / "view"
        pins.mkdir()
        (pins / named(b"held")).write_bytes(b"held")
        (pins / "notes.txt").write_text("not a pin")
        self.commands._pin_view(pins, view, SimpleNamespace(gid=os.getgid()))
        self.assertEqual(view.stat().st_mode & 0o7777, 0o2770)
        self.assertEqual(sorted(p.name for p in view.iterdir()), [named(b"held")])  # what the cache holds, by name
        self.assertEqual((view / named(b"held")).read_bytes(), b"held")
        # what a step leaves: a pin it fetched, a name with other bytes, a link to a true file, a pipe, a folder,
        # and other bytes in place of a held pin's link
        (view / named(b"fetched")).write_bytes(b"fetched")
        (view / named(b"forged")).write_bytes(b"other bytes")
        (self.base / "elsewhere").write_bytes(b"linked")
        os.symlink(self.base / "elsewhere", view / named(b"linked"))
        os.mkfifo(view / named(b"pipe"))
        (view / named(b"folder")).mkdir()
        (view / named(b"held")).unlink()
        (view / named(b"held")).write_bytes(b"swapped")
        self.assertEqual(self.commands._keep_pins(view, pins), [named(b"fetched")])
        self.assertEqual(sorted(p.name for p in pins.iterdir()), sorted([named(b"held"), named(b"fetched"), "notes.txt"]))
        self.assertEqual(((pins / named(b"fetched")).read_bytes(), (pins / named(b"held")).read_bytes()),
                         (b"fetched", b"held"))
        self.assertEqual(self.commands._keep_pins(view, pins), [])  # held already
        self.assertEqual(self.commands._keep_pins(self.base / "no-view", pins), [])

    def test_cancelling_the_job_kills_the_running_step(self):
        import threading
        import time
        from wb_core.module import Cancelled
        ctx = self.context()
        options = self.commands._engine_options(ctx, ["slow"], "run-2", self.records, False, False, False)
        threading.Timer(1.0, ctx.cancelled.set).start()
        started = time.monotonic()
        with self.assertRaises(Cancelled):
            self.commands._engine(ctx, self.root, self.root / "actions.toml", options, {}, sys.executable)
        self.assertLess(time.monotonic() - started, 30)
        summary = json.loads((self.records / "run-2" / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["jobs"]["slow"]["status"], "failed")


class SetIdentity(unittest.TestCase):
    """A converted project's run is given the set's identity: the platform and the lines, holds and third entries it
    uses (a line it does not use moves nothing), and the platform's JDK builds; a project on actions.toml gets none."""

    @classmethod
    def setUpClass(cls):
        for module in ("tools", "build", "lab", "ci"):
            sys.path.insert(0, str(REPO / "modules" / module))
        from wb_ci import commands
        cls.commands = commands

    def identity(self, doc, manifest="project.toml"):
        from unittest import mock
        from wb_core import setfile
        from wb_core.module import Context
        base = Path(tempfile.mkdtemp(prefix="wb-identity-"))
        self.addCleanup(__import__("shutil").rmtree, base, True)
        setfile.export(base / "out" / "sets", "r1", json.dumps(doc))
        ctx = Context({"job": "direct", "command": "ci.run", "module": "ci", "work": str(base / "w"),
                       "out": str(base / "o"), "module_config": {}}, lambda *a, **k: None)
        config = type("C", (), {"path": Path(manifest), "data": {"uses": {"cube": "compile", "ui": "compile"}},
                                "settings": {"name": "game"}})()
        with mock.patch.object(self.commands, "_store_root", return_value=base / "out" / "store"):
            return self.commands._set_identity(ctx, config, "r1")

    def doc(self, **changes):
        doc = {"schema": 1, "projects": {"cube": {"commit": "c" * 40}, "other": {"commit": "e" * 40}},
               "third": {"ui": {"sha256": "1" * 64}}, "holds": {},
               "platform": {"java": 26, "jdk": {"26": {"build": "26.0.2.1+1"}}, "logic": "l1"}}
        for key, value in changes.items():
            section, _, name = key.partition("__")
            doc[section][name] = value
        return doc

    def test_what_moves_the_identities(self):
        base = self.identity(self.doc())
        self.assertEqual(set(base), {"WB_SET_IDENTITY", "WB_JDK_IDENTITY", "WB_USES_IDENTITY"})
        self.assertEqual(self.identity(self.doc(projects__other={"commit": "f" * 40})), base)  # not used: no move
        cube = self.identity(self.doc(projects__cube={"commit": "d" * 40}))
        self.assertNotEqual(cube["WB_SET_IDENTITY"], base["WB_SET_IDENTITY"])
        self.assertEqual(cube["WB_JDK_IDENTITY"], base["WB_JDK_IDENTITY"])
        jdk = self.identity(self.doc(platform__jdk={"26": {"build": "26.0.3+4"}}))
        self.assertNotEqual(jdk["WB_JDK_IDENTITY"], base["WB_JDK_IDENTITY"])
        self.assertNotEqual(self.identity(self.doc(platform__logic="l2"))["WB_SET_IDENTITY"], base["WB_SET_IDENTITY"])
        self.assertEqual(self.identity(self.doc(), manifest="actions.toml"), {})

    def test_the_uses_identity_moves_with_the_bytes_of_a_used_third_entry_or_hold(self):
        """A pure check's key takes WB_USES_IDENTITY: the SHA-256 of each third entry [uses] names and of each hold
        that applies to the project. Bytes it does not use, and a hold for another consumer, leave it alone."""
        base = self.identity(self.doc())["WB_USES_IDENTITY"]
        self.assertTrue(base)
        self.assertNotEqual(self.identity(self.doc(third__ui={"sha256": "2" * 64}))["WB_USES_IDENTITY"], base)
        self.assertNotEqual(self.identity(self.doc(third__ui={"files": {"runtime": "1" * 64}}))["WB_USES_IDENTITY"],
                            base)
        unused = self.doc(third__gson={"sha256": "3" * 64})
        self.assertEqual(self.identity(unused)["WB_USES_IDENTITY"], base)
        unused["third"]["gson"]["sha256"] = "4" * 64
        self.assertEqual(self.identity(unused)["WB_USES_IDENTITY"], base)
        held = {"commit": "a" * 40, "artifacts": {"mod": {"sha256": "5" * 64}}}
        mine = self.identity(self.doc(holds__cube=held))["WB_USES_IDENTITY"]
        self.assertNotEqual(mine, base)
        moved = {"commit": "a" * 40, "artifacts": {"mod": {"sha256": "6" * 64}}}
        self.assertNotEqual(self.identity(self.doc(holds__cube=moved))["WB_USES_IDENTITY"], mine)
        self.assertEqual(self.identity(self.doc(**{"holds__cube:mod@other": held}))["WB_USES_IDENTITY"], base)
        self.assertNotEqual(self.identity(self.doc(**{"holds__cube:mod@game": held}))["WB_USES_IDENTITY"], base)
        bare = self.doc()
        bare["third"] = {}
        self.assertEqual(self.identity(bare)["WB_USES_IDENTITY"], "")  # nothing used: no line in the key


class PythonLookup(unittest.TestCase):
    """ci.matrix finds a version wherever the host keeps it, and takes only an interpreter that says it is that one."""

    @classmethod
    def setUpClass(cls):
        for module in ("build", "ci"):
            sys.path.insert(0, str(REPO / "modules" / module))
        from wb_ci import matrix
        cls.matrix = matrix

    def test_a_version_is_taken_only_from_an_interpreter_that_is_it(self):
        from unittest import mock
        answers = {"a": ("/py/a", "3.10.1"), "b": ("/py/b", "3.11.2")}
        with mock.patch.object(self.matrix, "_candidates", return_value=[["a"], ["b"], ["gone"]]), \
                mock.patch.object(self.matrix, "_ask", side_effect=lambda argv: answers.get(argv[0])):
            self.assertEqual(self.matrix.find_python("3.11"), "/py/b")
            self.assertEqual(self.matrix.find_python("3.11.2"), "/py/b")
            self.assertIsNone(self.matrix.find_python("3.11.3"))
            self.assertIsNone(self.matrix.find_python("3.1"))  # 3.10 is not 3.1
            self.assertEqual(self.matrix.find_python("pypy3.10"), "/py/a")  # not a version: the first answer


class Matrix(unittest.TestCase):
    """ci.matrix: a command run per Python in a clean clone; failures and missing Pythons are findings."""

    @classmethod
    def setUpClass(cls):
        for module in ("tools", "build", "lab", "ci"):
            sys.path.insert(0, str(REPO / "modules" / module))
        from wb_ci import matrix
        cls.matrix = matrix
        cls.root = Path(tempfile.mkdtemp(prefix="wb-matrix-"))
        cls.repo = cls.root / "repo"
        cls.repo.mkdir()
        git(cls.repo, "init", "-q", "-b", "main")
        (cls.repo / "requirements.txt").write_text("", encoding="utf-8")
        (cls.repo / "check.py").write_text(CHECK.format(code=0), encoding="utf-8")
        (cls.repo / "pkg" / "src").mkdir(parents=True)  # a package whose tests run in its folder with src on the path
        (cls.repo / "pkg" / "src" / "mod.py").write_text('NAME = "from src"\n', encoding="utf-8")
        (cls.repo / "pkg" / "run.py").write_text('import os\nimport mod\nprint(mod.NAME, os.environ["LANE"])\n',
                                                 encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "passes")
        cls.good = git(cls.repo, "rev-parse", "HEAD")
        (cls.repo / "check.py").write_text(CHECK.format(code=3), encoding="utf-8")
        git(cls.repo, "commit", "-q", "-am", "fails")
        cls.bad = git(cls.repo, "rev-parse", "HEAD")
        cls.linked = cls.root / "linked"  # a linked worktree whose HEAD is the passing commit
        git(cls.repo, "worktree", "add", "-q", "--detach", str(cls.linked), cls.good)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.root, ignore_errors=True)

    def context(self, name):
        from wb_core.module import Context
        return Context({"job": "direct", "command": "ci.matrix", "module": "ci", "work": str(self.root / name / "work"),
                        "out": str(self.root / name / "out"), "module_config": {}}, lambda *a, **k: None)

    def run_matrix(self, name, checkout, pythons, commit="", requirements=(), script="check.py", folder="", env=None):
        ctx = self.context(name)
        result = self.matrix.matrix(ctx, str(checkout), ["{python}", script], list(pythons), commit,
                                    list(requirements), 120, folder, env)
        return ctx, result

    def test_a_linked_worktree_runs_its_own_head(self):
        ctx, result = self.run_matrix("linked", self.linked, [sys.executable])
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(result["commit"], self.good)
        [one] = result["results"]
        self.assertEqual((one["exit"], one["version"]), (0, sys.version.split()[0]))
        self.assertEqual(one["tail"], [f"on {sys.version.split()[0]} {OWN_KIND}"])
        record = json.loads((self.root / "linked" / "out" / "matrix.json").read_text(encoding="utf-8"))
        self.assertEqual(record["schema"], "wb.ci.matrix/1")
        self.assertFalse((self.root / "linked" / "work" / "tree").exists())

    def test_a_failing_version_and_a_missing_one_are_findings(self):
        ctx, result = self.run_matrix("bad", self.repo, [sys.executable, "9.99"])
        self.assertEqual(result["commit"], self.bad)
        self.assertIn(f"Python {sys.version.split()[0]} exited 3: on {sys.version.split()[0]} {OWN_KIND}", ctx.findings)
        self.assertIn("no Python 9.99 on this host", ctx.findings)

    def test_requirements_give_each_version_its_own_environment(self):
        ctx, result = self.run_matrix("venv", self.repo, [sys.executable], commit=self.good,
                                      requirements=["requirements.txt"])
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(result["results"][0]["tail"], [f"on {sys.version.split()[0]} venv"])

    def test_a_folder_and_env_reach_the_command(self):
        ctx, result = self.run_matrix("folder", self.repo, [sys.executable], commit=self.good, script="run.py",
                                      folder="pkg", env={"PYTHONPATH": "src", "LANE": "one"})
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(result["results"][0]["tail"], ["from src one"])
        record = json.loads((self.root / "folder" / "out" / "matrix.json").read_text(encoding="utf-8"))
        self.assertEqual((record["folder"], record["env"]), ("pkg", ["LANE", "PYTHONPATH"]))

    def test_usage_errors_are_refused_and_leave_no_clone(self):
        from wb_core.module import ParamError
        ctx = self.context("usage")
        for command, commit, requirements, folder in ((["python", "check.py"], "", [], ""),
                                                      (["{python}", "check.py"], "nope", [], ""),
                                                      (["{python}", "check.py"], "", [], "../elsewhere"),
                                                      (["{python}", "check.py"], "", ["missing.txt"], ""),
                                                      (["{python}", "check.py"], "", [], "nowhere")):
            with self.subTest(command=command, commit=commit, requirements=requirements, folder=folder):
                with self.assertRaises(ParamError):
                    self.matrix.matrix(ctx, str(self.repo), command, [sys.executable], commit, requirements, 60,
                                       folder)
                self.assertFalse((self.root / "usage" / "work" / "tree").exists())


HOST_PROJECT = """schema = 1
gate = ["plain"]

[project]
name = "demo"

[checks.plain]
steps = [["{python}", "-c", "import pathlib; print(pathlib.Path('src/a.txt').read_text())"]]

[checks.native]
on = "host"
steps = [["{python}", "-c", "import os, sys; sys.exit(3 if os.environ.get('WB_TURN_TOKEN') else 0)"]]

[checks.glcheck]
on = "host"
gpu = true
steps = [["{python}", "-B", "turn.py", "{run_dir}/turn.json"]]
"""

# A gpu check's step, standing in for a launcher that joins a held turn (joined() in RivenShaders' tools/gpu_turn.py):
# the token it was given must be the one the lock's holder wrote, under the default name and the machine's alias.
TURN_STEP = """import json, os, sys
from pathlib import Path
token, lock = os.environ.get("WB_TURN_TOKEN"), os.environ.get("WB_LEASE_FILE")
with open(lock, "rb", buffering=0) as stream:
    stream.seek(1)
    owner = json.loads(stream.read(65536).decode("utf-8"))
Path(sys.argv[1]).parent.mkdir(parents=True, exist_ok=True)
Path(sys.argv[1]).write_text(json.dumps({"token": token, "owner": owner.get("turnToken"),
                                         "alias": os.environ.get("OLD_TURN"), "lane": os.environ.get("WB_TURN_LANE")}))
sys.exit(0 if token and token == owner.get("turnToken") == os.environ.get("OLD_TURN") else 4)
"""


class HostChecks(unittest.TestCase):
    """ci.host-run: a trusted project's host checks from a clean clone on the host, the gpu ones under a turn of the
    GPU lease that their steps join, recorded where ci.run records; an untrusted project is refused first."""

    @classmethod
    def setUpClass(cls):
        for folder in ("modules/tools", "modules/build", "modules/lab", "modules/ci", "host"):
            sys.path.insert(0, str(REPO / folder))
        from wb_ci import commands, host
        cls.commands, cls.host = commands, host
        cls.root = Path(tempfile.mkdtemp(prefix="wb-host-checks-"))
        cls.repo = cls.root / "Demo"
        (cls.repo / "src").mkdir(parents=True)
        git(cls.repo, "init", "-q", "-b", "main")
        (cls.repo / "src" / "a.txt").write_text("hello", encoding="utf-8")
        (cls.repo / "project.toml").write_text(HOST_PROJECT, encoding="utf-8")
        (cls.repo / "turn.py").write_text(TURN_STEP, encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "demo")
        cls.head = git(cls.repo, "rev-parse", "HEAD")
        cls.config = cls.root / "machine-config"  # an empty machine config: paths are taken as given
        cls.config.mkdir()

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        from unittest import mock
        self.base = Path(tempfile.mkdtemp(prefix="run-", dir=self.root))
        self.records = self.base / "records"
        self.lab = {"home": str(self.base / "lab"), "trusted": ["demo"], "env": {"OLD_TURN": "token"}}
        patcher = mock.patch.dict(os.environ, {"WB_CONFIG": str(self.config),
                                               "WB_LEASE_FILE": str(self.base / "lease" / "gpu.lock"),
                                               "WB_COORDINATION_DIR": str(self.base / "coordination")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def context(self, job="h1"):
        from wb_core.module import Context
        config = {"projects": {"demo": {"repo": str(self.repo), "jdk": ""}}, "records": str(self.records),
                  "store": str(self.base / "out" / "store")}
        return Context({"job": job, "command": "ci.host-run", "module": "ci", "machine": "host", "lab": self.lab,
                        "work": str(self.base / job / "work"), "out": str(self.base / job / "out"),
                        "module_config": config}, lambda *a, **k: None)

    def host_run(self, checks, job="h1", **params):
        ctx = self.context(job)
        return ctx, self.host.host_run(ctx, "demo", checks, commit=self.head, **params)

    def test_an_untrusted_project_is_refused_before_anything_runs(self):
        from wb_core.module import ParamError
        self.lab["trusted"] = ["other"]
        with self.assertRaisesRegex(ParamError, r"demo is not in \[lab\] trusted"):
            self.host_run(["native"])
        self.assertFalse(self.records.exists())                       # no record folder made
        self.assertFalse((self.base / "lab" / "wb-state").exists())   # no clone, no Gradle home, no environment
        self.assertFalse((self.base / "lease").exists())              # no turn asked for

    def test_gpu_checks_run_under_the_lease_and_the_others_without_it(self):
        from unittest import mock
        turns, clean = [], []
        fake = self.base / "fake.lock"  # what a holder writes from byte 1: the turn's token
        fake.write_bytes(b" " + json.dumps({"turnToken": "t1"}).encode())

        @__import__("contextlib").contextmanager
        def turn(ctx, project, checks, ended):
            turns.append(list(checks))
            yield {"WB_TURN_TOKEN": "t1", "OLD_TURN": "t1", "WB_LEASE_FILE": str(fake), "WB_TURN_LANE": "check-demo"}
            clean.append(ended.get("clean"))
        with mock.patch.object(self.host, "_turn", turn), \
                mock.patch.dict(os.environ, {"WB_TURN_TOKEN": ""}):
            ctx, result = self.host_run(["native"])
            self.assertEqual((ctx.outcome, result["passed"], result["leased"]), ("ok", ["native"], []))
            self.assertEqual(turns, [])                                # no gpu check: no turn
            ctx, result = self.host_run(["native", "glcheck"], job="h2", if_needed=False)
        self.assertEqual(turns, [["glcheck"]])                         # one turn, for the gpu check alone
        self.assertEqual(clean, [True])                                # it passed: the short cooldown may follow
        self.assertEqual(ctx.outcome, "ok", (ctx.findings, ctx.reasons))
        self.assertEqual(result["runs"], ["h2", "h2-gpu"])
        self.assertEqual(sorted(result["passed"]), ["glcheck", "native"])
        self.assertEqual(result["leased"], ["glcheck"])
        with mock.patch.object(self.host, "_turn", turn):
            ctx, result = self.host_run(["glcheck"], job="h3")
        self.assertEqual(turns, [["glcheck"]])                         # passed for this tree: no turn taken again
        self.assertEqual((ctx.outcome, result["passed"]), ("ok", []))
        # Cold: no earlier pass stands in, so the gpu check takes its turn and runs again, with WB_COLD for Gradle.
        seen = []
        real = self.commands._engine

        def engine(ctx, root, jobs_file, options, env, *rest, **kw):
            seen.append((dict(options), env.get("WB_COLD")))
            return real(ctx, root, jobs_file, options, env, *rest, **kw)
        with mock.patch.object(self.host, "_turn", turn), mock.patch.object(self.commands, "_engine", engine):
            ctx, result = self.host_run(["native", "glcheck"], job="h4", cold=True)
        self.assertEqual(turns, [["glcheck"], ["glcheck"]])
        self.assertEqual((ctx.outcome, sorted(result["passed"])), ("ok", ["glcheck", "native"]))
        self.assertEqual([(o["no_cache"], o["if_needed"], o["dry_run"], cold) for o, cold in seen],
                         [(True, False, False, "1")] * 2)              # no probe: the plan of a cold run is all of it

    def test_a_gpu_checks_steps_join_the_turn_and_the_records_keep_the_pass(self):
        from wb_host import lease as leases
        ctx, result = self.host_run(["native", "glcheck"])
        self.assertEqual(ctx.outcome, "ok", (ctx.findings, ctx.reasons))
        self.assertEqual(sorted(result["passed"]), ["glcheck", "native"])
        self.assertEqual(result["commit"], self.head)
        joined = json.loads((self.records / "demo" / "h1-gpu" / "turn.json").read_text(encoding="utf-8"))
        self.assertEqual(joined["token"], joined["owner"])             # the token of the turn that held the lock
        self.assertEqual(joined["lane"], "check-demo")
        lock = self.base / "lease" / "gpu.lock"
        self.assertFalse(leases.occupied(lock))                        # released after the run
        self.assertIn("releasedUtc", leases.owner(lock))
        for run in ("h1", "h1-gpu"):
            self.assertTrue((self.records / "demo" / run / "summary.json").is_file())
        self.assertFalse((self.base / "lab" / "wb-state" / "ci" / "trees" / "demo-h1").exists())  # the clone is gone
        again = self.host_run(["native", "glcheck"], job="h3")[1]
        self.assertEqual(again["passed"], [])                          # recorded by tree: both already passed

    def gated(self, job, step="0", **params):
        """A host run of ``native`` in a project whose gate lists it beside the container's ``plain``."""
        repo = self.base / "Gated"
        if not repo.is_dir():
            (repo / "src").mkdir(parents=True)
            git(repo, "init", "-q", "-b", "main")
            (repo / "src" / "a.txt").write_text("hello", encoding="utf-8")
            git(repo, "add", "-A")
        text = HOST_PROJECT.replace('gate = ["plain"]', 'gate = ["plain", "native"]')
        (repo / "project.toml").write_text(text.replace("sys.exit(3 if os.environ.get('WB_TURN_TOKEN') else 0)",
                                                        f"sys.exit({step})"), encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "--allow-empty", "-m", f"gated, native exits {step}")
        head, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
        ctx = self.context(job)
        ctx.config["projects"]["demo"]["repo"] = str(repo)
        return ctx, self.host.host_run(ctx, "demo", ["native"], commit=head, **params), head, tree

    def test_a_gate_host_checks_pass_is_in_the_store_and_the_gate_record_needs_both_halves(self):
        from wb_ci import sandbox
        from wb_core import passes
        store = self.base / "out" / "store"
        ctx, result, head, tree = self.gated("g0", dry_run=True)
        self.assertFalse((store / "passes").exists())                   # a dry run vouches for nothing
        ctx, result, head, tree = self.gated("g1")
        self.assertEqual((ctx.outcome, result["passed"]), ("ok", ["native"]), (ctx.findings, ctx.reasons))
        found = list((store / "passes" / "demo" / tree).glob("*.json"))
        self.assertEqual([p.name.split(".")[0] for p in found], ["native"], found)
        record = json.loads(found[0].read_text(encoding="utf-8"))
        self.assertEqual((record["runner"], record["job"], record["commit"]), ("host", "g1", head))
        self.assertEqual(record["key"], passes.key("native", tree, record["identity"]))  # the container rule's key
        self.assertIsNone(passes.read_gate(store, "demo", tree))        # the container half has not passed
        self.assertEqual(sandbox.host_pass(store, "demo", tree, "native"), "g1")
        self.assertIsNone(sandbox.host_pass(store, "demo", "0" * 40, "native"))  # another tree's pass is not this one's
        # The container half passes (ci.run's record), and the host run is asked again. Nothing runs: the records
        # by tree vouch for the pass, as they do for a tree passed before the Store kept host passes. The gate
        # record is written by whichever half comes last.
        passes.write(store, "demo", tree, "plain", passes.key("plain", tree, record["identity"]),
                     {"commit": head, "identity": record["identity"], "runner": "sha256:image"})
        self.assertIsNone(sandbox.host_pass(store, "demo", tree, "plain"))  # no host run wrote that one
        found[0].unlink()
        ctx, result, _, _ = self.gated("g2")
        self.assertEqual((ctx.outcome, result["passed"]), ("ok", []))
        again = json.loads(found[0].read_text(encoding="utf-8"))
        self.assertEqual((again["job"], again["runner"]), ("g2", "host"))
        self.assertIn("earlier run", again["vouched_by"])
        gate = passes.read_gate(store, "demo", tree)
        self.assertEqual(sorted(gate["checks"]), ["native", "plain"])
        self.assertEqual(gate["checks"]["native"], record["key"])

    def test_a_gate_host_check_that_fails_has_no_pass_and_the_push_gate_refuses_its_tree(self):
        from orthrus_tools import actions
        from wb_ci import sandbox
        store = self.base / "out" / "store"
        ctx, result, head, tree = self.gated("f1", step="5")
        self.assertEqual((ctx.outcome, result["failed"]), ("finding", ["native"]))
        self.assertEqual(list((store / "passes").glob("demo/*/*.json")), [])
        self.assertIsNone(sandbox.host_pass(store, "demo", tree, "native"))
        ctx = self.context("f2")
        ctx.config["projects"]["demo"]["repo"] = str(self.base / "Gated")
        config = actions.load(self.base / "Gated")
        config.runs = self.commands._records(ctx, "demo")
        refused = actions.gate_check(config, "demo", [f"refs/heads/x {head} refs/heads/x {'0' * 40}"])
        self.assertEqual(len(refused), 1, refused)
        self.assertIn("native", refused[0]["reason"])

    def test_the_pass_keys_of_a_gate_cover_its_host_checks(self):
        from orthrus_tools import actions
        from wb_core import passes
        ctx, result, head, tree = self.gated("k1")
        identity, keys = self.commands.pass_keys(self.context("k2"), actions.load(self.base / "Gated"), tree, {})
        self.assertEqual(sorted(keys), ["glcheck", "native", "plain"])
        self.assertEqual(keys["native"], passes.key("native", tree, identity))

    def test_a_pass_the_store_cannot_take_is_said_and_not_left_as_ok(self):
        from unittest import mock
        from wb_core import passes
        from wb_core.module import EnvironmentProblem
        with mock.patch.object(passes, "write", side_effect=OSError("read-only file system")):
            with self.assertRaisesRegex(EnvironmentProblem, "native passed, but no pass record could be written"):
                self.gated("w1")

    def test_a_container_check_is_left_to_ci_run(self):
        from wb_core.module import ParamError
        with self.assertRaisesRegex(ParamError, "plain run.* in the container"):
            self.host_run(["plain"])
        with self.assertRaisesRegex(ParamError, "no check nope"):
            self.host_run(["nope"])

    def test_the_container_run_leaves_host_checks_out(self):
        from wb_core.module import ParamError
        from orthrus_tools import actions
        config = actions.load(self.repo)
        ctx = self.context("c1")
        self.assertEqual(self.commands._container_targets(ctx, config, ["all"]), ["plain"])
        self.assertEqual(self.commands._container_targets(ctx, config, ["gate"]), ["gate"])  # as asked
        with self.assertRaisesRegex(ParamError, "run.* on the host"):
            self.commands._container_targets(ctx, config, ["glcheck"])

    def test_records_must_be_a_folder_the_host_reaches(self):
        from wb_core.module import EnvironmentProblem
        ctx = self.context("r1")
        ctx.config.pop("records")
        with self.assertRaisesRegex(EnvironmentProblem, r"records are nowhere.*set \[paths\] out"):
            self.commands._records(ctx, "demo")

    def test_a_project_may_carry_the_root_of_its_new_history(self):
        ctx = self.context("root1")
        ctx.config["projects"]["demo"]["root"] = "a" * 40
        entry = self.commands._project(ctx, "demo")
        self.assertEqual(entry["root"], "a" * 40)
        self.assertEqual(entry["repo"], str(self.repo))

    def test_an_unknown_project_key_is_still_refused(self):
        from wb_core.module import EnvironmentProblem
        ctx = self.context("root2")
        ctx.config["projects"]["demo"].update({"root": "a" * 40, "rooot": "x"})
        with self.assertRaisesRegex(EnvironmentProblem, r"unknown key\(s\) rooot"):
            self.commands._project(ctx, "demo")


class CheckSplit(unittest.TestCase):
    """wb check: the container checks it is asked for go to ci.run, the host checks to ci.host-run; no names is the
    gate, as before."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(REPO / "sdk" / "python"))
        from wb import check, workspace
        cls.check, cls.workspace = check, workspace
        cls.root = Path(tempfile.mkdtemp(prefix="wb-check-split-"))
        cls.repo = cls.root / "Demo"
        cls.repo.mkdir()
        git(cls.repo, "init", "-q", "-b", "main")
        (cls.repo / "project.toml").write_text(HOST_PROJECT, encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "demo")
        cls.head = git(cls.repo, "rev-parse", "HEAD")
        space = workspace.Workspace.__new__(workspace.Workspace)
        space.values, space.ci = {"paths": {"out": str(cls.root / "out")}}, {}
        space._projects = None
        cls.space = space
        cls.project = workspace.Project("demo", {}, cls.repo, workspace.common_dir(cls.repo))

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.root, ignore_errors=True)

    def split(self, *names):
        return self.check.split(self.space, self.project, self.head, list(names))

    def gated(self):
        """A commit of the project whose gate lists the host check ``native`` beside ``plain``."""
        (self.repo / "project.toml").write_text(
            HOST_PROJECT.replace('gate = ["plain"]', 'gate = ["plain", "native"]'), encoding="utf-8")
        git(self.repo, "commit", "-q", "--allow-empty", "-am", "gated")
        return git(self.repo, "rev-parse", "HEAD")

    def test_no_names_is_both_halves_of_a_gate_that_lists_a_host_check(self):
        gated = self.gated()
        both = {"container": ["plain"], "host": ["native"]}
        self.assertEqual(self.check.gate(self.space, self.project, gated), both)
        self.assertEqual(self.check.split(self.space, self.project, gated, []), both)
        self.assertEqual(self.check.split(self.space, self.project, gated, ["gate"]), both)
        self.assertEqual(self.check.gate(self.space, self.project, self.head), {"container": ["plain"], "host": []})

    def test_names_split_by_where_their_checks_run(self):
        self.assertEqual(self.split("all"), {"container": ["plain"], "host": ["native", "glcheck"]})
        self.assertEqual(self.split("plain", "glcheck"), {"container": ["plain"], "host": ["glcheck"]})
        self.assertEqual(self.split("native"), {"container": [], "host": ["native"]})
        self.assertEqual(self.split("gate"), {"container": ["gate"], "host": []})  # no host check: as given
        self.assertEqual(self.split(), {"container": [], "host": []})                # the gate, as before
        self.assertEqual(self.split("nope"), {"container": ["nope"], "host": []})    # ci.run says what is wrong

    def test_wb_check_submits_each_part_where_it_runs(self):
        import argparse
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from wb import cli
        from wb.client import Envelope
        submitted, outcomes = [], {}

        class Job:
            def __init__(self, command, params):
                self.id = f"j{len(submitted)}"
                self.command = command

            def wait(self, timeout=None):
                outcome = outcomes.get(self.command, "ok")
                return Envelope(state="settled", outcome=outcome, code=0 if outcome == "ok" else 1,
                                command=self.command, job=self.id)

        class Client:
            def submit(self, command, params):
                submitted.append((command, params))
                return Job(command, params)

        space = self.space
        space.project_for = lambda folder: (self.project, self.repo)
        space.would_be = lambda top: {"commit": self.head, "tree": "t" * 40, "dirty": False, "head": self.head}

        def check(*names, **flags):
            submitted.clear()
            args = argparse.Namespace(names=list(names), stand_in=None, quiet=True, timeout=None, json=False,
                                      **{"again": False, "cold": False, "keep_going": False, "status": False,
                                         **flags})
            err = io.StringIO()
            with mock.patch.object(self.workspace, "Workspace", return_value=space), \
                    mock.patch("wb.setwork.resolve", return_value=""), \
                    mock.patch.object(cli, "_client", return_value=Client()), \
                    redirect_stdout(io.StringIO()), redirect_stderr(err):
                code = cli.cmd_check(args)
            return code, list(submitted), err.getvalue()

        code, runs, said = check("plain", "glcheck")
        self.assertEqual(code, 0)
        self.assertEqual([(c, p.get("checks")) for c, p in runs],
                         [("ci.run", ["plain"]), ("ci.host-run", ["glcheck"])])
        self.assertFalse([p for _, p in runs if {"workflow", "jobs"} & set(p)])  # the old names are not sent
        self.assertIn("in the container: plain (ok); on the host: glcheck (ok)", said)
        code, runs, _ = check()
        self.assertEqual([(c, sorted(p)) for c, p in runs], [("ci.run", ["commit", "project"])])  # the gate, as before
        code, runs, said = check("native")
        self.assertEqual([c for c, _ in runs], ["ci.host-run"])
        self.assertIn("on the host: native", said)
        # A gate that lists a host check: no names runs both halves, and either one failing fails the check.
        gated = self.gated()
        space.would_be = lambda top: {"commit": gated, "tree": "t" * 40, "dirty": False, "head": gated}
        code, runs, said = check()
        self.assertEqual(code, 0)
        self.assertEqual([(c, p.get("checks")) for c, p in runs],
                         [("ci.run", ["plain"]), ("ci.host-run", ["native"])])
        self.assertIn("in the container: plain (ok); on the host: native (ok)", said)
        # --again, --cold and --keep-going go to both halves.
        code, runs, _ = check(again=True, cold=True, keep_going=True)
        self.assertEqual([(c, p.get("if_needed"), p.get("cold"), p.get("keep_going")) for c, p in runs],
                         [("ci.run", False, True, True), ("ci.host-run", False, True, True)])
        code, runs, _ = check()
        self.assertFalse([p for _, p in runs if {"if_needed", "cold", "keep_going"} & set(p)])  # the defaults stand
        outcomes["ci.host-run"] = "finding"
        code, runs, said = check()
        self.assertEqual(code, 1)                                      # the container half passing is not the gate
        self.assertIn("on the host: native (finding)", said)
        # --status asks ci.status for this worktree's HEAD, by its folder; it runs nothing and takes no names.
        code, runs, _ = check(status=True)
        self.assertEqual(runs, [("ci.status", {"project": self.project.name, "checkout": str(self.repo)})])
        code, runs, said = check("plain", status=True)
        self.assertEqual((code, runs), (2, []))
        self.assertIn("--status answers whether HEAD of this worktree passed", said)


class SetLandLanders(unittest.TestCase):
    """set.land checks [modules.ci] landers itself, by the caller wb land sends, unless the landing is dry: a second
    guard behind the client's. Refused before anything is read, so a context with config alone is enough."""

    def land(self, landers, caller, dry=False):
        for module in ("tools", "build", "ci"):  # wb_ci.land reads the engine, which reads wb_build
            sys.path.insert(0, str(REPO / "modules" / module))
        from wb_ci import land
        from wb_core.module import ParamError

        class Ctx:
            config = {"landers": landers}
        with self.assertRaises(ParamError) as raised:
            land.land(Ctx(), landing="lbyhand", base="0" * 40, projects={}, caller=caller, dry=dry)
        return str(raised.exception)

    def test_a_caller_the_landers_list_does_not_hold_is_refused(self):
        for caller, named in (("lee", "lee"), ("", "not named")):
            with self.subTest(caller=caller):
                said = self.land(["kim", "ann"], caller)
                self.assertEqual(said, f"only kim, ann may land on this machine ([modules.ci] landers), and this "
                                       f"landing's caller is {named}; a dry landing (dry=true) is open to anyone")

    def test_a_lander_a_dry_landing_and_an_empty_list_go_on(self):
        for landers, caller, dry in ((["kim"], "kim", False), (["kim"], "lee", True), ([], "lee", False)):
            with self.subTest(landers=landers, caller=caller, dry=dry):  # on to the next refusal: nothing to land
                self.assertIn("nothing to land", self.land(landers, caller, dry))


if __name__ == "__main__":
    unittest.main()
