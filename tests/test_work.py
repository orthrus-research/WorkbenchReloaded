"""wb work: a Work's members are cut from the remote's default branch, a name in use is refused with the fix, a
worktree made by hand is adopted, finish removes only members that hold nothing unsaved, and sweep finishes every
Work whose members are all merged and hold nothing unsaved."""

import argparse
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401

from wb import work  # noqa: E402
from wb.workspace import Workspace  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class Config:
    def __init__(self, values, folder):
        self.values, self.folder = values, folder


class Work(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name).resolve()
        remote = self.root / "remote.git"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(remote))
        seed = self.root / "seed"
        git(self.root, "clone", "-q", str(remote), str(seed))
        (seed / "a.txt").write_text("a\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "one")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.repo = self.root / "Demo"
        git(self.root, "clone", "-q", str(remote), str(self.repo))
        git(self.repo, "remote", "set-head", "origin", "main")
        self.values = {"workspace": {"work": str(self.root / "work")},
                       "modules": {"ci": {"projects_root": str(self.root), "records": str(self.root / "records"),
                                          "projects": {"demo": {"repo": "Demo"}}}}}
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        subprocess.run(["git", "worktree", "prune"], cwd=self.repo, capture_output=True)
        self.folder.cleanup()

    def wb(self, action, *names, everything=False, where=None, remote=False, yes=False):
        os.chdir(where or self.root)
        out, err = io.StringIO(), io.StringIO()
        with mock_workspace(self.values, self.root), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = work.main(argparse.Namespace(action=action, names=list(names), all=everything, remote=remote,
                                                yes=yes))
        return code, out.getvalue(), err.getvalue()

    def test_start_cuts_members_from_the_remote_and_refuses_a_name_in_use(self):
        code, out, _ = self.wb("start", "feat/ore-depth", "demo")
        self.assertEqual(code, 0, out)
        member = self.root / "work" / "feat-ore-depth" / "demo"
        self.assertEqual(git(member, "rev-parse", "--abbrev-ref", "HEAD"), "feat/ore-depth")
        self.assertEqual(git(member, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "origin/main"))
        self.assertTrue(out.strip().endswith(f"cd {member}"))
        code, _, err = self.wb("start", "feat/ore-depth", "demo")
        self.assertEqual(code, 2)
        self.assertIn("exists already", err)

    def test_start_cuts_from_the_line_while_the_branch_is_behind_it(self):
        import json
        home = self.root / "set.git"  # a Set whose line for demo is one commit ahead of the remote's main
        git(self.root, "init", "-q", "--bare", "-b", "main", str(home))
        (self.repo / "a.txt").write_text("landed\n", encoding="utf-8")
        git(self.repo, "commit", "-q", "-am", "landed, branch behind")
        line = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "reset", "-q", "--hard", "origin/main")

        def set_names(commit):
            seed = self.root / "set-seed"
            if not seed.is_dir():
                git(self.root, "clone", "-q", str(home), str(seed))
            (seed / "set.json").write_text(json.dumps({"projects": {"demo": {"commit": commit, "branch": "main"}}}),
                                           encoding="utf-8")
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", "set")
            git(seed, "push", "-q", "origin", "HEAD:main")
        set_names(line)
        self.values["workspace"]["set"] = str(home)
        code, out, err = self.wb("start", "feat/next", "demo")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(git(self.root / "work" / "feat-next" / "demo", "rev-parse", "HEAD"), line)
        self.assertIn("its line in the Set (origin/main is behind it", out + err)
        # The branch at its line, or past it: the remote's branch, as ever.
        set_names(git(self.repo, "rev-parse", "origin/main"))
        code, out, err = self.wb("start", "feat/after", "demo")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(git(self.root / "work" / "feat-after" / "demo", "rev-parse", "HEAD"),
                         git(self.repo, "rev-parse", "origin/main"))
        self.assertIn("from origin/main at", out + err)

    def test_a_configured_remote_is_cut_from_and_finished_against_instead_of_origin(self):
        forge = self.root / "forge.git"  # [workspace] remote names a second remote, a commit ahead of origin
        git(self.root, "clone", "-q", "--bare", str(self.root / "remote.git"), str(forge))
        seed = self.root / "forge-seed"
        git(self.root, "clone", "-q", str(forge), str(seed))
        (seed / "a.txt").write_text("forge\n", encoding="utf-8")
        git(seed, "commit", "-q", "-am", "only on the forge")
        git(seed, "push", "-q", "origin", "HEAD:main")
        git(self.repo, "remote", "add", "forge", str(forge))
        git(self.repo, "fetch", "-q", "forge")
        git(self.repo, "remote", "set-head", "forge", "main")
        self.values["workspace"]["remote"] = "forge"
        code, out, err = self.wb("start", "fix/forged", "demo")
        self.assertEqual(code, 0, out + err)
        topic = self.root / "work" / "fix-forged"
        member = topic / "demo"
        self.assertEqual(git(member, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "forge/main"))
        self.assertNotEqual(git(member, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "origin/main"))
        self.assertIn("from forge/main at", out + err)
        # Pushed to the forge and held by its main: finish --remote deletes it there, and origin is never asked.
        git(member, "push", "-q", "forge", "fix/forged")
        code, out, err = self.wb("finish", where=topic, remote=True)
        self.assertEqual(code, 0, out + err)
        self.assertIn("is in forge/main", out + err)
        self.assertEqual(git(forge, "branch", "--list", "fix/forged"), "")
        self.assertEqual(git(self.root / "remote.git", "branch", "--list", "fix/forged"), "")

    def test_a_remote_name_git_would_misread_is_refused(self):
        for name in ("--upload-pack=touch", "https://example.invalid/x.git", "a b"):
            self.values["workspace"]["remote"] = name
            code, out, err = self.wb("start", "fix/misread", "demo")
            self.assertEqual(code, 2, out + err)
            self.assertIn("[workspace] remote is", out + err)
        self.assertFalse((self.root / "work" / "fix-misread").exists())

    def test_finish_removes_what_holds_nothing_and_keeps_unsaved_work(self):
        self.wb("start", "fix/one", "demo")
        topic = self.root / "work" / "fix-one"
        member = topic / "demo"
        (member / "build").mkdir()
        (member / "build" / "out.bin").write_text("scratch", encoding="utf-8")
        (member / "core" / "build").mkdir(parents=True)  # a subproject's build output is scratch too
        (member / "core" / "build" / "out.bin").write_text("scratch", encoding="utf-8")
        (member / "notes.txt").write_text("unsaved", encoding="utf-8")
        for cache, ignores_itself in ((".lint_cache", True), ("core/.test_cache", False)):  # a tool's cache is scratch
            (member / cache / "v1").mkdir(parents=True)
            (member / cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n",
                                                         encoding="utf-8")
            (member / cache / "v1" / "entry").write_text("cached", encoding="utf-8")
            if ignores_itself:
                (member / cache / ".gitignore").write_text("*\n", encoding="utf-8")
        (member / "kept").mkdir()  # a folder that only looks like one is not
        (member / "kept" / "CACHEDIR.TAG").write_text("not a cache\n", encoding="utf-8")
        self.assertEqual(sorted(line[3:] for line in work._unsaved(member)), ["kept/CACHEDIR.TAG", "notes.txt"])
        shutil.rmtree(member / "kept")
        code, out, _ = self.wb("finish", where=topic)
        self.assertEqual(code, 1)
        self.assertIn("kept", out)
        self.assertTrue(member.is_dir())
        (member / "notes.txt").unlink()
        code, out, _ = self.wb("finish", where=topic)
        self.assertEqual(code, 0, out)
        self.assertFalse(member.exists())
        self.assertIn("deleted here", out)  # the branch had nothing origin/main lacks
        self.assertNotIn("--delete", out)  # it was never pushed, so there is no remote copy to delete
        self.assertFalse((topic / ".set").exists())  # the Work's revision goes with its last member

    def test_finish_passes_over_python_caches_and_judges_the_branch_by_the_remote_as_it_is_now(self):
        self.wb("start", "fix/two", "demo")
        topic = self.root / "work" / "fix-two"
        member = topic / "demo"
        (member / "b.txt").write_text("b\n", encoding="utf-8")
        git(member, "add", "-A")
        git(member, "commit", "-q", "-m", "two")
        (member / "pkg" / "__pycache__").mkdir(parents=True)
        (member / "pkg" / "__pycache__" / "m.pyc").write_text("cache", encoding="utf-8")
        # Merged on the remote since this clone last fetched, and into a branch that is not the default.
        git(self.root / "remote.git", "fetch", "-q", str(self.repo), "fix/two:line")
        code, out, _ = self.wb("finish", where=topic)
        self.assertEqual(code, 0, out)
        self.assertFalse(member.exists())
        self.assertIn("is in origin/line, so it was deleted here", out)

    def test_finish_keeps_a_branch_no_remote_branch_holds(self):
        self.wb("start", "fix/three", "demo")
        topic = self.root / "work" / "fix-three"
        member = topic / "demo"
        (member / "c.txt").write_text("c\n", encoding="utf-8")
        git(member, "add", "-A")
        git(member, "commit", "-q", "-m", "three")
        git(member, "push", "-q", "origin", "fix/three")  # its own remote copy does not make it merged
        code, out, _ = self.wb("finish", where=topic)
        self.assertEqual(code, 0, out)
        self.assertIn("so it was kept", out)
        self.assertTrue(git(self.repo, "rev-parse", "--verify", "fix/three"))

    def test_finish_deletes_a_merged_branch_on_the_remote_only_when_asked(self):
        remote = self.root / "remote.git"
        for branch, asked in (("fix/told", False), ("fix/done", True)):
            self.wb("start", branch, "demo")
            topic = self.root / "work" / branch.replace("/", "-")
            member = topic / "demo"
            (member / "a.txt").write_text(branch, encoding="utf-8")
            git(member, "commit", "-q", "-am", branch)
            git(member, "push", "-q", "origin", branch)
            git(member, "push", "-q", "origin", f"{branch}:main")  # merged on the remote
            code, out, err = self.wb("finish", where=topic, remote=asked)
            self.assertEqual(code, 0, out + err)
            there = git(remote, "for-each-ref", "--format=%(refname)", f"refs/heads/{branch}")
            if asked:
                self.assertIn("deleted here and on the remote", out + err)
                self.assertEqual(there, "")
            else:
                self.assertIn("wb work finish --remote", out + err)  # said, and left where it is
                self.assertEqual(there, f"refs/heads/{branch}")

    def test_finish_deletes_a_merged_branch_though_the_local_default_branch_is_behind(self):
        self.wb("start", "fix/behind", "demo")
        topic = self.root / "work" / "fix-behind"
        member = topic / "demo"
        (member / "a.txt").write_text("merged", encoding="utf-8")
        git(member, "commit", "-q", "-am", "merged")
        git(member, "push", "-q", "origin", "fix/behind:main")  # merged on the remote; the checkout's main stays behind
        self.assertNotEqual(git(self.repo, "rev-parse", "main"), git(member, "rev-parse", "HEAD"))
        code, out, err = self.wb("finish", where=topic)
        self.assertEqual(code, 0, out + err)
        self.assertIn("is in origin/main, so it was deleted here", out)
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/fix/behind"), "")

    def test_finish_says_so_when_git_keeps_the_merged_branch(self):
        self.wb("start", "fix/held", "demo")
        topic = self.root / "work" / "fix-held"
        other = self.root / "elsewhere"
        git(self.repo, "worktree", "add", "-q", "--force", str(other), "fix/held")  # checked out in a second worktree
        git(other, "push", "-q", "origin", "fix/held")
        code, out, err = self.wb("finish", where=topic, remote=True)
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("deleted here", out)
        self.assertIn("is in origin/main, but it was kept here: ", out)
        self.assertIn(str(other), out)  # git's own words name what uses it
        self.assertTrue(out.strip().splitlines()[-2].endswith("; it was deleted on the remote"), out)
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/fix/held"),
                         "refs/heads/fix/held")
        self.assertEqual(git(self.root / "remote.git", "for-each-ref", "--format=%(refname)", "refs/heads/fix/held"),
                         "")

    def test_finish_keeps_a_remote_branch_that_holds_more_than_was_merged(self):
        remote, seed = self.root / "remote.git", self.root / "seed"
        self.wb("start", "fix/more", "demo")
        topic = self.root / "work" / "fix-more"
        member = topic / "demo"
        (member / "a.txt").write_text("merged", encoding="utf-8")
        git(member, "commit", "-q", "-am", "merged")
        git(member, "push", "-q", "origin", "fix/more")
        git(member, "push", "-q", "origin", "fix/more:main")
        git(seed, "fetch", "-q", "origin")  # somebody else pushes one more commit to the branch
        git(seed, "checkout", "-q", "-b", "fix/more", "origin/fix/more")
        (seed / "b.txt").write_text("not merged", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "more")
        git(seed, "push", "-q", "origin", "fix/more")
        ahead = git(seed, "rev-parse", "HEAD")
        code, out, err = self.wb("finish", where=topic, remote=True)
        self.assertEqual(code, 0, out + err)
        self.assertIn("the remote keeps it", out + err)
        self.assertIn("has commits origin/main lacks", out + err)
        self.assertEqual(git(remote, "rev-parse", "refs/heads/fix/more"), ahead)
        # A branch other work is cut from is never deleted, whatever holds it.
        said = work._delete_there(self.repo, "main", ahead, "origin/main", {"main", ""})
        self.assertIn("the remote keeps main", said)
        self.assertEqual(git(remote, "for-each-ref", "--format=%(refname)", "refs/heads/main"), "refs/heads/main")

    def sweep(self, **options):
        """A sweep's exit code and lines, and the folders its git fetched in."""
        fetched, real = [], work.git

        def counted(cwd, *args, **kwargs):
            if args[:1] == ("fetch",):
                fetched.append(cwd)
            return real(cwd, *args, **kwargs)
        with mock.patch.object(work, "git", counted):
            code, out, err = self.wb("sweep", **options)
        return code, (out + err).splitlines(), fetched

    def test_sweep_lists_every_work_and_removes_only_the_finished_ones_when_asked(self):
        works = self.root / "work"
        merged, unsaved, unmerged = (works / name / "demo" for name in ("fix-merged", "fix-unsaved", "fix-unmerged"))
        for branch in ("fix/merged", "fix/unsaved", "fix/unmerged"):
            self.wb("start", branch, "demo")
        for member in (merged, unmerged):
            (member / "a.txt").write_text(member.parent.name, encoding="utf-8")
            git(member, "commit", "-q", "-am", member.parent.name)
        git(merged, "push", "-q", "origin", "fix/merged:main")  # merged on the remote; the checkout's main is behind
        (unsaved / "notes.txt").write_text("unsaved", encoding="utf-8")
        (works / "stray.txt").write_text("not a Work", encoding="utf-8")
        (works / "empty").mkdir()  # what a finished Work left: nothing, or nothing but its .set
        (works / "old").mkdir()
        (works / "old" / ".set").write_text("{}", encoding="utf-8")
        (works / "notes").mkdir()
        (works / "notes" / "keep.txt").write_text("someone's notes", encoding="utf-8")

        def branches():
            return git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/fix").split()
        code, said, fetched = self.sweep(where=merged)  # listed from inside a Work too
        self.assertEqual(code, 0, said)
        self.assertEqual(said, [
            "fix-merged: finished: every member is merged and holds nothing unsaved",
            "fix-unmerged: kept: demo's branch fix/unmerged has commits no remote branch holds",
            "fix-unsaved: kept: demo holds 1 unsaved file(s), for example notes.txt",
            f"2 other entries under {works}: not a Work, left as found",
            "1 of 3 Work(s) finished, and 2 folder(s) a finished Work left empty: wb work sweep --yes removes those"])
        self.assertTrue((works / "empty").is_dir() and (works / "old" / ".set").is_file())  # listed, not removed
        self.assertEqual(fetched, [self.repo])  # one fetch for the three Works of one repository
        self.assertTrue(merged.is_dir() and unsaved.is_dir() and unmerged.is_dir())
        self.assertEqual(branches(), ["fix/merged", "fix/unmerged", "fix/unsaved"])
        code, said, _ = self.sweep(yes=True, where=merged)  # never the Work the shell stands in
        self.assertEqual(code, 0, said)
        self.assertEqual((said[0], said[-1]), ("fix-merged: skipped, you stand in it",
                                               "removed 0 of 3 Work(s) and 2 of 2 folder(s) a finished Work left empty"))
        self.assertTrue(merged.is_dir())
        self.assertFalse((works / "empty").exists() or (works / "old").exists())
        code, said, fetched = self.sweep(yes=True)
        self.assertEqual(code, 0, said)
        self.assertEqual(said[-1], "removed 1 of 3 Work(s)")
        self.assertIn("demo: branch fix/merged is in origin/main, so it was deleted here", said)
        self.assertEqual(fetched, [self.repo])
        self.assertFalse(merged.parent.exists())
        self.assertTrue(unsaved.is_dir() and unmerged.is_dir())
        self.assertEqual(branches(), ["fix/unmerged", "fix/unsaved"])
        self.assertEqual((works / "stray.txt").read_text(encoding="utf-8"), "not a Work")
        self.assertEqual((works / "notes" / "keep.txt").read_text(encoding="utf-8"), "someone's notes")
        self.assertEqual(git(self.root / "remote.git", "for-each-ref", "--format=%(refname)", "refs/heads"),
                         "refs/heads/main")  # and nothing was deleted on the remote

    def test_sweep_keeps_what_finish_could_not_judge(self):
        works = self.root / "work"
        for branch in ("fix/moved", "fix/loose", "fix/other"):
            self.wb("start", branch, "demo")
        git(works / "fix-moved" / "demo", "checkout", "-q", "--detach")
        git(self.root, "clone", "-q", str(self.root / "remote.git"), str(works / "fix-loose" / "other"))
        git(self.repo, "worktree", "add", "-q", "-b", "fix/else", str(works / "fix-other" / "zeta"), "origin/main")
        code, said, _ = self.sweep(yes=True)
        self.assertEqual(code, 0, said)
        self.assertEqual(said, [
            "fix-loose: kept: other is not a registered project's worktree",
            "fix-moved: kept: demo is on no branch",
            "fix-other: kept: zeta is on fix/else, another branch than the Work's",
            "removed 0 of 3 Work(s)"])
        for kept in ("fix-moved/demo", "fix-loose/demo", "fix-loose/other", "fix-other/demo", "fix-other/zeta"):
            self.assertTrue((works / kept).is_dir(), kept)

    def test_a_project_with_no_remote_is_worked_in_its_own_repository(self):
        local = self.root / "Local"
        git(self.root, "init", "-q", "-b", "main", str(local))
        (local / "a.txt").write_text("a\n", encoding="utf-8")
        git(local, "add", "-A")
        git(local, "commit", "-q", "-m", "one")
        self.values["modules"]["ci"]["projects"]["local"] = {"repo": "Local"}
        code, out, err = self.wb("start", "fix/solo", "local")
        self.assertEqual(code, 0, out + err)
        topic = self.root / "work" / "fix-solo"
        member = topic / "local"
        self.assertEqual(git(member, "rev-parse", "HEAD"), git(local, "rev-parse", "main"))
        self.assertIn("from main of its own checkout (it has no remote)", out)
        (member / "b.txt").write_text("b\n", encoding="utf-8")
        git(member, "add", "-A")
        git(member, "commit", "-q", "-m", "two")
        code, out, err = self.wb("sweep")
        self.assertIn("fix-solo: kept: local's branch fix/solo has commits no other branch holds", out + err)
        code, out, err = self.wb("finish", where=topic)  # nothing else holds it: the branch stays
        self.assertEqual(code, 0, out + err)
        self.assertIn("branch fix/solo has commits main lacks, so it was kept", out)
        self.assertTrue(git(local, "rev-parse", "--verify", "fix/solo"))
        git(local, "merge", "-q", "--ff-only", "fix/solo")  # its checkout's branch takes it
        git(local, "worktree", "add", "-q", str(member), "fix/solo")
        code, out, err = self.wb("finish", where=topic)
        self.assertEqual(code, 0, out + err)
        self.assertIn("branch fix/solo is in main, so it was deleted here", out)
        self.assertEqual(git(local, "branch", "--list", "fix/solo"), "")
        self.assertFalse(topic.exists())
        git(local, "checkout", "-q", "--detach")  # no remote and no branch: nothing to cut from
        code, _, err = self.wb("start", "fix/next", "local")
        self.assertEqual(code, 2)
        self.assertIn("has no remote named origin, and its checkout", err)
        self.assertNotIn("set-head", err)

    def test_a_hand_made_worktree_is_adopted_and_a_main_checkout_is_not(self):
        hand = self.root / "hand-wt"
        git(self.repo, "worktree", "add", "-q", "-b", "topic/x", str(hand), "origin/main")
        code, out, err = self.wb("adopt", str(hand), where=hand)  # from inside it too: the folder moves under you
        self.assertEqual(code, 0, out + err)
        adopted = self.root / "work" / "topic-x" / "demo"
        self.assertTrue((adopted / "a.txt").is_file())
        self.assertFalse(hand.exists())
        code, out, err = self.wb("adopt", str(adopted), where=adopted)  # asked again: it is where it belongs
        self.assertEqual(code, 0, out + err)
        self.assertIn("in its Work already", out + err)
        code, _, err = self.wb("adopt", str(self.repo))
        self.assertEqual(code, 2)
        self.assertIn("main checkout", err)


@contextlib.contextmanager
def mock_workspace(values, root):
    original = work.Workspace
    work.Workspace = lambda: Workspace(Config(values, root / "config"))
    try:
        yield
    finally:
        work.Workspace = original


if __name__ == "__main__":
    unittest.main()
