"""The Store: a file is kept by its SHA-256 and never replaced, an index names what a tree built, two builds of one
tree that differ are recorded instead of replaced, a tree built under two sets keeps each set's build and is found
under either, a file changed outside Workbench is refused, and seeded bytes
carry where they came from. What a crash leaves behind (a record that exists and is empty, a file cut short) is set
aside and written again, never left to refuse every later write."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401

from wb_core import artifacts, filelock, landing, passes, setfile  # noqa: E402


class Store(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.base = Path(self.folder.name)
        self.store, self.pins = self.base / "store", self.base / "pins"
        self.jar = self.base / "mod.jar"
        self.jar.write_bytes(b"one")
        self.digest = hashlib.sha256(b"one").hexdigest()

    def tearDown(self):
        self.folder.cleanup()

    def test_kept_by_hash_in_the_store_and_the_pin_cache(self):
        kept = artifacts.put(self.store, self.jar, self.digest, self.pins)
        self.assertEqual(kept, self.store / "files" / self.digest / "mod.jar")
        self.assertEqual((self.pins / self.digest).read_bytes(), b"one")
        self.assertEqual(artifacts.put(self.store, self.jar, self.digest, self.pins), kept)  # once
        with self.assertRaises(artifacts.StoreError):
            artifacts.put(self.store, self.jar, "0" * 64)

    def test_an_index_keeps_the_first_bytes_and_records_a_disagreement(self):
        artifacts.record(self.store, "demo", "t1", "c1", {"mod.jar": {"sha256": "a", "job": "build", "run": "r1"}})
        artifacts.record(self.store, "demo", "t1", "c2", {"mod.jar": {"sha256": "b", "job": "build", "run": "r2"}})
        index = artifacts.find(self.store, "demo", "t1")
        self.assertEqual(index["artifacts"]["mod.jar"]["sha256"], "a")
        self.assertEqual(index["commits"], ["c1", "c2"])
        self.assertEqual(index["disagreements"][0]["other"], "b")
        self.assertIsNone(artifacts.find(self.store, "demo", "t2"))

    def kept(self, name: str, data: bytes) -> str:
        """Keeps ``data`` in the Store as ``name``; returns its SHA-256."""
        path = self.base / hashlib.sha256(data).hexdigest()[:8] / name
        path.parent.mkdir()
        path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        artifacts.put(self.store, path, digest)
        return digest

    def test_a_tree_built_under_two_sets_keeps_each_sets_build_and_no_disagreement(self):
        # A mod JAR whose manifest names the platform's digest: a build under one set and one under the next (its
        # build logic moved) give other bytes. Each is that set's build, not a bytes problem.
        old, new = self.kept("mod.jar", b"built under one set"), self.kept("mod.jar", b"built under the next")
        sources = self.kept("mod-sources.jar", b"the same under both")
        artifacts.record(self.store, "quad", "t1", "c1", {
            "mod.jar": {"sha256": old, "job": "build", "run": "r1"},
            "mod-sources.jar": {"sha256": sources, "job": "build", "run": "r1"}}, identity="i-old", revision="s-old")
        artifacts.record(self.store, "quad", "t1", "c1", {
            "mod.jar": {"sha256": new, "job": "build", "run": "r2"},
            "mod-sources.jar": {"sha256": sources, "job": "build", "run": "r2"}}, identity="i-new", revision="s-new")
        artifacts.record(self.store, "quad", "t1", "c1", {"mod.jar": {"sha256": new, "job": "build", "run": "r3"}},
                         identity="i-new", revision="s-newer")  # another set revision, the same identity
        plain = artifacts.find(self.store, "quad", "t1")
        self.assertEqual(plain["artifacts"]["mod.jar"]["sha256"], old)  # the first build, as before
        self.assertEqual(plain["artifacts"]["mod.jar"]["identity"], "i-old")
        self.assertNotIn("disagreements", plain)
        self.assertNotIn("identity", plain)
        self.assertEqual(plain["builds"]["i-new"]["sets"], ["s-new", "s-newer"])
        self.assertEqual(plain["builds"]["i-new"]["artifacts"]["mod.jar"]["run"], "r2")  # the first under it stays
        for found in (artifacts.find(self.store, "quad", "t1", "i-new"),
                      artifacts.find(self.store, "quad", "t1", revision="s-newer"),
                      artifacts.find(self.store, "quad", "t1", "i-unknown", "s-new")):
            self.assertEqual(found["identity"], "i-new")
            self.assertEqual({n: i["sha256"] for n, i in found["artifacts"].items()},
                             {"mod.jar": new, "mod-sources.jar": sources})
        self.assertEqual(artifacts.find(self.store, "quad", "t1", "i-old")["artifacts"]["mod.jar"]["sha256"], old)
        self.assertEqual(artifacts.find(self.store, "quad", "t1", "i-unknown"), plain)  # no such build: the first
        self.assertEqual(sorted(i["sha256"] for i in artifacts.files_of(plain).values()), sorted([old, new, sources]))
        # Under one identity two builds that differ are still a bytes problem, said once.
        for run in ("r4", "r5"):
            artifacts.record(self.store, "quad", "t1", "c1", {"mod.jar": {"sha256": sources, "job": "build",
                                                                          "run": run}}, identity="i-new")
        disagreements = artifacts.find(self.store, "quad", "t1")["disagreements"]
        self.assertEqual([(d["kept"], d["other"], d["identity"]) for d in disagreements], [(new, sources, "i-new")])
        # Carried to another Store whole: every build's files and the builds themselves.
        carried, there = self.base / "carried", self.base / "there"
        self.assertEqual(artifacts.export(self.store, carried, "quad")["files"], 3)
        artifacts.import_from(there, carried)
        moved = artifacts.find(there, "quad", "t1")
        self.assertEqual(moved["artifacts"]["mod.jar"]["sha256"], old)
        self.assertEqual(set(moved["builds"]), {"i-old", "i-new"})
        self.assertEqual(moved["builds"]["i-new"]["sets"], ["s-new", "s-newer"])
        self.assertEqual(artifacts.find(there, "quad", "t1", "i-new")["artifacts"]["mod.jar"]["sha256"], new)
        self.assertEqual(artifacts.path_of(there, new, "mod.jar").read_bytes(), b"built under the next")
        self.assertNotIn("disagreements", moved)

    def test_an_entry_from_before_builds_were_kept_reads_as_it_did_and_takes_a_build_under_a_set(self):
        old, new = self.kept("mod.jar", b"first, no identity"), self.kept("mod.jar", b"later, under a set")
        path = self.store / "index" / "quad" / "t1.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = {"project": "quad", "tree": "t1", "commits": ["c1"],
                  "artifacts": {"mod.jar": {"sha256": old, "job": "build", "run": "r1"}}}
        path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(artifacts.find(self.store, "quad", "t1"), legacy)
        self.assertEqual(artifacts.find(self.store, "quad", "t1", "i-new", "s-new"), legacy)
        # The same bytes under a set: the old entry's file is named with that identity from now on.
        artifacts.record(self.store, "quad", "t1", "c1", {"mod.jar": {"sha256": old, "job": "build", "run": "r2"}},
                         identity="i-old", revision="s-old")
        self.assertEqual(artifacts.find(self.store, "quad", "t1")["artifacts"]["mod.jar"]["identity"], "i-old")
        # Other bytes under another set: kept under it, the first build stays and nothing disagrees.
        artifacts.record(self.store, "quad", "t1", "c1", {"mod.jar": {"sha256": new, "job": "build", "run": "r3"}},
                         identity="i-new", revision="s-new")
        index = artifacts.find(self.store, "quad", "t1")
        self.assertEqual(index["artifacts"]["mod.jar"]["sha256"], old)
        self.assertNotIn("disagreements", index)
        self.assertEqual(artifacts.find(self.store, "quad", "t1", "i-new")["artifacts"]["mod.jar"]["sha256"], new)
        # A legacy entry whose first build says no identity: a later build under one that differs is a disagreement
        # still (nothing says the first ran under another set), and it is found under its own identity.
        path.chmod(0o644)
        path.write_text(json.dumps(legacy), encoding="utf-8")
        artifacts.record(self.store, "quad", "t1", "c1", {"mod.jar": {"sha256": new, "job": "build", "run": "r4"}},
                         identity="i-new", revision="s-new")
        index = artifacts.find(self.store, "quad", "t1")
        self.assertEqual([(d["kept"], d["other"]) for d in index["disagreements"]], [(old, new)])
        self.assertEqual(artifacts.find(self.store, "quad", "t1", "i-new")["artifacts"]["mod.jar"]["sha256"], new)

    def test_wb_store_lists_another_sets_build(self):
        from wb import store
        index = {"artifacts": {"mod.jar": {"sha256": "a" * 64}, "src.jar": {"sha256": "c" * 64}},
                 "builds": {"i-old": {"sets": ["s" * 40], "artifacts": {"mod.jar": {"sha256": "a" * 64}}},
                            "i-new": {"sets": ["n" * 40], "artifacts": {
                                "mod.jar": {"sha256": "b" * 64, "job": "build", "run": "r2"},
                                "src.jar": {"sha256": "c" * 64}}}}}
        self.assertEqual(store.builds_text(index), [f"  under set {'n' * 12} (identity i-new):",
                                                    f"    mod.jar  {'b' * 64}  from build in run r2"])

    def test_a_build_against_stand_ins_is_kept_apart_from_the_lines_build(self):
        artifacts.put(self.store, self.jar, self.digest)
        item = {"mod.jar": {"sha256": self.digest, "job": "build", "run": "r1"}}
        against = {"lib": "t9+0123456789abcdef", "api": "t8"}
        key = artifacts.built_key("t1", against)
        self.assertEqual(key, artifacts.built_key("t1", dict(reversed(list(against.items())))))  # order does not count
        self.assertNotEqual(key, artifacts.built_key("t1", {"lib": "t9"}))
        self.assertEqual(artifacts.built_key("t1"), "t1")
        self.assertEqual(artifacts.built_key("t1", {}), "t1")
        artifacts.record(self.store, "demo", "t1", "c1", item, against)
        self.assertIsNone(artifacts.find(self.store, "demo", "t1"))  # the line's build is not this one
        index = artifacts.find(self.store, "demo", key)
        self.assertEqual((index["tree"], index["against"], index["commits"]), ("t1", {"api": "t8", "lib": against["lib"]},
                                                                               ["c1"]))
        self.assertEqual(artifacts.key_of(index), key)
        # Exported and imported under the same key, beside a build of the same tree against the lines.
        artifacts.record(self.store, "demo", "t1", "c1", item)
        target, other = self.base / "export", self.base / "other"
        self.assertEqual(artifacts.export(self.store, target, "demo")["entries"], 2)
        artifacts.import_from(other, target)
        self.assertEqual(artifacts.find(other, "demo", key)["against"], index["against"])
        self.assertNotIn("against", artifacts.find(other, "demo", "t1"))

    def test_a_file_changed_outside_workbench_is_refused(self):
        kept = artifacts.put(self.store, self.jar, self.digest)
        kept.write_bytes(b"tampered")
        with self.assertRaises(artifacts.StoreError) as raised:
            artifacts.path_of(self.store, self.digest, "mod.jar")
        self.assertIn("changed outside Workbench", str(raised.exception))

    def test_seeded_bytes_say_where_they_came_from(self):
        note = artifacts.seed(self.store, self.jar, "lib:mod@c1", "a bundle", "no container builds it", self.pins)
        self.assertEqual((note["sha256"], note["source"]), (self.digest, "a bundle"))
        self.assertTrue((self.store / "seeded" / f"{self.digest}.json").is_file())

    def build(self):
        artifacts.put(self.store, self.jar, self.digest)
        artifacts.record(self.store, "demo", "t1", "c1", {"mod.jar": {"sha256": self.digest, "job": "build"}})

    def test_export_then_import_carries_builds_and_seeded_files_to_another_store(self):
        self.build()
        other = self.base / "other.jar"
        other.write_bytes(b"adapter")
        artifacts.seed(self.store, other, "lib:adapter@c0", "a bundle", "no container builds it")
        carried, there = self.base / "carried", self.base / "there"
        counts = artifacts.export(self.store, carried, "demo")
        self.assertEqual(counts, {"entries": 1, "files": 1, "seeded": 1})
        counts = artifacts.import_from(there, carried, self.pins)
        self.assertEqual(counts, {"files": 1, "seeded": 1})
        self.assertEqual(artifacts.find(there, "demo", "t1")["artifacts"]["mod.jar"]["sha256"], self.digest)
        self.assertEqual(artifacts.path_of(there, self.digest, "mod.jar").read_bytes(), b"one")
        self.assertTrue((self.pins / self.digest).is_file())

    def test_import_refuses_a_file_that_is_not_its_hash(self):
        self.build()
        carried = self.base / "carried"
        artifacts.export(self.store, carried)
        (carried / "files" / self.digest / "mod.jar").write_bytes(b"tampered")
        with self.assertRaises(artifacts.StoreError):
            artifacts.import_from(self.base / "there", carried)

    def test_store_path_with_a_wrong_name_lists_the_names_held_and_only_an_empty_commit_says_run_checks(self):
        from wb import store
        index = {"artifacts": {"gtceu-1.0.jar": {}, "gtceu-1.0-sources.jar": {}, "gtceu-1.0-api.jar": {}}}
        said = store.missing("gtceur", "0ef3e26e8229" + "0" * 28, "ab" * 20, "gtceu.jar", index)
        self.assertEqual(said, "the Store has no gtceu.jar of gtceur at 0ef3e26e8229 (tree abababababab); it holds "
                               "gtceu-1.0-api.jar, gtceu-1.0-sources.jar, gtceu-1.0.jar")
        self.assertNotIn("wb check", said)
        for empty in (None, {"artifacts": {}}):
            self.assertIn("nothing of gtceur at 0ef3e26e8229 (tree abababababab): run its checks there (wb check)",
                          store.missing("gtceur", "0ef3e26e8229", "ab" * 20, "gtceu.jar", empty))

    def test_a_verdict_is_kept_on_the_build(self):
        self.build()
        artifacts.note_verified(self.store, "demo", "t1", {"reproduced": True, "differ": []})
        self.assertTrue(artifacts.find(self.store, "demo", "t1")["verified"]["reproduced"])
        self.assertEqual([e["tree"] for e in artifacts.entries(self.store, "demo")], ["t1"])
        # A rebuild under a set identity the entry keeps a build of: the verdict is on that build too.
        artifacts.record(self.store, "demo", "t1", "c1", {"mod.jar": {"sha256": self.digest, "job": "build"}},
                         identity="i1", revision="s1")
        artifacts.note_verified(self.store, "demo", "t1", {"reproduced": True, "differ": [], "identity": "i1"})
        self.assertTrue(artifacts.find(self.store, "demo", "t1")["builds"]["i1"]["verified"]["reproduced"])


WRITER = """import sys, threading
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from wb_core import artifacts
store, writer = Path(sys.argv[2]), sys.argv[3]
errors = []
def write(thread):
    try:
        for n in range(10):
            name = f"{writer}-{thread}-{n}"
            artifacts.put(store, Path(sys.argv[4]), None, Path(sys.argv[5]))  # one file, every writer at once
            artifacts.record(store, "demo", "t1", f"c-{name}", {f"{name}.jar": {"sha256": "a", "job": "build"}})
    except BaseException as error:  # a thread's error must fail the writer, not only lose its commits
        errors.append(f"{type(error).__name__}: {error}")
threads = [threading.Thread(target=write, args=(t,)) for t in range(4)]
for t in threads: t.start()
for t in threads: t.join()
if errors:
    sys.exit("; ".join(errors))
"""


class Concurrent(unittest.TestCase):
    """Two runs of one project write the Store at once: every commit and artifact each run records is kept."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.base = Path(self.folder.name)
        self.store = self.base / "store"

    def tearDown(self):
        self.folder.cleanup()

    def test_writers_in_several_processes_and_threads_lose_nothing(self):
        import subprocess
        core = str(Path(artifacts.__file__).resolve().parents[1])
        jar = self.base / "mod.jar"
        jar.write_bytes(b"the same bytes")
        writers = [subprocess.Popen([sys.executable, "-c", WRITER, core, str(self.store), f"w{n}", str(jar),
                                     str(self.base / "pins")], stderr=subprocess.PIPE, text=True) for n in range(4)]
        for writer in writers:
            _, err = writer.communicate(timeout=120)
            self.assertEqual(writer.returncode, 0, err)
        index = artifacts.find(self.store, "demo", "t1")
        self.assertEqual(len(index["commits"]), 4 * 4 * 10)
        self.assertEqual(len(index["artifacts"]), 4 * 4 * 10)
        left = sorted(p.name for p in self.store.rglob("*") if p.is_file() and p.suffix in (".lock", ".part"))
        self.assertEqual(left, [])  # no lock held and no part left behind
        digest = hashlib.sha256(b"the same bytes").hexdigest()
        self.assertEqual(artifacts.path_of(self.store, digest, "mod.jar").read_bytes(), b"the same bytes")

    def test_a_lock_whose_holder_died_is_broken(self):
        import os
        import time
        lock = self.store / "index" / "demo" / "t1.json.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("a holder that was killed\n", encoding="utf-8")
        old = time.time() - artifacts.INDEX_LOCK_STALE - 5
        os.utime(lock, (old, old))
        artifacts.record(self.store, "demo", "t1", "c1", {"mod.jar": {"sha256": "a"}})
        self.assertEqual(artifacts.find(self.store, "demo", "t1")["commits"], ["c1"])
        self.assertFalse(lock.exists())

    def test_an_entry_that_cannot_be_read_is_kept_aside_and_begun_again(self):
        entry = self.store / "index" / "demo" / "t1.json"
        entry.parent.mkdir(parents=True)
        for damaged in ("{not json", "", "[1, 2]"):  # cut short, left empty by a crash, not an entry at all
            with self.subTest(damaged=damaged):
                entry.write_text(damaged, encoding="utf-8")
                artifacts.record(self.store, "demo", "t1", "c1", {"mod.jar": {"sha256": "a"}})
                now = artifacts.find(self.store, "demo", "t1")
                self.assertEqual((now["commits"], now["artifacts"]), (["c1"], {"mod.jar": {"sha256": "a"}}))
                aside = entry.parent / now["recovered"]["from"]
                self.assertEqual(aside.read_text(encoding="utf-8"), damaged)  # the damage is kept, never overwritten
                entry.unlink()
        self.assertEqual(sorted(p.name for p in entry.parent.glob("*.json")), [])  # nothing aside reads as an entry


class Damaged(unittest.TestCase):
    """What a crash between a write and the disk leaves: the name exists and its bytes are not the record."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = Path(self.folder.name) / "store"
        self.addCleanup(self.folder.cleanup)

    def test_a_write_is_whole_and_on_the_disk_and_leaves_no_part(self):
        target = self.store / "a" / "b.json"
        filelock.write_json(target, {"x": 1})
        filelock.write_whole(target, b'{"x": 2}')
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"x": 2})
        self.assertEqual([p.name for p in target.parent.iterdir()], ["b.json"])
        with open(target, "rb") as stream:
            filelock.sync(stream.fileno())  # a descriptor opened for reading may be synced on any system that can

    def test_a_pass_or_gate_record_left_empty_is_written_again_and_a_whole_one_stands(self):
        for write, path in ((lambda: passes.write(self.store, "demo", "t1", "build", "k1", {"run": "r2"}),
                             passes.path(self.store, "demo", "t1", "build", "k1")),
                            (lambda: passes.write_gate(self.store, "demo", "t1", {"run": "r2"}),
                             passes.gate_path(self.store, "demo", "t1"))):
            with self.subTest(record=path.parent.name):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")  # the name a crash left, with none of its bytes
                write()
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["run"], "r2")
                self.assertEqual(len(list(path.parent.glob(path.name + ".damaged-*"))), 1)
                before = path.read_bytes()
                write()  # a whole record is never replaced
                self.assertEqual(path.read_bytes(), before)
        self.assertEqual(passes.passed(self.store, "demo", "t1", {"build": "k1"}), {"build"})
        self.assertEqual(len(passes.records(self.store, "demo")), 1)  # what was set aside is no record

    def test_a_store_file_cut_short_is_set_aside_when_its_bytes_come_again(self):
        source = Path(self.folder.name) / "mod.jar"
        source.write_bytes(b"the whole jar")
        digest = hashlib.sha256(b"the whole jar").hexdigest()
        kept = self.store / "files" / digest / "mod.jar"
        kept.parent.mkdir(parents=True)
        kept.write_bytes(b"the who")
        with self.assertRaises(artifacts.StoreError):  # a read still refuses bytes that are not their name
            artifacts.path_of(self.store, digest, "mod.jar")
        self.assertEqual(artifacts.put(self.store, source, digest), kept)
        self.assertEqual(kept.read_bytes(), b"the whole jar")
        self.assertEqual(artifacts.path_of(self.store, digest, "mod.jar"), kept)
        self.assertEqual([p.read_bytes() for p in kept.parent.glob("mod.jar.damaged-*")], [b"the who"])

    def test_a_read_only_source_is_kept_and_leaves_no_part_behind(self):
        import os
        import stat
        source = Path(self.folder.name) / "built.jar"
        source.write_bytes(b"read only")
        os.chmod(source, stat.S_IREAD)
        self.addCleanup(os.chmod, source, stat.S_IWRITE | stat.S_IREAD)
        digest = hashlib.sha256(b"read only").hexdigest()
        kept = artifacts.put(self.store, source, digest)
        self.assertEqual(kept.read_bytes(), b"read only")
        self.assertEqual([p.name for p in kept.parent.iterdir()], ["built.jar"])
        os.chmod(kept, stat.S_IWRITE | stat.S_IREAD)  # so the folder can be cleaned up

    def test_a_record_that_cannot_be_read_just_now_is_never_taken_for_damage(self):
        from unittest import mock
        path = passes.path(self.store, "demo", "t1", "build", "k1")
        passes.write(self.store, "demo", "t1", "build", "k1", {"run": "r1"})
        before = path.read_bytes()
        refused = PermissionError(13, "in use")
        with mock.patch.object(Path, "read_text", side_effect=refused):
            self.assertFalse(passes._write_once(path, {"run": "r2"}))
        self.assertEqual(path.read_bytes(), before)
        artifacts.record(self.store, "demo", "t1", "c1", {"mod.jar": {"sha256": "a"}})
        with mock.patch.object(Path, "read_text", side_effect=refused):
            with self.assertRaises(artifacts.StoreError):  # the entry is kept; this run's write waits for none
                artifacts.record(self.store, "demo", "t1", "c2", {"mod.jar": {"sha256": "a"}})
        self.assertEqual(artifacts.find(self.store, "demo", "t1")["commits"], ["c1"])

    def test_of_two_writers_that_found_the_same_damage_the_second_leaves_the_first_ones_record(self):
        from unittest import mock
        path = passes.path(self.store, "demo", "t1", "build", "k1")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"")
        real, calls = filelock.record, []

        def meanwhile(target):
            calls.append(target)
            if len(calls) == 1:  # this writer saw the damage; another healed it before this one took the lock
                filelock.set_aside(target)
                filelock.write_json(target, {"run": "first"})
                return filelock.DAMAGED
            return real(target)

        with mock.patch.object(filelock, "record", side_effect=meanwhile):
            self.assertFalse(passes._write_once(path, {"run": "second"}))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["run"], "first")

    def test_a_set_export_left_empty_is_written_again_and_another_set_is_still_refused(self):
        folder = self.store / "sets"
        (folder / "r1").mkdir(parents=True)
        (folder / "r1" / "set.json").write_text("", encoding="utf-8")
        text = '{"schema": 1, "projects": {}}\n'
        setfile.export(folder, "r1", text)
        self.assertEqual((folder / "r1" / "set.json").read_text(encoding="utf-8"), text)
        with self.assertRaises(setfile.SetError):
            setfile.export(folder, "r1", '{"schema": 1, "projects": {"x": {}}}\n')
        setfile.write_head(folder, "a" * 40)
        self.assertEqual(setfile.read_head(folder), "a" * 40)

    def test_a_landing_record_is_written_whole(self):
        record = landing.write(self.store, {"id": "l1", "state": "prepared"})
        self.assertEqual(landing.read(self.store, "l1")["updated"], record["updated"])
        self.assertEqual([p.name for p in landing.folder(self.store).iterdir()], ["l1.json"])


if __name__ == "__main__":
    unittest.main()
