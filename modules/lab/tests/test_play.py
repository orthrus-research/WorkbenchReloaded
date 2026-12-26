"""wb play's own parts: the target it plays, the line that says which set revision it resolves at, its key=value
inputs, and how a quiet play records its claim. (The build and the session it runs are lab.build's and lab.run's,
tested beside them; how a quiet play gets the lease and a quiet machine is test_quiet_play's.)"""

import contextlib
import io
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO / "core"), str(REPO / "sdk" / "python"), str(REPO / "host"), str(REPO / "modules" / "lab")]

from wb import play  # noqa: E402


class Play(unittest.TestCase):
    def test_a_target_names_a_project_a_revision_and_a_launch(self):
        self.assertEqual(play.parse_target("riven"), {"project": "riven", "rev": None, "launch": "default"})
        self.assertEqual(play.parse_target("riven@set:canonical"),
                         {"project": "riven", "rev": "set", "launch": "canonical"})
        self.assertEqual(play.parse_target(None), {"project": None, "rev": None, "launch": "default"})
        self.assertEqual(play.parse_target(":canonical")["launch"], "canonical")
        with self.assertRaises(ValueError):
            play.parse_target("Riven!")

    def test_a_target_with_its_launch_before_its_revision_is_refused_with_the_order_it_takes(self):
        for given, meant in (("cubature:ids@head", "cubature@head:ids"),
                             ("orthlib:writer-probe@head", "orthlib@head:writer-probe"),
                             (":canonical@set", "@set:canonical")):
            with self.subTest(target=given):
                with self.assertRaises(ValueError) as raised:
                    play.parse_target(given)
                self.assertIn("is not [project][@ref|@set|@head][:launch]", str(raised.exception))
                self.assertTrue(str(raised.exception).endswith(f"; did you mean {meant}?"), str(raised.exception))
                play.parse_target(meant)  # and the suggestion is a target
        for given in ("Riven!", "riven:a:b@head", "riven:bad launch@head", "riven@head:x@set"):
            with self.subTest(target=given):
                with self.assertRaises(ValueError) as raised:
                    play.parse_target(given)
                self.assertNotIn("did you mean", str(raised.exception))

    def test_the_resolution_line_says_which_set_and_the_file_it_read(self):
        source = Path("/work/cubature/.set")
        self.assertEqual(play.set_line("a" * 40, "b" * 40, 3, source), f"set aaaaaaa ({source}, 3 behind)")
        self.assertEqual(play.set_line("b" * 40, "b" * 40, 0, source), "set bbbbbbb (head)")
        self.assertEqual(play.set_line("b" * 40, "b" * 40, None, None), "set bbbbbbb (head)")
        self.assertEqual(play.set_line("a" * 40, "b" * 40, None, source), f"set aaaaaaa ({source}, ? behind)")

    def test_a_driver_runs_from_the_launch_project_tree_at_its_commit(self):
        doc = {"project": "riven", "commit": "a" * 40}
        top = Path("/work/riven")
        self.assertEqual(play.driver_root(doc, top, "a" * 40), top)
        with self.assertRaisesRegex(ValueError, "play from a worktree of riven"):
            play.driver_root(doc, None, None)
        with self.assertRaisesRegex(ValueError, "bbbbbbbbbbbb checked out"):
            play.driver_root(doc, top, "b" * 40)

    def test_a_driver_without_a_worktree_at_the_launchs_commit_runs_from_its_exported_tree(self):
        doc = {"project": "riven", "commit": "a" * 40, "tree": "c" * 40}
        exported = Path("/lab/driver-trees") / ("c" * 40)
        asked = []

        def export(d):
            asked.append(d)
            return exported
        top = Path("/work/riven")
        self.assertEqual(play.driver_root(doc, None, None, export), exported)  # --from, from anywhere
        self.assertEqual(play.driver_root(doc, top, "b" * 40, export), exported)  # a worktree at another commit
        self.assertEqual(play.driver_root(doc, top, "a" * 40, export), top)  # a worktree at it: itself
        self.assertEqual(asked, [doc, doc])

    def test_the_launchs_tree_is_exported_once_for_a_driver(self):
        import subprocess
        import tempfile
        from types import SimpleNamespace
        from unittest import mock
        root = Path(tempfile.mkdtemp(prefix="wb-play-"))
        self.addCleanup(__import__("shutil").rmtree, root, ignore_errors=True)
        repo = root / "riven"
        (repo / "tools").mkdir(parents=True)
        (repo / "tools" / "game_test.py").write_text("print('ok')\n", encoding="utf-8")

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                                  text=True).stdout.strip()
        git("init", "-q")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "first")
        commit, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
        (repo / "tools" / "game_test.py").write_text("print('changed, not committed')\n", encoding="utf-8")
        projects = {"riven": SimpleNamespace(repo=repo)}
        with mock.patch("wb.workspace.Workspace") as workspace, contextlib.redirect_stderr(io.StringIO()) as said:
            workspace.return_value.projects.return_value = projects
            folder = play.export_driver_tree(root / "lab", {"project": "riven", "commit": commit, "tree": tree})
            self.assertEqual(folder, root / "lab" / "driver-trees" / tree)
            self.assertEqual((folder / "tools" / "game_test.py").read_text(), "print('ok')\n")  # the commit's bytes
            self.assertIn(f"riven's tree at {commit[:12]}, exported", said.getvalue())
            with self.assertRaisesRegex(ValueError, "has no tree dddddddddddd of riven.*fetch it there"):
                play.export_driver_tree(root / "lab", {"project": "riven", "commit": commit, "tree": "d" * 40})
            with self.assertRaisesRegex(ValueError, "not a registered project"):
                play.export_driver_tree(root / "lab", {"project": "other", "commit": commit})

    def test_a_checkout_off_the_line_is_refused_naming_only_routes_that_work(self):
        target = {"project": "gtceur", "rev": None, "launch": "check"}
        top = Path("/repos/GTCEuR")
        plain = play.checkout_refusal("gtceur", target, "a" * 40, top, "b" * 40, at_head=False, driver=True)
        self.assertIn("gtceur@set is aaaaaaaaaaaa, and /repos/GTCEuR has bbbbbbbbbbbb checked out", plain)
        self.assertIn("wb work start <branch> gtceur", plain)
        self.assertNotIn("@head", plain)  # the checkout is not at the head's line either: @head would be refused
        self.assertIn("--from <launch.json>", plain)
        self.assertIn("its driver runs from the launch's tree, exported", plain)  # --from with --driver works now
        at_head = play.checkout_refusal("gtceur", target, "a" * 40, top, "b" * 40, at_head=True, driver=False)
        self.assertIn("gtceur@head:check (the head's line, which /repos/GTCEuR has checked out)", at_head)
        self.assertNotIn("driver", at_head)
        play.parse_target("gtceur@head:check")  # and what it names is a target
        headed = play.checkout_refusal("gtceur", {**target, "rev": "head"}, "a" * 40, top, "b" * 40, at_head=False,
                                       driver=False)
        self.assertTrue(headed.startswith("gtceur@head is aaaaaaaaaaaa"), headed)

    def test_the_world_flags_are_one_or_the_other(self):
        from wb import cli
        parser = cli.build_parser()
        kept = parser.parse_args(["play", "riven", "--keep-world"])
        self.assertEqual((kept.keep_world, kept.fresh_world), (True, False))
        self.assertEqual(parser.parse_args(["play", "riven"]).keep_world, False)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["play", "riven", "--keep-world", "--fresh-world"])

    def test_key_value_inputs_keep_their_types(self):
        self.assertEqual(play.pairs(["seed=42", "mode=fast", "on=true"], "--param"),
                         {"seed": 42, "mode": "fast", "on": True})
        with self.assertRaises(ValueError):
            play.pairs(["seed"], "--param")

    def test_an_overlapped_measure_is_no_evidence_and_an_overlapped_driver_says_so(self):
        class Beat:
            def __init__(self, row, lost=None):
                self.row, self.lost = row, lost

            def beat(self, **fields):
                return self.row

            def check(self):
                return self.lost
        session = {"evidence": True, "not_evidence": []}
        problems = play.quiet_record(session, Beat({"overlapped": ["j_A", "j_B"]}), 12.04, "measure")
        self.assertEqual(problems, ["quiet: j_A, j_B ran on this machine during the session"])
        self.assertEqual(session["quiet"], {"held": True, "by": "play", "waited_s": 12.0, "overlapped": ["j_A", "j_B"]})
        self.assertEqual((session["evidence"], session["not_evidence"]), (False, problems))
        driver = {"evidence": True, "not_evidence": []}
        self.assertEqual(play.quiet_record(driver, Beat({"overlapped": ["j_A"]}), 0, "driver"), [])
        self.assertEqual((driver["quiet"]["overlapped"], driver["evidence"]), (["j_A"], True))
        lost = {"evidence": True, "not_evidence": []}
        play.quiet_record(lost, Beat(None, "no beat reached the daemon for 75 s"), 3, "measure")
        self.assertEqual((lost["quiet"]["held"], lost["quiet"]["lost"], lost["evidence"]),
                         (False, "no beat reached the daemon for 75 s", False))


if __name__ == "__main__":
    unittest.main()
