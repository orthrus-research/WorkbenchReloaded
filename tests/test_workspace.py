"""The workspace on the host: a worktree's project is found by its repository, the tree it would commit is written
by the host's own git (changes, deletions and ignored files as git sees them) without moving any ref, index or
file, and the push gate answers from git and CI's records with no daemon."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401  (puts the SDK and core on the path)

from wb import hooks, setup  # noqa: E402
from wb.workspace import Workspace, WorkspaceError  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class Config:
    def __init__(self, values, folder):
        self.values, self.folder = values, folder


class Trees(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        self.repo = root / "Demo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        (self.repo / "kept.txt").write_text("one\n", encoding="utf-8")
        (self.repo / "gone.txt").write_text("bye\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "one")
        self.linked = root / "Demo-wt"
        git(self.repo, "worktree", "add", "-q", "-b", "topic", str(self.linked))
        values = {"paths": {"out": str(root / "out")}, "modules": {"ci": {"projects_root": str(root),
                                     "projects": {"demo": {"repo": "Demo"}}}}}
        self.workspace = Workspace(Config(values, root / "config"))

    def tearDown(self):
        self.folder.cleanup()

    def test_a_linked_worktree_belongs_to_its_repositorys_project(self):
        project, top = self.workspace.project_for(self.linked)
        self.assertEqual((project.name, top.resolve()), ("demo", self.linked.resolve()))
        with self.assertRaises(WorkspaceError) as raised:
            self.workspace.project_for(Path(self.folder.name))
        self.assertIn("not in a git repository", str(raised.exception))

    def test_external_folders_come_from_the_config_alone(self):
        root = Path(self.folder.name)
        self.assertEqual(self.workspace.external(), [])  # none configured: none, whatever the environment holds
        self.assertIsNone(self.workspace.managed_by_another(self.linked))
        self.workspace.values["workspace"] = {"external": ["~/workspaces", str(root)]}
        self.assertEqual(self.workspace.external(), [Path.home() / "workspaces", root])
        self.assertEqual(self.workspace.managed_by_another(self.linked), root)
        self.workspace.values["workspace"] = {"external": str(root / "elsewhere")}  # one folder, as a string
        self.assertIsNone(self.workspace.managed_by_another(self.linked))

    def test_a_clean_worktree_is_tested_at_head(self):
        found = self.workspace.would_be(self.linked)
        self.assertFalse(found["dirty"])
        self.assertEqual(found["commit"], git(self.linked, "rev-parse", "HEAD"))

    def test_the_would_be_tree_is_what_git_would_commit_and_nothing_moves(self):
        (self.linked / "kept.txt").write_text("two\n", encoding="utf-8")
        (self.linked / "gone.txt").unlink()
        (self.linked / "new.txt").write_text("new\n", encoding="utf-8")
        (self.linked / "build").mkdir()
        (self.linked / "build" / "out.bin").write_text("ignored\n", encoding="utf-8")
        head, status = git(self.linked, "rev-parse", "HEAD"), git(self.linked, "status", "--porcelain")
        index = Path(git(self.linked, "rev-parse", "--path-format=absolute", "--git-path", "index")).read_bytes()
        found = self.workspace.would_be(self.linked)
        self.assertTrue(found["dirty"])
        names = git(self.linked, "ls-tree", "--name-only", found["tree"]).splitlines()
        self.assertEqual(sorted(names), [".gitignore", "kept.txt", "new.txt"])  # a deletion, no ignored file
        self.assertEqual(git(self.linked, "show", f"{found['tree']}:kept.txt"), "two")
        self.assertEqual(git(self.linked, "rev-parse", f"{found['commit']}^"), head)
        # Nothing moved: HEAD, the index, the working tree's status.
        self.assertEqual(git(self.linked, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.linked, "status", "--porcelain"), status)
        self.assertEqual(Path(git(self.linked, "rev-parse", "--path-format=absolute", "--git-path",
                                  "index")).read_bytes(), index)
        # The same tree a real commit of everything would make.
        git(self.linked, "add", "-A")
        self.assertEqual(git(self.linked, "write-tree"), found["tree"])

    def test_an_edit_as_old_as_the_index_is_seen(self):
        # Git reads a file whose recorded time is not older than its index: one edited in the same tick has the size
        # and time the index records. The copy of the index must be as old as the index, or that edit is missed.
        git(self.linked, "config", "core.trustctime", "false")  # no program can set a file's ctime
        kept = self.linked / "kept.txt"
        moment = 1_700_000_000
        os.utime(kept, (moment, moment))
        git(self.linked, "add", "kept.txt")
        kept.write_text("two\n", encoding="utf-8")
        os.utime(kept, (moment, moment))
        os.utime(git(self.linked, "rev-parse", "--path-format=absolute", "--git-path", "index"), (moment, moment))
        found = self.workspace.would_be(self.linked)
        self.assertTrue(found["dirty"])
        self.assertEqual(git(self.linked, "show", f"{found['tree']}:kept.txt"), "two")

    def test_the_would_be_tree_takes_crlf_as_the_hosts_git_does(self):
        # Git for Windows converts CRLF to LF on commit (core.autocrlf): a file whose only change is its line endings
        # is no change, a new CRLF text file goes in as LF, and a file marked binary keeps its bytes.
        git(self.linked, "config", "core.autocrlf", "true")
        (self.linked / ".gitattributes").write_text("*.bin -text\n", encoding="utf-8")
        git(self.linked, "add", ".gitattributes")
        git(self.linked, "commit", "-q", "-m", "attributes")
        (self.linked / "kept.txt").write_bytes(b"one\r\n")  # as a Windows checkout has it on disk
        self.assertFalse(self.workspace.would_be(self.linked)["dirty"])
        (self.linked / "new.txt").write_bytes(b"a\r\nb\r\n")
        (self.linked / "raw.bin").write_bytes(b"x\r\ny\r\n")
        found = self.workspace.would_be(self.linked)
        self.assertTrue(found["dirty"])
        blob = subprocess.run(["git", "cat-file", "blob", f"{found['tree']}:new.txt"], cwd=self.linked, check=True,
                              capture_output=True).stdout
        self.assertEqual(blob, b"a\nb\n")
        raw = subprocess.run(["git", "cat-file", "blob", f"{found['tree']}:raw.bin"], cwd=self.linked, check=True,
                             capture_output=True).stdout
        self.assertEqual(raw, b"x\r\ny\r\n")
        self.assertEqual(git(self.linked, "rev-parse", f"{found['tree']}:kept.txt"),
                         git(self.linked, "rev-parse", "HEAD:kept.txt"))  # line endings alone changed nothing
        git(self.linked, "add", "-A")
        self.assertEqual(git(self.linked, "write-tree"), found["tree"])


class Gate(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        self.repo = root / "Demo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "project.toml").write_text('schema = 1\ngate = ["check"]\n\n[project]\nname = "demo"\n\n'
                                                '[checks.check]\nsteps = [["{python}", "-c", "pass"]]\n',
                                                encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "jobs")
        self.sha = git(self.repo, "rev-parse", "HEAD")
        self.values = {"paths": {"out": str(root / "out")}, "modules": {"ci": {"projects_root": str(root),
                                          "projects": {"demo": {"repo": "Demo"}}}}}
        self.root = root

    def tearDown(self):
        self.folder.cleanup()

    def line(self):
        return [f"refs/heads/main {self.sha} refs/heads/main {'0' * 40}"]

    def test_an_untested_commit_is_refused_on_the_host(self):
        workspace = Workspace(Config(self.values, self.root / "config"))
        answer = workspace.gate(workspace.find(self.repo), self.line())
        self.assertTrue(answer["gated"])
        self.assertEqual(len(answer["refused"]), 1, answer)
        self.assertIn("has not passed check", answer["refused"][0]["reason"])

    def test_a_refusal_is_logged_with_its_ref_commit_and_reason_and_no_scrub_text(self):
        import contextlib
        import io
        from wb import hooks
        workspace = Workspace(Config(self.values, self.root / "config"))
        refused = [{"ref": "refs/heads/main", "commit": self.sha, "reason": "has not passed check\n(run wb check)"}]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(hooks._verdict(workspace, self.repo, "pre-push", ["line 3: someone@example.org"], refused), 1)
        line = (self.root / "config" / "run" / "hooks.log").read_text(encoding="utf-8").splitlines()[-1]
        self.assertIn(f"pre-push refused findings=1 refused=1 | refs/heads/main {self.sha[:12]}: has not passed check "
                      "(run wb check)", line)
        self.assertNotIn("example.org", line)  # what the scrub caught never goes into a log

    def test_a_commit_carrying_only_an_actions_toml_is_refused_as_having_no_project_toml(self):
        git(self.repo, "rm", "-q", "project.toml")
        (self.repo / "actions.toml").write_text(
            '[workflows]\nci = ["check"]\n\n[jobs.check]\nsteps = [{ name = "ok", run = ["python", "-c", "0"] }]\n',
            encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "the old route")
        self.sha = git(self.repo, "rev-parse", "HEAD")
        workspace = Workspace(Config(self.values, self.root / "config"))
        answer = workspace.gate(workspace.find(self.repo), self.line())
        self.assertEqual(len(answer["refused"]), 1, answer)
        self.assertIn("it has no project.toml", answer["refused"][0]["reason"])

    def test_a_project_whose_gate_is_off_is_not_gated(self):
        self.values["modules"]["ci"]["projects"]["demo"]["gate"] = False
        workspace = Workspace(Config(self.values, self.root / "config"))
        answer = workspace.gate(workspace.find(self.repo), self.line())
        self.assertEqual((answer["gated"], answer["refused"]), (False, []))


class HookText(unittest.TestCase):
    """What the hooks say when a push is refused or cannot be judged: what to fix, or to ask the owner; never the
    switch that skips the hook, and never `wb check` where a pass would not take the refusal."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.repo = root / "Demo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "f.txt").write_text("no jobs file here\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "plain")
        self.sha = git(self.repo, "rev-parse", "HEAD")
        values = {"paths": {"out": str(root / "out")}, "modules": {"ci": {"projects_root": str(root),
                                     "projects": {"demo": {"repo": "Demo"}}}}}
        self.workspace = Workspace(Config(values, root / "config"))

    def push(self, workspace) -> tuple[int, str]:
        import contextlib
        import io
        from unittest import mock
        saved, said = Path.cwd(), io.StringIO()
        try:
            os.chdir(self.repo)
            with mock.patch.object(hooks, "Workspace", workspace), mock.patch.object(hooks, "_log", lambda *a: None), \
                    contextlib.redirect_stderr(said):
                code = hooks.run("pre-push", ["origin", "url"],
                                 stdin=f"refs/heads/topic {self.sha} refs/heads/topic {'0' * 40}\n")
        finally:
            os.chdir(saved)
        return code, said.getvalue()

    def test_a_commit_with_no_jobs_file_is_told_to_merge_the_setup_or_ask_the_owner_and_not_to_run_wb_check(self):
        code, said = self.push(lambda: self.workspace)
        self.assertEqual(code, 1, said)
        self.assertIn("has no checks to judge it by: merge the CI setup into this branch", said)
        self.assertIn("ask the owner whether demo should be gated", said)
        self.assertNotIn("wb check", said)
        self.assertNotIn("--no-verify", said)
        answer = self.workspace.gate(self.workspace.find(self.repo), [f"HEAD {self.sha} HEAD {'0' * 40}"])
        self.assertTrue(answer["refused"][0]["own_fix"])

    def test_a_gate_that_cannot_answer_says_fix_it_or_ask_the_owner(self):
        def broken():
            raise WorkspaceError("no machine config")
        code, said = self.push(broken)
        self.assertEqual(code, 1, said)
        self.assertIn("the push gate could not answer: no machine config. Fix that and push again", said)
        self.assertIn("ask the owner", said)
        self.assertNotIn("--no-verify", said)

    def test_work_sync_names_wb_check_only_where_a_pass_would_take_the_refusal(self):
        from wb import setwork
        verdict = self.workspace.gate(self.workspace.find(self.repo), [f"HEAD {self.sha} HEAD {'0' * 40}"])
        said = setwork.lacks_pass("demo", self.sha, verdict)
        self.assertIn("has no checks to judge it by", said)
        self.assertNotIn("wb check", said)
        untested = {"gated": True, "refused": [{"ref": "HEAD", "commit": self.sha, "reason": "has not passed check"}]}
        self.assertTrue(setwork.lacks_pass("demo", self.sha, untested).endswith("has not passed check (wb check)"))
        self.assertEqual(setwork.lacks_pass("demo", self.sha, {"gated": True, "refused": []}), "")

    def test_no_hook_stub_suggests_skipping_the_hooks(self):
        for name in hooks.NAMES:
            with self.subTest(hook=name):
                self.assertNotIn("--no-verify", hooks.stub(name))
                self.assertIn("ask the owner", hooks.stub(name))

    def test_a_passed_push_names_its_project_once_after_the_prefix(self):
        workspace = self.workspace
        passed = {"gated": True, "refused": [], "required": ["build", "test"], "notes": []}

        class Passing:
            def __init__(self):
                self.config = workspace.config

            def find(self, root):
                return workspace.find(root)

            def gate(self, *args, **kwargs):
                return passed

            def root_refusals(self, *args, **kwargs):
                return []
        code, said = self.push(Passing)
        self.assertEqual(code, 0, said)
        self.assertIn("Workbench: every pushed commit of demo has passed build, test", said)
        self.assertNotIn("Workbench: demo:", said)

    def test_a_stub_an_older_setup_wrote_is_stale_and_the_current_one_is_not(self):
        common = self.repo / ".git"
        (common / "hooks").mkdir(exist_ok=True)
        for name in hooks.NAMES:
            (common / "hooks" / name).write_text(hooks.stub(name), encoding="utf-8")
        self.assertEqual(hooks.stale(common), [])
        older = hooks.stub("pre-push").replace("run wb setup in this repository, or ask the owner",
                                               "run wb setup (or commit with --no-verify)")
        (common / "hooks" / "pre-push").write_text(older, encoding="utf-8")
        (common / "hooks" / "commit-msg").write_text("#!/bin/sh\necho mine\n", encoding="utf-8")  # not Workbench's
        self.assertEqual(hooks.stale(common), ["pre-push"])
        import contextlib
        import io
        from unittest import mock
        from wb import setup
        with mock.patch.object(setup, "repositories", lambda *a: [("demo", common)]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = setup.report(self.workspace, [])
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("pre-push: written by an older wb setup and not the current stub; `wb setup --stubs` rewrites it",
                      out.getvalue())

    def test_setup_stubs_rewrites_only_the_stale_stubs_workbench_wrote(self):
        import contextlib
        import io
        from unittest import mock
        from wb import setup
        common = self.repo / ".git"
        (common / "hooks").mkdir(exist_ok=True)
        older = hooks.stub("pre-push").replace("run wb setup in this repository, or ask the owner",
                                               "run wb setup (or commit with --no-verify)")
        ci_hook = "#!/bin/sh\n# Written by Workbench (ci.hook): a push needs every required job passed.\n"
        mine = "#!/bin/sh\necho mine\n"
        other = self.repo.parent / "Other"
        (other / "hooks").mkdir(parents=True)
        (common / "hooks" / "pre-push").write_text(older, encoding="utf-8")
        (common / "hooks" / "pre-commit").write_text(hooks.stub("pre-commit"), encoding="utf-8")
        (common / "hooks" / "commit-msg").write_text(mine, encoding="utf-8")
        (other / "hooks" / "pre-push").write_text(ci_hook, encoding="utf-8")
        before = {path: path.stat().st_mtime_ns for path in (common / "hooks").iterdir()}
        with mock.patch.object(setup, "repositories", lambda *a: [("demo", common), ("other", other)]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(setup.stubs(self.workspace, []), 0)
        self.assertEqual(out.getvalue().strip(), "hooks: 1 stub refreshed in demo (pre-push), 1 in other (pre-push)")
        self.assertEqual((common / "hooks" / "pre-push").read_text(encoding="utf-8"), hooks.stub("pre-push"))
        self.assertEqual((other / "hooks" / "pre-push").read_text(encoding="utf-8"), hooks.stub("pre-push"))
        self.assertTrue(os.access(common / "hooks" / "pre-push", os.X_OK))
        self.assertEqual((common / "hooks" / "commit-msg").read_text(encoding="utf-8"), mine)  # not Workbench's
        for name in ("pre-commit", "commit-msg"):  # current or not Workbench's: not even rewritten
            self.assertEqual((common / "hooks" / name).stat().st_mtime_ns, before[common / "hooks" / name])
        self.assertEqual(sorted((common / "hooks").iterdir()), sorted(before))  # nothing added, no part left
        self.assertFalse((other / "hooks" / "commit-msg").exists())  # no stub is installed where none was
        with mock.patch.object(setup, "repositories", lambda *a: [("demo", common)]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(setup.stubs(self.workspace, []), 0)
        self.assertEqual(out.getvalue().strip(), "hooks: every Workbench stub is current")


class GateRecord(unittest.TestCase):
    """The pre-push hook reads the Store's gate record of a project.toml commit's tree; without one it falls back to
    CI's run summaries for this release, with a note. It reads files and git only, so a game holding the GPU lease
    holds no push up: one push is taken and another refused while the lease is held."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        self.root = root
        self.repo = root / "Demo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "project.toml").write_text('schema = 1\ngate = ["check"]\n\n[project]\nname = "demo"\n\n'
                                                '[checks.check]\nsteps = [["{python}", "-c", "pass"]]\n',
                                                encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "checks")
        self.passed = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "more.txt").write_text("more\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "more")
        self.unchecked = git(self.repo, "rev-parse", "HEAD")
        self.store = root / "out" / "store"
        from wb_core import passes
        tree = git(self.repo, "rev-parse", f"{self.passed}^{{tree}}")
        passes.write_gate(self.store, "demo", tree, {"commit": self.passed, "checks": {"check": "k"}})
        values = {"paths": {"out": str(root / "out")}, "modules": {"ci": {"projects_root": str(root),
                                     "projects": {"demo": {"repo": "Demo"}}}}}
        self.workspace = Workspace(Config(values, root / "config"))

    def tearDown(self):
        self.folder.cleanup()

    def line(self, sha):
        return f"refs/heads/topic {sha} refs/heads/topic {'0' * 40}"

    def test_the_gate_record_decides_and_a_tree_without_one_falls_back_with_a_note(self):
        answer = self.workspace.gate(self.workspace.find(self.repo), [self.line(self.passed)])
        self.assertEqual((answer["refused"], answer["notes"]), ([], []))
        answer = self.workspace.gate(self.workspace.find(self.repo), [self.line(self.unchecked)])
        self.assertEqual(len(answer["refused"]), 1, answer)
        self.assertIn("has not passed check", answer["refused"][0]["reason"])
        self.assertIn("no gate record in the Store", answer["notes"][0])

    def test_with_a_game_holding_the_lease_one_push_is_taken_and_another_refused(self):
        import contextlib
        import io
        import time
        from unittest import mock
        from wb_host import lease as leases
        game = leases.Lease(self.root / "Lab" / "lease" / "gpu.lock", {"lane": "play", "pid": os.getpid(),
                                                                         "note": "an open game session"})
        saved = Path.cwd()
        try:
            self.assertTrue(leases.occupied(self.root / "Lab" / "lease" / "gpu.lock"))
            os.chdir(self.repo)
            verdicts, said = {}, io.StringIO()
            started = time.monotonic()
            with mock.patch.object(hooks, "Workspace", lambda: self.workspace), contextlib.redirect_stderr(said):
                for name, sha in (("passed", self.passed), ("unchecked", self.unchecked)):
                    verdicts[name] = hooks.run("pre-push", ["origin", "url"], stdin=self.line(sha) + "\n")
            self.assertLess(time.monotonic() - started, 30)  # answered from files and git, never waiting on the lease
            self.assertTrue(leases.occupied(self.root / "Lab" / "lease" / "gpu.lock"))  # the game kept its lease
        finally:
            os.chdir(saved)
            game.close()
        self.assertEqual(verdicts, {"passed": 0, "unchecked": 1}, said.getvalue())
        self.assertIn("has not passed check", said.getvalue())
        self.assertIn("wb check", said.getvalue())


class PrivateForge(unittest.TestCase):
    """A working branch pushed to the private forge is scrubbed but not gated; main and the set-named branch still
    move only by landing there, and every push to any other host (GitHub) is gated and scrubbed. The forge is told by
    the host of git's remote URL, never by the remote's name."""

    FORGE = "http://forge.example.invalid:3000/org/demo.git"
    GITHUB = "https://github.com/org/demo.git"

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        self.root = root
        self.repo = root / "Demo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "project.toml").write_text('schema = 1\ngate = ["check"]\n\n[project]\nname = "demo"\n\n'
                                                '[checks.check]\nsteps = [["{python}", "-c", "pass"]]\n',
                                                encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "checks")
        self.unchecked = git(self.repo, "rev-parse", "HEAD")  # no gate record and no run: the gate refuses it
        # A Set whose line for demo names the branch "stable", so stable is demo's set-named branch.
        self.set = root / "set.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.set))
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "set.json").write_text(json.dumps({"projects": {"demo": {"commit": "0" * 40, "branch": "stable"}}}),
                                       encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "set")
        git(seed, "push", "-q", str(self.set), "main")
        self.values = {"workspace": {"set": str(self.set), "private_forges": ["forge.example.invalid:3000"]},
                       "paths": {"out": str(root / "out")}, "modules": {"ci": {"projects_root": str(root),
                                          "projects": {"demo": {"repo": "Demo"}}}}}
        self.workspace = Workspace(Config(self.values, root / "config"))

    def tearDown(self):
        self.folder.cleanup()

    def line(self, branch, sha=None):
        return f"refs/heads/{branch} {sha or self.unchecked} refs/heads/{branch} {'0' * 40}"

    def push(self, remote, url, *lines):
        import contextlib
        import io
        from unittest import mock
        saved, said = Path.cwd(), io.StringIO()
        try:
            os.chdir(self.repo)
            with mock.patch.object(hooks, "Workspace", lambda: self.workspace), contextlib.redirect_stderr(said):
                code = hooks.run("pre-push", [remote, url], stdin="".join(line + "\n" for line in lines))
        finally:
            os.chdir(saved)
        return code, said.getvalue()

    def test_a_working_branch_to_the_forge_is_not_gated(self):
        code, said = self.push("origin", self.FORGE, self.line("feat/fast"))
        self.assertEqual(code, 0, said)
        self.assertIn("scrubbed but not gated", said)
        self.assertRegex(said, r"Workbench: feat/fast of \w+ goes to the private forge")  # the prefix once
        self.assertNotIn("has not passed", said)
        log = (self.root / "config" / "run" / "hooks.log").read_text(encoding="utf-8").splitlines()[-1]
        self.assertIn("pre-push ok findings=0 refused=0 ungated=1", log)

    def test_a_working_branch_to_the_forge_is_still_scrubbed(self):
        (self.repo / ".local").mkdir()
        (self.repo / ".local" / "scrub-terms.txt").write_text("forbiddenword\n", encoding="utf-8")  # untracked
        (self.repo / "note.txt").write_text("a forbiddenword here\n", encoding="utf-8")
        git(self.repo, "add", "note.txt")
        git(self.repo, "commit", "-q", "-m", "note")
        sha = git(self.repo, "rev-parse", "HEAD")
        code, said = self.push("forgejo", self.FORGE, self.line("feat/fast", sha))
        self.assertEqual(code, 1, said)
        self.assertIn("scrub:", said)
        self.assertNotIn("has not passed", said)  # the scrub refused it; the gate was never asked

    def test_main_and_the_set_named_branch_to_the_forge_are_judged_as_anywhere(self):
        code, said = self.push("forgejo", self.FORGE, self.line("stable"))
        self.assertEqual(code, 1, said)
        self.assertIn("moves only by landing", said)
        code, said = self.push("forgejo", self.FORGE, self.line("main"))  # not the line's branch: the ordinary gate
        self.assertEqual(code, 1, said)
        self.assertIn("has not passed check", said)
        # A push of a working branch and main together: the branch is taken, main is still refused.
        answer = self.workspace.gate(self.workspace.find(self.repo), [self.line("feat/x"), self.line("main")],
                                     remote_url=self.FORGE)
        self.assertEqual(answer["ungated"], ["refs/heads/feat/x"])
        self.assertEqual([item["ref"] for item in answer["refused"]], ["refs/heads/main"])

    def test_any_push_to_github_is_gated_whatever_the_remote_is_called(self):
        for remote in ("origin", "github", "forgejo"):
            code, said = self.push(remote, self.GITHUB, self.line("feat/fast"))
            self.assertEqual(code, 1, said)
            self.assertIn("has not passed check", said)
            self.assertNotIn("scrubbed but not gated", said)

    def test_only_the_listed_host_and_port_count_as_the_forge(self):
        for url in ("http://forge.example.invalid:3001/org/demo.git",
                    "http://forge.example.invalid:3000@github.com/org/demo.git",  # scrub: allow
                    "https://forge.example.invalid.github.com/org/demo.git",
                    "git@github.com:org/demo.git", str(self.root / "bare.git"), "", None):
            self.assertIsNone(self.workspace.private_forge(url), url)
        for url in (self.FORGE, "http://user:token@FORGE.example.invalid:3000/org/demo.git"):  # scrub: allow
            self.assertEqual(self.workspace.private_forge(url), "forge.example.invalid:3000", url)
        self.values["workspace"]["private_forges"] = ["forge.example.invalid"]  # a host alone: any port, and scp form
        workspace = Workspace(Config(self.values, self.root / "config"))
        for url in ("ssh://git@forge.example.invalid:2222/org/demo.git", "git@forge.example.invalid:org/demo.git"):
            self.assertEqual(workspace.private_forge(url), "forge.example.invalid", url)

    def test_with_no_forge_listed_every_push_is_gated(self):
        del self.values["workspace"]["private_forges"]
        self.workspace = Workspace(Config(self.values, self.root / "config"))
        code, said = self.push("forgejo", self.FORGE, self.line("feat/fast"))
        self.assertEqual(code, 1, said)
        self.assertIn("has not passed check", said)


class PushEnvironment(unittest.TestCase):
    def test_the_pre_push_gate_reads_other_folders_although_git_set_git_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("one", "two"):
                (root / name).mkdir()
                git(root / name, "init", "-q", "-b", "main")
                (root / name / "f.txt").write_text(name, encoding="utf-8")
                git(root / name, "add", "-A")
                git(root / name, "commit", "-q", "-m", name)
            sha = git(root / "two", "rev-parse", "HEAD")
            saved = dict(os.environ)
            try:
                os.environ["GIT_DIR"] = str(root / "one" / ".git")  # what git sets for a hook in repository one
                for name in hooks.REPOSITORY_ENV:
                    os.environ.pop(name, None)
                self.assertEqual(git(root / "two", "rev-parse", "HEAD"), sha)  # read in its own folder again
            finally:
                os.environ.clear()
                os.environ.update(saved)
            self.assertIn("GIT_DIR", hooks.REPOSITORY_ENV)


class Stubs(unittest.TestCase):
    def test_a_stub_holds_no_path_and_runs_what_git_config_names(self):
        for name in hooks.NAMES:
            text = hooks.stub(name)
            self.assertIn(hooks.MARKER, text)
            self.assertIn('git config --get wb.cli', text)
            self.assertIn(f"hook {name}", text)
            self.assertNotIn(":\\", text)

    def test_the_cli_command_names_the_release_in_service(self):
        command = setup.cli_command()
        self.assertIn("current", command)  # never a working tree: a hook runs what wb deploy put in service
        self.assertTrue(command.endswith("/bin/wb"), command)


class Rules(unittest.TestCase):
    """The hooks with no machine rules file: they say they scrubbed on the built-in rules only, and still scrub."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.repo = Path(self.folder.name) / "Demo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.scrub = hooks._scrub()
        saved = (self.scrub.RULES_FILE, os.environ.pop("ORTHRUS_SCRUB_RULES_FILE", None), Path.cwd(), hooks._log)
        self.logged = []
        hooks._log = lambda workspace, root, name, verdict: self.logged.append((name, verdict))  # not the machine's log
        self.scrub.RULES_FILE = Path(self.folder.name) / "no-such-folder" / "scrub-rules.toml"
        os.chdir(self.repo)

        def restore():
            self.scrub.RULES_FILE, named, cwd, hooks._log = saved
            if named is not None:
                os.environ["ORTHRUS_SCRUB_RULES_FILE"] = named
            os.chdir(cwd)
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(restore)

    def commit_msg(self, text: str) -> tuple[int, str]:
        import contextlib
        import io
        message = self.repo / ".git" / "COMMIT_EDITMSG"
        message.write_text(text, encoding="utf-8")
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            code = hooks.run("commit-msg", [str(message)])
        return code, said.getvalue()

    def test_with_the_rules_file_missing_the_hooks_say_built_in_rules_only(self):
        code, said = self.commit_msg("Fix the reader\n")
        self.assertEqual(code, 0, said)
        self.assertIn(f"no scrub rules file at {self.scrub.RULES_FILE}", said)
        self.assertIn("the scrub ran on its built-in rules only", said)
        self.assertEqual(self.logged, [("commit-msg", "ok findings=0 refused=0")])
        code, said = self.commit_msg("Fix the reader\n\n" + "Generated" + "-by: a tool\n")
        self.assertEqual(code, 1, said)  # the built-in rules still refuse an attribution trailer
        self.assertIn("built-in rules only", said)

    def test_a_rules_file_that_is_named_but_missing_refuses(self):
        os.environ["ORTHRUS_SCRUB_RULES_FILE"] = str(Path(self.folder.name) / "named.toml")
        try:
            code, said = self.commit_msg("Fix the reader\n")
        finally:
            os.environ.pop("ORTHRUS_SCRUB_RULES_FILE", None)
        self.assertEqual(code, 1)
        self.assertIn("the scrub cannot load its rules", said)

    def test_with_the_rules_file_present_there_is_no_note(self):
        self.scrub.RULES_FILE.parent.mkdir(parents=True)
        self.scrub.RULES_FILE.write_text("", encoding="utf-8")
        code, said = self.commit_msg("Fix the reader\n")
        self.assertEqual(code, 0, said)
        self.assertNotIn("built-in rules only", said)


class RootGuard(unittest.TestCase):
    """A project whose history was replaced by a new root names it as [modules.ci.projects.<name>] root, and the
    pre-push hook then refuses every pushed commit (branch, tag or landing ref, to any remote, gated or not) that does
    not descend from it or that also reaches another root; a branch cut from the new root is taken, a repository that
    lacks the root is refused until it fetches it, and a project with no root set is not asked."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.root = root
        self.repo = root / "Demo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "f.txt").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "old one")
        (self.repo / "f.txt").write_text("two\n", encoding="utf-8")
        git(self.repo, "commit", "-q", "-am", "old two")
        self.old = git(self.repo, "rev-parse", "HEAD")  # the old history's tip
        self.new = git(self.repo, "commit-tree", f"{self.old}^{{tree}}", "-m", "new root")  # the same tree, no parent
        git(self.repo, "branch", "-f", "fresh", self.new)
        git(self.repo, "checkout", "-q", "fresh")
        (self.repo / "g.txt").write_text("on the new history\n", encoding="utf-8")
        git(self.repo, "add", "g.txt")
        git(self.repo, "commit", "-q", "-m", "work on the new root")
        self.work = git(self.repo, "rev-parse", "HEAD")
        self.merged = git(self.repo, "commit-tree", f"{self.work}^{{tree}}", "-p", self.work, "-p", self.old, "-m",
                          "merge the old history in")

    def workspace(self, root: str | None) -> Workspace:
        entry = {"repo": "Demo", "gate": False, **({"root": root} if root else {})}
        values = {"paths": {"out": str(self.root / "out")}, "modules": {"ci": {"projects_root": str(self.root),
                                     "projects": {"demo": entry}}}}
        return Workspace(Config(values, self.root / "config"))

    def push(self, workspace, *pushed: tuple[str, str]) -> tuple[int, str]:
        import contextlib
        import io
        from unittest import mock
        saved, said = Path.cwd(), io.StringIO()
        stdin = "".join(f"{ref} {sha} {ref} {'0' * 40}\n" for ref, sha in pushed)
        try:
            os.chdir(self.repo)
            with mock.patch.object(hooks, "Workspace", lambda: workspace), mock.patch.object(hooks, "_log",
                                                                                           lambda *a: None), \
                    contextlib.redirect_stderr(said):
                code = hooks.run("pre-push", ["origin", "https://github.com/org/demo.git"], stdin=stdin)
        finally:
            os.chdir(saved)
        return code, said.getvalue()

    def test_a_branch_from_the_new_root_is_taken(self):
        code, said = self.push(self.workspace(self.new), ("refs/heads/fresh", self.work),
                               ("refs/heads/main", self.new))
        self.assertEqual(code, 0, said)

    def test_a_branch_tag_or_landing_ref_from_the_old_history_is_refused(self):
        for ref in ("refs/heads/old-topic", "refs/tags/v0.1", "refs/landed/l1"):
            code, said = self.push(self.workspace(self.new), (ref, self.old))
            self.assertEqual(code, 1, said)
            self.assertIn("is on an old history of demo", said)
            self.assertIn("never published again", said)
            self.assertNotIn("wb check", said)  # a pass would not take it

    def test_a_merge_of_the_old_history_is_refused(self):
        code, said = self.push(self.workspace(self.new), ("refs/heads/fresh", self.merged))
        self.assertEqual(code, 1, said)
        self.assertIn(f"also reaches {git(self.repo, 'rev-list', '--max-parents=0', self.old)[:12]}", said)

    def test_a_repository_without_the_root_is_refused_until_it_fetches_it(self):
        code, said = self.push(self.workspace("1" * 40), ("refs/heads/fresh", self.work))
        self.assertEqual(code, 1, said)
        self.assertIn("which this repository does not have: fetch the new history", said)

    def test_a_root_that_is_not_a_full_commit_id_refuses_every_push_and_says_so(self):
        for root in (self.new[:12], self.new[:39] + "g"):
            code, said = self.push(self.workspace(root), ("refs/heads/fresh", self.work))
            self.assertEqual(code, 1, said)
            self.assertIn(f"root is {root!r}, which is not a commit id", said)
            self.assertIn("full 40-hex SHA", said)
            self.assertNotIn("old history", said)  # never the misleading refusal of a commit on the new history
        code, said = self.push(self.workspace(self.new.upper()), ("refs/heads/fresh", self.work))
        self.assertEqual(code, 0, said)  # the case of the digits does not matter

    def test_a_real_push_through_the_hook_refuses_the_old_history_and_takes_the_new(self):
        remote = self.root / "remote.git"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        config = self.root / "config"
        config.mkdir(exist_ok=True)
        (config / "workbench.toml").write_text(
            f"[paths]\nout = '{self.root / 'out'}'\n\n[modules.ci]\nprojects_root = '{self.root}'\n\n"
            f"[modules.ci.projects.demo]\nrepo = 'Demo'\ngate = false\nroot = '{self.new}'\n", encoding="utf-8")
        hook = self.repo / ".git" / "hooks" / "pre-push"
        hook.write_text(hooks.stub("pre-push"), encoding="utf-8")
        hook.chmod(0o755)
        git(self.repo, "config", "wb.cli", str(harness.REPO / "bin" / "wb"))
        env = {**os.environ, "WB_CONFIG": str(config)}
        pushed = subprocess.run(["git", "push", "origin", f"{self.old}:refs/heads/old-topic"], cwd=self.repo,
                                capture_output=True, text=True, env=env)
        self.assertNotEqual(pushed.returncode, 0, pushed.stderr)
        self.assertIn("is on an old history of demo", pushed.stderr)
        self.assertEqual(git(remote, "for-each-ref"), "")  # nothing reached the remote
        pushed = subprocess.run(["git", "push", "origin", "fresh"], cwd=self.repo, capture_output=True, text=True,
                                env=env)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(git(remote, "rev-parse", "fresh"), self.work)

    def test_a_deletion_is_not_judged_and_no_root_set_asks_nothing(self):
        code, said = self.push(self.workspace(self.new), ("refs/heads/old-topic", "0" * 40))
        self.assertEqual(code, 0, said)
        code, said = self.push(self.workspace(None), ("refs/heads/old-topic", self.old))
        self.assertEqual(code, 0, said)


if __name__ == "__main__":
    unittest.main()
