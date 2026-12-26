"""wb set end to end, against an in-process daemon and bare remotes on disk: each edit of the Set is one landing (a
hold with seeded bytes and its drop, a third entry's JAR seeded with the reason given and put in its drop folder, a
doctor.exempt entry and its removal); a caller the landers list does not hold is refused every edit, a dry one too,
before anything is seeded; wb set show is the view; and wb land's old flags for these are gone."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Daemon  # noqa: E402
from test_land import EMPTY_SET, git, project  # noqa: E402

from wb import cli, setcmd  # noqa: E402
from wb import land as land_cli  # noqa: E402
from wb.workspace import Workspace  # noqa: E402


class SetVerb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-set-"))
        cls.root = root
        cls.lib, cls.lib_remote = project(root, "lib")
        cls.home = root / "set.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(cls.home))
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "set.json").write_text(json.dumps(EMPTY_SET, indent=1) + "\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", str(cls.home), "main")
        out = root / "out"
        cls.store = out / "store"
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [modules.ci]

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""
            """, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.ci = {}  # [modules.ci] values a test lays over the config (landers, lander_command)

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def setUp(self):
        type(self).ci = {}

    def workspace(self):
        workspace = Workspace(self.d.config)
        workspace.ci = {**workspace.ci, **self.ci}
        return workspace

    def wb(self, *argv) -> tuple[int, str, str]:
        """``wb <argv>`` from lib's checkout, with the daemon and the config of this test: exit code, out, err."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(setcmd, "Workspace", self.workspace), \
                mock.patch.object(land_cli, "Workspace", self.workspace), \
                mock.patch.object(cli, "_client", lambda: self.c), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                contextlib.chdir(self.lib):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def set_json(self):
        return json.loads(git(self.home, "show", "main:set.json"))

    def head(self):
        return git(self.home, "rev-parse", "main")

    def test_1_a_hold_is_one_landing_its_ref_read_in_its_repository_and_dropped_by_another(self):
        adapter = self.root / "adapter.jar"
        adapter.write_bytes(b"qualified adapter bytes")
        before = self.head()
        code, _, err = self.wb("set", "hold", "add", "lib:adapter", "HEAD", "--file", str(adapter),
                               "--source", "the owner's backup", "--reason", "qualified once")
        self.assertEqual(code, 0, err)
        held = self.set_json()["holds"]["lib:adapter"]
        self.assertEqual(held["commit"], git(self.lib, "rev-parse", "HEAD"))  # HEAD read in lib's repository, in full
        self.assertEqual((held["reason"], held["source"]), ("qualified once", "the owner's backup"))
        self.assertTrue((self.store / "seeded" / f"{held['artifacts']['adapter']['sha256']}.json").is_file())
        self.assertEqual(git(self.home, "rev-parse", "main^"), before)  # one Set commit
        self.assertIn("Land hold lib:adapter", git(self.home, "log", "-1", "--format=%s", "main"))
        self.assertTrue(err.startswith("wb set: "), err)
        code, out, err = self.wb("set", "show")
        self.assertEqual(code, 0, err)
        self.assertIn("hold lib:adapter at", out)
        code, _, err = self.wb("set", "hold", "drop", "lib:adapter")
        self.assertEqual(code, 0, err)
        self.assertNotIn("lib:adapter", self.set_json()["holds"])
        code, _, err = self.wb("set", "hold", "add", "nosuch:x", "HEAD", "--file", str(adapter), "--source", "s",
                               "--reason", "r")
        self.assertEqual(code, 2)
        self.assertIn("nosuch is not a project here, so name the commit in full", err)

    def test_2_a_third_jar_is_seeded_with_its_reason_put_in_its_drop_folder_and_landed(self):
        first = self.root / "gadget-1.0.jar"
        first.write_bytes(b"gadget 1.0")
        code, _, err = self.wb("set", "third", "add", "gadget", str(first), "--source", "https://example.org/gadget",
                               "--licence", "MIT", "--reason", "no Maven publication", "--mod-id", "gadget")
        self.assertEqual(code, 0, err)
        entry = self.set_json()["third"]["gadget"]
        self.assertEqual((entry["file"], entry["licence"], entry["mod_id"]), ("gadget-1.0.jar", "MIT", "gadget"))
        note = json.loads((self.store / "seeded" / f"{entry['sha256']}.json").read_text(encoding="utf-8"))
        self.assertEqual((note["as"], note["reason"], note["source"]),  # wb store add's note, kept by set.land
                         ("third:gadget", "no Maven publication", "https://example.org/gadget"))
        drop = self.store.parent / "third" / "gadget"
        self.assertEqual([p.name for p in drop.glob("*.jar")], ["gadget-1.0.jar"])
        # A new version replaces the old JAR, whose bytes stay in the Store.
        second = self.root / "gadget-1.1.jar"
        second.write_bytes(b"gadget 1.1")
        code, _, err = self.wb("set", "third", "add", "gadget", str(second), "--source", "https://example.org/gadget",
                               "--licence", "MIT", "--reason", "1.1 fixes a crash")
        self.assertEqual(code, 0, err)
        self.assertIn("gadget-1.0.jar left", err)
        self.assertEqual([p.name for p in drop.glob("*.jar")], ["gadget-1.1.jar"])
        self.assertEqual(self.set_json()["third"]["gadget"]["file"], "gadget-1.1.jar")
        self.assertTrue((self.store / "files" / entry["sha256"] / "gadget-1.0.jar").is_file())
        # A JAR whose bytes the Store does not hold is never removed.
        stray = drop / "stray.jar"
        stray.write_bytes(b"nobody seeded these")
        before = self.head()
        code, _, err = self.wb("set", "third", "add", "gadget", str(first), "--source", "s", "--licence", "MIT",
                               "--reason", "r")
        self.assertEqual(code, 2)
        self.assertIn("stray.jar is there already and the Store does not hold its bytes", err)
        self.assertTrue(stray.is_file())
        self.assertEqual(self.head(), before)
        stray.unlink()
        code, out, _ = self.wb("set", "show")
        self.assertIn("third entries:\n  gadget gadget-1.1.jar: runtime ", out)
        for argv, said in ((["gadget", str(first)], "a file needs --source"),
                           (["Gadget", str(first)], "a name is lowercase"),
                           (["gadget", "not-a-file-or-coordinate"], "neither a file here nor a Maven coordinate"),
                           (["gadget", "g:a:1", "--repository", "https://example.org/m"], "at least one --sha256"),
                           (["gadget", "g:a:1", "--sha256", "runtime=xyz"], "KIND[:CLASSIFIER]=SHA256")):
            with self.subTest(argv=argv):
                code, _, err = self.wb("set", "third", "add", *argv)
                self.assertEqual(code, 2)
                self.assertIn(said, err)

    def test_3_a_doctor_exempt_entry_lands_with_its_reason_and_is_dropped(self):
        code, _, err = self.wb("set", "doctor-exempt", "add", "lib:docs/recorded/*.json", "--reason", "evidence")
        self.assertEqual(code, 0, err)
        exempt = self.set_json()["doctor"]["exempt"]
        self.assertEqual([(e["project"], e["path"], e["reason"]) for e in exempt],
                         [("lib", "docs/recorded/*.json", "evidence")])
        code, out, _ = self.wb("set", "--json")
        self.assertEqual(json.loads(out)["revision"], self.head())
        code, _, err = self.wb("set", "doctor-exempt", "drop", "lib:docs/recorded/*.json")
        self.assertEqual(code, 0, err)
        self.assertNotIn("exempt", self.set_json()["doctor"])
        code, _, err = self.wb("set", "platform", "gradle")
        self.assertEqual((code, "a platform move is <key>=<value>" in err), (2, True), err)

    def test_4_a_non_lander_is_refused_every_edit_before_anything_is_seeded(self):
        who = [sys.executable, "-c", "print('lee')"]
        type(self).ci = {"landers": ["kim"], "lander_command": who}
        jar = self.root / "other-1.jar"
        jar.write_bytes(b"other bytes")
        before, jobs = self.head(), len(self.c.jobs(limit=500))
        seeded = sorted((self.store / "seeded").glob("*.json")) if (self.store / "seeded").is_dir() else []
        edits = {"wb set hold add": ["hold", "add", "lib:mod", "HEAD", "--file", str(jar), "--source", "s",
                                     "--reason", "r"],
                 "wb set hold drop": ["hold", "drop", "lib:mod"],
                 "wb set third add": ["third", "add", "other", str(jar), "--source", "s", "--licence", "MIT",
                                      "--reason", "r"],
                 "wb set platform": ["platform", "gradle=9.0"],
                 "wb set doctor-exempt add": ["doctor-exempt", "add", "lib:a.md", "--reason", "r"],
                 "wb set doctor-exempt drop": ["doctor-exempt", "drop", "lib:a.md"]}
        for what, argv in edits.items():
            with self.subTest(edit=what):
                code, _, err = self.wb("set", *argv, "--dry")
                self.assertEqual(code, 2)
                self.assertIn(f"a dry landing by a non-lander takes project targets only; {what} changes the Store "
                              "or the Set. Nothing was checked: hand the landing to kim", err)
                code, _, err = self.wb("set", *argv)
                self.assertEqual(code, 2)
                self.assertIn("only kim may land", err)
        self.assertEqual(self.head(), before)
        self.assertEqual(len(self.c.jobs(limit=500)), jobs)  # nothing was submitted
        self.assertEqual(sorted((self.store / "seeded").glob("*.json")) if (self.store / "seeded").is_dir() else [],
                         seeded)  # nothing was seeded
        self.assertFalse((self.store.parent / "third" / "other").exists())
        code, out, _ = self.wb("set", "show")  # the view is anyone's
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("set lines:"), out)

    def test_5_the_old_wb_land_flags_are_gone(self):
        """Cut after 0.1.0: wb land takes no Set edit; each is wb set's."""
        for argv in (["land", "--hold", "lib:old"], ["land", "--drop-hold", "lib:old"], ["land", "--third", "x"],
                     ["land", "--doctor-exempt", "lib:x.md"], ["land", "--doctor-unexempt", "lib:x.md"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as raised:
                cli.build_parser().parse_args(argv)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("unrecognized arguments", err.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as shown, self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["land", "--help"])
        for flag in ("--hold", "--drop-hold", "--third", "--doctor-exempt", "--file", "--reason"):
            self.assertNotIn(flag, shown.getvalue())  # wb set's, not wb land's

    def test_6_the_view_shows_every_shape_of_doctor_exempt_entry(self):
        """set.json allows a bare glob (every project's, with no reason) beside {project, path, reason, since}
        entries; wb set show reads both, as the doctor does, rather than taking each entry for an object."""
        before = self.set_json()
        changed = {**before, "doctor": {"exempt": [
            "evidence/**",
            {"project": "*", "path": "docs/recorded/**", "reason": "evidence everywhere", "since": "2026-11-24"},
            {"project": "lib", "path": "docs/old.md", "reason": "a record"}]}}
        work = self.root / "exempt-shapes"
        git(self.root, "clone", "-q", str(self.home), str(work))
        try:
            (work / "set.json").write_text(json.dumps(changed, indent=1) + "\n", encoding="utf-8")
            git(work, "commit", "-q", "-am", "every shape of doctor.exempt entry")
            git(work, "push", "-q", "origin", "main")
            code, out, err = self.wb("set", "show")
            self.assertEqual(code, 0, err)
            self.assertIn("doctor.exempt:\n"
                          "  evidence/**: every project's, with no reason\n"
                          "  *:docs/recorded/** since 2026-11-24: evidence everywhere\n"
                          "  lib:docs/old.md since ?: a record\n", out)
        finally:
            (work / "set.json").write_text(json.dumps(before, indent=1) + "\n", encoding="utf-8")
            git(work, "commit", "-q", "-am", "restore")
            git(work, "push", "-q", "origin", "main")


if __name__ == "__main__":
    unittest.main()
