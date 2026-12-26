"""wb land end to end, against an in-process daemon and bare remotes on disk: a landing moves the Set and then the
set-named branch; one stopped before the Set moves leaves every branch as it was and the next landing removes its
landing refs; one stopped after it is finished by the next landing without a check; two landings started together
both land, the second waiting on lock set; a scrub refusal on a ref name publishes nothing; a branch push that a
hook would refuse ends the landing before the Set moves, and one refused after it is said so and finished once the
branch holds its line; and the push gate takes a set-named branch only from a landing. With [modules.release.landing] set, a landing copies the moved line's listed
files into a store channel after its branches move, and a copy that fails leaves the landing standing and is run
again by the next landing."""

import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Daemon  # noqa: E402

from wb.land import Lander  # noqa: E402
from wb.workspace import Workspace, WorkspaceError  # noqa: E402
from wb_core import landing as landings  # noqa: E402

MANIFEST = """schema = 1
gate = ["build"]

[project]
name = "{name}"

[artifacts.mod]
check = "build"
file = "out/{name}-*.jar"

[checks.build]
steps = [["{{python}}", "-c", "import pathlib; p = pathlib.Path('out'); p.mkdir(exist_ok=True); (p / '{name}-1.jar').write_bytes(pathlib.Path('src.txt').read_bytes())"]]
"""
EMPTY_SET = {"schema": 1, "projects": {}, "third": {}, "platform": {}, "holds": {}, "doctor": {}}


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def project(base: Path, name: str) -> tuple[Path, Path]:
    remote, repo = base / "remotes" / f"{name}.git", base / "data" / name
    remote.parent.mkdir(parents=True, exist_ok=True)
    git(base, "init", "-q", "--bare", "-b", "main", str(remote))
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "t")
    git(repo, "config", "user.email", "t@example.invalid")
    (repo / "project.toml").write_text(MANIFEST.format(name=name), encoding="utf-8")
    (repo / "src.txt").write_text("v1", encoding="utf-8")
    (repo / ".gitignore").write_text("out/\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "v1")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "origin", "main")
    git(repo, "remote", "set-head", "origin", "main")
    return repo, remote


def mod_class(mod_id: str) -> bytes:
    """A class file that holds nothing but ``@Mod(modid = mod_id)``, as Forge's annotation is written."""
    pool: list[bytes] = []

    def utf8(text: str) -> int:
        raw = text.encode()
        pool.append(b"\x01" + struct.pack(">H", len(raw)) + raw)
        return len(pool)

    def named(name: str) -> int:
        pool.append(b"\x07" + struct.pack(">H", utf8(name)))
        return len(pool)

    this, parent = named("m/Main"), named("java/lang/Object")
    body = struct.pack(">HHH", 1, utf8("Lnet/minecraftforge/fml/common/Mod;"), 1)
    body += struct.pack(">H", utf8("modid")) + b"s" + struct.pack(">H", utf8(mod_id))
    attribute = struct.pack(">HI", utf8("RuntimeVisibleAnnotations"), len(body)) + body
    head = b"\xca\xfe\xba\xbe" + struct.pack(">HHH", 0, 52, len(pool) + 1) + b"".join(pool)
    return head + struct.pack(">HHHHHHH", 0x21, this, parent, 0, 0, 0, 1) + attribute


def advance(repo: Path, text: str) -> str:
    (repo / "src.txt").write_text(text, encoding="utf-8")
    git(repo, "commit", "-q", "-am", text)
    return git(repo, "rev-parse", "HEAD")


class Land(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-land-"))
        cls.root = root
        cls.lib, cls.lib_remote = project(root, "lib")
        cls.two, cls.two_remote = project(root, "two")
        cls.home = root / "set.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(cls.home))
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "set.json").write_text(json.dumps(EMPTY_SET, indent=1) + "\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", str(cls.home), "main")
        cls.gradled, _ = project(root, "gradled")  # a project whose check runs {gradle}
        (cls.gradled / "project.toml").write_text('schema = 1\ngate = ["build"]\n\n[project]\nname = "gradled"\n\n'
                                                  '[checks.build]\nsteps = [["{gradle}", "hello"], '
                                                  '["{python}", "-c", "import os; print(os.environ.get(\'GRADLE_OPTS\'))"]]\n',
                                                  encoding="utf-8")
        git(cls.gradled, "commit", "-q", "-am", "gradle")
        cls.set_checkout = root / "data" / "Set"  # the Set's home checkout, as a project
        git(root, "clone", "-q", str(cls.home), str(cls.set_checkout))
        git(cls.set_checkout, "config", "user.name", "t")
        git(cls.set_checkout, "config", "user.email", "t@example.invalid")
        terms = root / "terms.txt"
        terms.write_text("forbiddenword\n", encoding="utf-8")
        out = root / "out"
        cls.store = out / "store"
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [modules.ci]
            tool_env = {{ ORTHRUS_SCRUB_TERMS_FILE = '{terms.as_posix()}' }}

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""

            [modules.ci.projects.two]
            repo = '{cls.two}'
            jdk = ""

            [modules.ci.projects.gradled]
            repo = '{cls.gradled}'
            jdk = ""

            [modules.ci.projects.set]
            repo = '{cls.set_checkout}'
            jdk = ""
            """, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.said = []

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def lander(self):
        return Lander(Workspace(self.d.config), self.c, say=self.said.append)

    def set_json(self):
        return json.loads(git(self.home, "show", "main:set.json"))

    def remote_refs(self, remote):
        return git(remote, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()

    def wait_settled(self, job_id, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if self.c.job(job_id).refresh().state in ("settled", "cancelled", "interrupted"):
                return
            time.sleep(0.3)
        self.fail(f"{job_id} did not settle")

    def test_1_a_landing_moves_the_set_then_the_branch(self):
        commit = advance(self.lib, "v2")
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        line = self.set_json()["projects"]["lib"]
        self.assertEqual((line["commit"], line["branch"]), (commit, "main"))
        self.assertEqual(list(line["artifacts"]), ["mod"])
        self.assertEqual(line["artifacts"]["mod"]["file"], "lib-1.jar")
        self.assertNotIn("url", line)  # no --add url: a line carries none unless it is given
        self.assertEqual(git(self.lib_remote, "rev-parse", "main"), commit)
        self.assertFalse([r for r in self.remote_refs(self.lib_remote) if "refs/landed/" in r])
        message = git(self.home, "log", "-1", "--format=%B", "main")
        self.assertTrue(message.startswith(f"Land lib {commit[:8]}"), message)
        again = self.lander().land({"lib": "HEAD"})  # nothing moved since: nothing lands
        self.assertEqual(again["state"], "unchanged")

    def test_2_stopped_before_the_set_moves_changes_no_branch_and_is_cleaned_up(self):
        before_set, before_branch = git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main")
        advance(self.lib, "v3")
        result = self.lander().land({"lib": "HEAD"}, deadline=5, stop_after="refs")
        self.assertEqual(result["state"], "refs-pushed")
        self.assertTrue([r for r in self.remote_refs(self.lib_remote) if "refs/landed/" in r])
        self.assertEqual((git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main")),
                         (before_set, before_branch))
        record = landings.read(self.store, result["landing"])
        self.wait_settled(record["job"])  # it gives the lock back at its deadline
        done = self.lander().reconcile()
        self.assertTrue(any("removed" in d or "cleaned" in d for d in done), done)
        self.assertFalse([r for r in self.remote_refs(self.lib_remote) if "refs/landed/" in r])
        self.assertEqual(landings.read(self.store, result["landing"])["state"], "abandoned")

    def test_3_stopped_after_the_set_moves_is_finished_without_a_check(self):
        commit = git(self.lib, "rev-parse", "HEAD")
        result = self.lander().land({"lib": "HEAD"}, deadline=5, stop_after="set")
        self.assertEqual(result["state"], "set-pushed")
        self.assertEqual(self.set_json()["projects"]["lib"]["commit"], commit)
        self.assertNotEqual(git(self.lib_remote, "rev-parse", "main"), commit)  # landed, branch behind
        self.wait_settled(landings.read(self.store, result["landing"])["job"])
        jobs_before = len(self.c.jobs(limit=500))
        done = self.lander().reconcile()
        self.assertIn(f"{result['landing']} finished", done)
        self.assertEqual(git(self.lib_remote, "rev-parse", "main"), commit)
        self.assertEqual(len(self.c.jobs(limit=500)), jobs_before)  # no check ran to finish it

    def test_4_two_landings_started_together_both_land(self):
        lib_commit, two_commit = advance(self.lib, "v4"), advance(self.two, "v2")
        first = self.lander()
        slow = first.publish

        def publish(record, stop_after=None):
            time.sleep(4)  # hold lock set long enough for the other landing to wait on it
            return slow(record, stop_after)
        first.publish = publish
        results = {}
        threads = [threading.Thread(target=lambda: results.__setitem__("lib", first.land({"lib": "HEAD"}))),
                   threading.Thread(target=lambda: (time.sleep(1.5),
                                                    results.__setitem__("two", self.lander().land({"two": "HEAD"}))))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        self.assertEqual({k: v["state"] for k, v in results.items()}, {"lib": "landed", "two": "landed"}, self.said)
        lines = self.set_json()["projects"]
        self.assertEqual((lines["lib"]["commit"], lines["two"]["commit"]), (lib_commit, two_commit))
        self.assertTrue(any("lock set held by" in s for s in self.said), self.said)

    def test_5_a_scrub_refusal_on_a_ref_name_publishes_nothing(self):
        before = git(self.home, "rev-parse", "main")
        advance(self.two, "v3")
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"two": "HEAD"}, branch="feat/forbiddenword", move_branch=True)
        self.assertIn("scrub", str(raised.exception))
        self.assertEqual(git(self.home, "rev-parse", "main"), before)
        self.assertFalse([r for r in self.remote_refs(self.two_remote) if "forbiddenword" in r or "landed" in r])

    def test_6_the_gate_takes_a_set_named_branch_only_from_a_landing(self):
        workspace = Workspace(self.d.config)
        lib = workspace.projects()["lib"]
        commit = advance(self.lib, "v5")
        refused = workspace.landing_rule(lib, commit, "refs/heads/main")
        self.assertIn("wb land", refused)
        self.assertIsNone(workspace.landing_rule(lib, commit, "refs/heads/feat/other"))  # the ordinary gate's
        landings.write(self.store, {"id": "ltest", "state": "refs-pushed", "job": "j_none",
                                    "projects": {"lib": {"commit": commit, "branch": "main"}}})
        self.assertEqual(workspace.landing_rule(lib, commit, "refs/heads/main"), "")
        landings.move(self.store, "ltest", "abandoned", refs_dropped=True)

    def test_7_a_worktree_two_landings_behind_still_checks_and_pushes(self):
        from wb import setwork
        workspace = Workspace(self.d.config)
        old = git(self.home, "rev-parse", "main~2")
        line = self.set_json()["projects"]["lib"]["commit"]
        tree = self.root / "behind-wt"
        git(self.lib, "worktree", "add", "-q", "-b", "feat/behind", str(tree), line)
        setwork.write(tree, old)
        said = []
        self.assertEqual(setwork.resolve(workspace, tree, say=said.append), old)  # its own revision, not the head
        self.assertRegex(said[0], r"^set [0-9a-f]{7}, 2 behind \(.+ moved; read from .+\): wb work sync$")
        self.assertIn(f"read from {tree / '.set'}", said[0])  # the file it read, not only "this folder"
        verdict = workspace.gate(workspace.projects()["lib"],
                                 [f"refs/heads/feat/behind {line} refs/heads/feat/behind {'0' * 40}"])
        self.assertEqual((verdict["gated"], verdict["refused"]), (True, []))  # the same pass decides, behind or not
        self.assertIn("/.set", (Path(git(tree, "rev-parse", "--git-common-dir")) / "info" / "exclude")
                      .read_text(encoding="utf-8"))

    def test_8_an_unconverted_consumer_is_listed_with_its_legacy_pin(self):
        from wb import setview
        from wb.workspace import Project
        old = git(self.lib, "rev-list", "--max-parents=0", "HEAD")  # lib's first commit, well behind its line
        app, _ = project(self.root, "app")
        (app / "project.toml").unlink()
        (app / "actions.toml").write_text("[jobs.x]\nsteps = [{ name = 'x', run = ['true'] }]\n", encoding="utf-8")
        (app / "lib.lock.json").write_text(json.dumps({"commit": old}) + "\n", encoding="utf-8")
        git(app, "add", "-A")
        git(app, "commit", "-q", "-m", "unconverted")
        git(app, "push", "-q", "origin", "main")
        git(app, "fetch", "-q", "origin")
        workspace = Workspace(self.d.config)
        workspace.projects()["app"] = Project("app", {}, app, None)
        text = "\n".join(setview.report(workspace))
        line = self.set_json()["projects"]["lib"]
        self.assertIn("app (no project.toml on origin/main)", text)
        self.assertIn(f"lib.lock.json:1 pins lib {old[:12]}", text)
        self.assertIn(f"copy commit {line['commit']} (mod {line['artifacts']['mod']['sha256']})", text)
        self.assertIn("lib ", text.split("not converted")[0])  # lib's own line is listed with its branch state

    def test_9_a_hold_lands_with_seeded_bytes_and_is_dropped(self):
        adapter = self.root / "adapter.jar"
        adapter.write_bytes(b"qualified adapter bytes")
        old = git(self.lib, "rev-list", "--max-parents=0", "HEAD")
        hold = {"file": str(adapter), "commit": old, "reason": "qualified once; requalify on current lines",
                "source": "the owner's backup"}
        result = self.lander().land({}, holds={"lib:adapter": hold})
        self.assertEqual(result["state"], "landed", self.said)
        held = self.set_json()["holds"]["lib:adapter"]
        self.assertEqual((held["commit"], held["artifacts"]["adapter"]["file"]), (old, "adapter.jar"))
        self.assertTrue((self.store / "seeded" / f"{held['artifacts']['adapter']['sha256']}.json").is_file())
        self.assertIn("Land hold lib:adapter", git(self.home, "log", "-1", "--format=%s", "main"))
        dropped = self.lander().land({}, drop_holds=["lib:adapter"])
        self.assertEqual(dropped["state"], "landed")
        self.assertNotIn("lib:adapter", self.set_json()["holds"])


    def test_9b_pins_inside_a_held_files_entry_are_the_holds(self):
        from wb import setview
        from wb.workspace import Project
        adapter = self.root / "held.jar"
        adapter.write_bytes(b"held bytes")
        first = git(self.lib, "rev-list", "--max-parents=0", "HEAD")
        built_against = git(self.two, "rev-list", "--max-parents=0", "HEAD")
        hold = {"file": str(adapter), "commit": first, "reason": "kept as qualified", "source": "a backup"}
        self.assertEqual(self.lander().land({}, holds={"lib:held": hold})["state"], "landed", self.said)
        digest = self.set_json()["holds"]["lib:held"]["artifacts"]["held"]["sha256"]
        consumer, _ = project(self.root, "consumer")
        (consumer / "project.toml").unlink()
        (consumer / "lock.json").write_text(json.dumps({"mods": [
            {"sha256": digest, "sourceCommit": first, "build": {"inputs": {"two": built_against}}},
            {"sha256": "0" * 64, "commit": built_against}]}, indent=1) + "\n", encoding="utf-8")
        git(consumer, "add", "-A")
        git(consumer, "commit", "-q", "-m", "unconverted, with a held entry")
        git(consumer, "push", "-q", "origin", "main")
        git(consumer, "fetch", "-q", "origin")
        workspace = Workspace(self.d.config)
        workspace.projects()["consumer"] = Project("consumer", {}, consumer, None)
        text = "\n".join(setview.report(workspace))
        self.assertIn(f"pins {first[:12]} for the hold lib:held", text)
        self.assertIn(f"pins {built_against[:12]} for the hold lib:held", text)  # built against, inside its entry
        self.assertIn(f"pins two {built_against[:12]}", text)  # the same commit outside the entry is a real pin
        self.assertIn("hold lib:held at", text)
        self.assertNotIn(f"pins {digest[:12]}", text)  # a SHA-256 is not a commit, though it starts with 40 hex
        self.assertEqual(self.lander().land({}, drop_holds=["lib:held"])["state"], "landed")

    def test_9c_a_change_to_the_sets_files_lands_under_its_landing_commit(self):
        checkout = self.set_checkout
        git(checkout, "fetch", "-q", "origin")
        git(checkout, "checkout", "-q", "-B", "feat/logic", "origin/main")
        (checkout / "project.toml").write_text('schema = 1\ngate = ["schema"]\n\n[project]\nname = "set"\n\n'
                                              '[checks.schema]\nsteps = [["{python}", "-c", "pass"]]\n',
                                              encoding="utf-8")
        (checkout / "build-logic").mkdir(exist_ok=True)
        (checkout / "build-logic" / "README.md").write_text("set.base\n", encoding="utf-8")
        git(checkout, "add", "-A")
        git(checkout, "commit", "-q", "-m", "build-logic")
        change = git(checkout, "rev-parse", "HEAD")
        before = self.set_json()
        result = self.lander().land({"set": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(git(self.home, "rev-parse", "main^"), change)  # the landing's commit sits on the change
        after = self.set_json()
        self.assertEqual(after["platform"]["logic"], git(checkout, "rev-parse", "HEAD:build-logic"))
        self.assertEqual(after["projects"], before["projects"])
        self.assertTrue(git(self.home, "log", "-1", "--format=%s", "main").startswith(f"Land set files {change[:8]}"))
        self.assertFalse(git(self.home, "for-each-ref", "refs/landing/"))  # the temporary ref is gone
        # A change that edits set.json is refused: only a landing writes it.
        git(checkout, "fetch", "-q", "origin")
        git(checkout, "checkout", "-q", "-B", "feat/sneaky", "origin/main")
        data = json.loads((checkout / "set.json").read_text(encoding="utf-8"))
        data["doctor"] = {"exempt": ["sneaky/**"]}
        (checkout / "set.json").write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        git(checkout, "commit", "-q", "-am", "sneaky")
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"set": "HEAD"})
        self.assertIn("edits set.json", str(raised.exception))
        workspace = Workspace(self.d.config)
        refused = workspace.landing_rule(workspace.projects()["set"], change, "refs/heads/main")
        self.assertIn("wb land set=", refused)

    def test_9d_gradle_in_a_step_is_the_sets_gradle_with_the_sets_arguments(self):
        from wb_core import setfile
        revision = "b" * 40
        setfile.export(self.store.parent / "sets", revision, setfile.dump(
            {**EMPTY_SET, "platform": {"java": 26, "gradle": {"version": "9.8.1"}}}))
        binary = self.store / "gradle" / "9.8.1" / "gradle-9.8.1" / "bin" / "gradle"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text('#!/bin/sh\necho gradle "$@"\n', encoding="utf-8")
        binary.chmod(0o755)
        envelope = self.c.submit("ci.run", {"project": "gradled", "set": revision}).result(timeout=300)
        self.assertEqual(envelope.outcome, "ok", envelope.summary)
        self.assertEqual(envelope.data["set"], revision)
        step = envelope.data["engine"]["jobs"]["build"]["steps"][0]
        log = Path(step["log"]).read_text(encoding="utf-8")
        self.assertIn(f"-Pset.dir={self.store.parent / 'sets' / revision}", log)
        self.assertIn("-Pset.exact=true", log)
        self.assertIn("hello", log)
        self.assertEqual(step["name"], "gradle hello")
        # A ./gradlew a step script starts gets the same values, as org.gradle.project.* system properties.
        opts = Path(envelope.data["engine"]["jobs"]["build"]["steps"][1]["log"]).read_text(encoding="utf-8")
        self.assertIn(f"-Dorg.gradle.project.set.dir={self.store.parent / 'sets' / revision}", opts)
        self.assertIn("-Dorg.gradle.project.set.exact=true", opts)

    def test_9e_a_ref_is_read_in_the_worktree_you_stand_in(self):
        from wb.land import _targets
        workspace = Workspace(self.d.config)
        tree = self.root / "lib-wt"
        git(self.lib, "worktree", "add", "-q", "-b", "feat/here", str(tree), "HEAD")
        (tree / "here.txt").write_text("here", encoding="utf-8")
        git(tree, "add", "-A")
        git(tree, "commit", "-q", "-m", "here")
        mine = git(tree, "rev-parse", "HEAD")
        self.assertEqual(_targets(workspace, ["lib=HEAD"], tree), {"lib": mine})  # this worktree's HEAD
        self.assertEqual(_targets(workspace, [], tree), {"lib": mine})
        self.assertEqual(_targets(workspace, ["two=HEAD"], tree), {"two": "HEAD"})  # another project: its own HEAD

    def test_9f_stand_ins_reach_gradle_and_vouch_for_nothing(self):
        from wb_core import artifacts
        lib_tree = git(self.lib, "rev-parse", "HEAD~1^{tree}")  # a tree CI built and kept (test_9b's hold landed after)
        kept = [p.stem for p in (self.store / "index" / "lib").glob("*.json")]
        lib_tree = lib_tree if lib_tree in kept else kept[0]
        records = self.root / "out" / "ci" / "records" / "gradled"
        before = sorted(p.parent.name for p in records.glob("*/summary.json"))
        envelope = self.c.submit("ci.run", {"project": "gradled", "set": "b" * 40, "stand_ins": {"lib": lib_tree},
                                            "if_needed": False}).result(timeout=300)
        self.assertEqual(envelope.outcome, "ok", envelope.summary)
        log = Path(envelope.data["engine"]["jobs"]["build"]["steps"][0]["log"]).read_text(encoding="utf-8")
        self.assertIn("-Pset.with.lib=", log)
        folder = log.split("-Pset.with.lib=")[1].split()[0]
        self.assertTrue(folder.endswith(str(Path("stand-ins") / "lib")) or folder.endswith("stand-ins/lib"))
        after = sorted(p.parent.name for p in records.glob("*/summary.json"))
        self.assertEqual(after, before)  # against stand-in bytes the run vouches for nothing
        self.assertEqual(envelope.data["stand_ins"], {"lib": lib_tree})
        self.assertTrue(artifacts.find(self.store, "lib", lib_tree))

    def test_9f2_a_build_against_stand_ins_is_kept_under_its_key_for_a_launch_to_find(self):
        from wb_core import artifacts
        kept = [p.stem for p in (self.store / "index" / "lib").glob("*.json") if "+" not in p.stem]
        lib_tree = kept[0]
        tree = git(self.two, "rev-parse", "HEAD^{tree}")
        plain = artifacts.find(self.store, "two", tree)
        envelope = self.c.submit("ci.run", {"project": "two", "stand_ins": {"lib": lib_tree}}).result(timeout=300)
        self.assertEqual(envelope.outcome, "ok", envelope.summary)
        self.assertTrue(envelope.data["stored"], "what the build made is kept")
        index = artifacts.find(self.store, "two", artifacts.built_key(tree, {"lib": lib_tree}))
        self.assertEqual((index["tree"], index["against"]), (tree, {"lib": lib_tree}))
        self.assertEqual(set(index["artifacts"]), set(envelope.data["stored"]))
        self.assertEqual(artifacts.find(self.store, "two", tree), plain)  # the line's build is not touched
        self.assertFalse(envelope.data["passes"])  # and it vouches for nothing

    def test_9g_only_lands_one_of_what_was_asked_and_tag_tags_its_commit(self):
        lib_commit, two_before = advance(self.lib, "v7"), self.set_json()["projects"]["two"]["commit"]
        advance(self.two, "v7")
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"lib": "HEAD"}, only=["nosuch"])
        self.assertIn("--only nosuch", str(raised.exception))
        result = self.lander().land({"lib": "HEAD", "two": "HEAD"}, only=["lib"], tag="rel-1")
        self.assertEqual(result["state"], "landed", self.said)
        lines = self.set_json()["projects"]
        self.assertEqual((lines["lib"]["commit"], lines["two"]["commit"]), (lib_commit, two_before))
        self.assertEqual(git(self.lib_remote, "rev-parse", "refs/tags/rel-1^{commit}"), lib_commit)
        self.assertFalse(git(self.two_remote, "tag", "--list", "rel-1"))
        self.assertIn("tag rel-1 on lib", git(self.home, "log", "-1", "--format=%B", "main"))
        workspace = Workspace(self.d.config)
        lib = workspace.projects()["lib"]
        self.assertEqual(workspace.landing_rule(lib, lib_commit, "refs/tags/rel-2"), "")  # the line: taken
        refused = workspace.landing_rule(lib, advance(self.lib, "v8"), "refs/tags/rel-2")
        self.assertIn("--tag rel-2", refused)  # never a line: wb land names the way
        with self.assertRaises(WorkspaceError) as raised:  # a scrub refusal on the tag publishes nothing
            self.lander().land({"lib": "HEAD"}, tag="forbiddenword-1")
        self.assertIn("scrub", str(raised.exception))
        self.assertFalse(git(self.lib_remote, "tag", "--list", "forbiddenword-1"))

    def test_9h_a_pass_writes_its_record_and_the_gate_record_in_the_store(self):
        from wb_core import passes
        line = self.set_json()["projects"]["lib"]
        tree = git(self.lib, "rev-parse", f"{line['commit']}^{{tree}}")
        found = list((self.store / "passes" / "lib" / tree).glob("build.*.json"))
        self.assertEqual(len(found), 1, found)
        record = json.loads(found[0].read_text(encoding="utf-8"))
        self.assertEqual((record["check"], record["tree"], record["commit"]), ("build", tree, line["commit"]))
        self.assertEqual(record["key"], passes.key("build", tree, record["identity"]))
        self.assertEqual(record["artifacts"]["lib-1.jar"]["sha256"], line["artifacts"]["mod"]["sha256"])
        gate = passes.read_gate(self.store, "lib", tree)
        self.assertEqual(gate["checks"], {"build": record["key"]})
        # The push gate reads that record: no run summary is needed for the tree any more.
        workspace = Workspace(self.d.config)
        verdict = workspace.gate(workspace.projects()["lib"],
                                 [f"refs/heads/feat/x {line['commit']} refs/heads/feat/x {'0' * 40}"])
        self.assertEqual((verdict["refused"], verdict["notes"]), ([], []))

    def test_9h2_a_tree_built_again_under_another_set_lands_the_bytes_its_pass_names(self):
        # A build whose bytes depend on the set (a manifest naming the platform's digest) gives one tree other files
        # under another set. The Store index keeps the tree's first build; the pass record under the set the landing
        # lands onto names this set's bytes, and those are what the line must carry.
        import hashlib
        commit = advance(self.lib, "v-set-dependent")
        ran = self.c.submit("ci.run", {"project": "lib", "commit": commit}).result(timeout=120)
        self.assertEqual(ran.outcome, "ok", ran.summary)
        tree = git(self.lib, "rev-parse", f"{commit}^{{tree}}")
        record_path, = (self.store / "passes" / "lib" / tree).glob("build.*.json")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        first = record["artifacts"]["lib-1.jar"]["sha256"]
        rebuilt = b"lib built under another platform digest"
        digest = hashlib.sha256(rebuilt).hexdigest()
        kept = self.store / "files" / digest / "lib-1.jar"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_bytes(rebuilt)
        record["artifacts"]["lib-1.jar"]["sha256"] = digest
        # Another file of the check whose name the glob's file part also matches (as orthlib-*-dev.jar matches
        # orthlib-mixinkit-0.5.0-dev.jar): the index's path picks the file, the record its bytes.
        other = b"another jar of the same check"
        other_digest = hashlib.sha256(other).hexdigest()
        (self.store / "files" / other_digest).mkdir(parents=True, exist_ok=True)
        (self.store / "files" / other_digest / "lib-extra-1.jar").write_bytes(other)
        record["artifacts"]["lib-extra-1.jar"] = {"sha256": other_digest}
        record_path.chmod(0o644)
        record_path.write_text(json.dumps(record), encoding="utf-8")
        result = self.lander().land({"lib": commit})
        self.assertEqual(result["state"], "landed", self.said)
        line = self.set_json()["projects"]["lib"]
        self.assertNotEqual(first, digest)
        self.assertEqual(line["artifacts"]["mod"]["sha256"], digest)

    def test_9i_a_killed_publisher_holds_lock_set_until_its_deadline_then_the_next_lands(self):
        advance(self.lib, "v9")
        deadline = 12
        # The publisher is killed with its landing refs pushed: its set.land job holds lock set to the deadline.
        killed = self.lander().land({"lib": "HEAD"}, deadline=deadline, stop_after="refs")
        self.assertEqual(killed["state"], "refs-pushed")
        stopped_at = time.time()
        commit = advance(self.two, "v9")
        self.said.clear()
        result = self.lander().land({"two": "HEAD"})
        waited = time.time() - stopped_at
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(self.set_json()["projects"]["two"]["commit"], commit)
        self.assertTrue(any("lock set held by" in s for s in self.said), self.said)
        self.assertGreaterEqual(waited, deadline - 1)  # it waited for the deadline, not a moment less
        record = landings.read(self.store, killed["landing"])
        self.assertEqual(record["state"], "abandoned")
        self.assertIn("deadline", record["why"])
        self.lander().reconcile()  # the killed landing's refs go with the next landing's reconcile
        self.assertFalse([r for r in self.remote_refs(self.lib_remote) if "refs/landed/" in r])

    def test_9j_a_doctor_exempt_entry_lands_with_its_reason_and_is_removed(self):
        before = git(self.home, "rev-parse", "main")
        recorded = {"lib:docs/recorded/*-inputs.json": "the commits inspected on one day, recorded",
                    "two:tools/build.ps1": "the commits inspected on one day, recorded"}
        result = self.lander().land({}, doctor_exempt=recorded)
        self.assertEqual(result["state"], "landed", self.said)
        exempt = self.set_json()["doctor"]["exempt"]
        self.assertEqual([(e["project"], e["path"], e["reason"]) for e in exempt],
                         [("lib", "docs/recorded/*-inputs.json", recorded["lib:docs/recorded/*-inputs.json"]),
                          ("two", "tools/build.ps1", recorded["two:tools/build.ps1"])])
        self.assertTrue(all(len(e["since"]) == 10 for e in exempt), exempt)
        message = git(self.home, "log", "-1", "--format=%B", "main")
        self.assertTrue(message.startswith("Land doctor exempt 2 paths of lib, two"), message)
        self.assertIn("doctor exempt two:tools/build.ps1: the commits inspected", message)
        self.assertEqual(git(self.home, "rev-parse", "main^"), before)  # one landing, nothing else moved
        moved = git(self.home, "rev-parse", "main")
        refused = {
            "nosuch:docs/x.md": "no line in the set and is not registered",  # neither a line nor registered
            "lib:/etc/x": "not relative",
            "lib:docs/../x": "'..' part",
            "lib:**/*": "names every file",
            "lib:docs\\x.md": "'/' separates",
            "lib:tools/build.ps1 ": "a part is letters",
            "docs/x.md": "<project>:<glob>",
        }
        for key, why in refused.items():
            with self.assertRaises(WorkspaceError, msg=key) as raised:
                self.lander().land({}, doctor_exempt={key: "a reason"})
            self.assertIn(why, str(raised.exception), key)
        with self.assertRaises(WorkspaceError) as raised:  # one already there is refused, with what it says
            self.lander().land({}, doctor_exempt={"two:tools/build.ps1": "again"})
        self.assertIn("exempt already (the commits inspected", str(raised.exception))
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({}, doctor_unexempt=["lib:docs/other.md"])
        self.assertIn("has no lib:docs/other.md to remove", str(raised.exception))
        self.assertEqual(git(self.home, "rev-parse", "main"), moved)  # no refusal moved the Set
        restated = self.lander().land({}, doctor_unexempt=["two:tools/build.ps1"],
                                      doctor_exempt={"two:tools/build.ps1": "the recipe of a held build"})
        self.assertEqual(restated["state"], "landed", self.said)
        self.assertEqual([e["reason"] for e in self.set_json()["doctor"]["exempt"] if e["project"] == "two"],
                         ["the recipe of a held build"])
        removed = self.lander().land({}, doctor_unexempt=["lib:docs/recorded/*-inputs.json", "two:tools/build.ps1"])
        self.assertEqual(removed["state"], "landed", self.said)
        self.assertNotIn("exempt", self.set_json()["doctor"])
        self.assertTrue(git(self.home, "log", "-1", "--format=%s", "main")
                        .startswith("Land doctor unexempt 2 paths of lib, two"))

    def test_9k_doctor_exempt_on_the_command_line_is_wb_sets_and_needs_a_reason(self):
        import contextlib
        import io
        from wb import cli
        for argv in (["set", "doctor-exempt", "add", "lib:docs/x.md"], ["land", "--doctor-exempt", "lib:docs/x.md"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit):
                cli.build_parser().parse_args(argv)
            self.assertIn("--reason" if argv[0] == "set" else "unrecognized arguments: --doctor-exempt",
                          err.getvalue())
        args = cli.build_parser().parse_args(["set", "doctor-exempt", "add", "lib:a.md", "two:b/*.md", "--reason",
                                              "recorded"])
        self.assertEqual((args.keys, args.reason), (["lib:a.md", "two:b/*.md"], "recorded"))

    def close_main(self, repo: Path) -> Path:
        """A pre-push hook in ``repo`` that refuses a push to main while the file it returns exists, and takes
        every other ref (a landing ref among them)."""
        hook = repo / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\nwhile read local sha remote there; do\n"
                        "  if [ \"$remote\" = refs/heads/main ] && [ -e .git/closed ]; then\n"
                        "    echo 'hook: main is closed' >&2; exit 1\n  fi\ndone\nexit 0\n", encoding="utf-8")
        hook.chmod(0o755)
        closed = repo / ".git" / "closed"
        self.addCleanup(closed.unlink, missing_ok=True)
        return closed

    def test_9l_a_branch_push_that_would_be_refused_ends_the_landing_before_the_set_moves(self):
        closed = self.close_main(self.two)
        closed.touch()
        before = git(self.home, "rev-parse", "main"), git(self.two_remote, "rev-parse", "main")
        advance(self.two, "v9l")
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"two": "HEAD"})  # its landing ref is taken: only the branch's own push is refused
        self.assertIn("hook: main is closed", str(raised.exception))
        self.assertIn("nothing was landed", str(raised.exception))
        self.assertEqual((git(self.home, "rev-parse", "main"), git(self.two_remote, "rev-parse", "main")), before)
        self.assertFalse([r for r in self.remote_refs(self.two_remote) if "refs/landed/" in r])
        record = max(landings._every(self.store), key=lambda found: found.get("created", 0))
        self.assertEqual((record["state"], list(record["projects"])), ("abandoned", ["two"]))
        self.assertIn("would be refused", record["why"])
        self.assertNotIn("closed", json.dumps(record))  # what a hook said is shown, never kept
        self.wait_settled(record["job"], timeout=20)
        closed.unlink()
        self.assertEqual(self.lander().land({"two": "HEAD"})["state"], "landed", self.said)

    def test_9l2_a_branch_the_remote_would_not_fast_forward_ends_the_landing_before_the_set_moves(self):
        other = self.root / "two-elsewhere"  # another clone moves the remote's main where this one has not been
        git(self.root, "clone", "-q", str(self.two_remote), str(other))
        (other / "elsewhere.txt").write_text("elsewhere", encoding="utf-8")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "elsewhere")
        git(other, "push", "-q", "origin", "HEAD:main")
        before = git(self.home, "rev-parse", "main"), git(self.two_remote, "rev-parse", "main")
        local = advance(self.two, "v9l2")  # it descends from the line, and not from what the remote's main holds now
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"two": "HEAD"})
        self.assertIn("nothing was landed", str(raised.exception))
        self.assertIn("two main", str(raised.exception))
        self.assertEqual((git(self.home, "rev-parse", "main"), git(self.two_remote, "rev-parse", "main")), before)
        self.assertFalse([r for r in self.remote_refs(self.two_remote) if "refs/landed/" in r])
        git(self.two, "fetch", "-q", "origin")
        git(self.two, "merge", "-q", "--no-edit", "origin/main")  # both histories: the push is a fast-forward now
        self.assertEqual(self.lander().land({"two": "HEAD"})["state"], "landed", self.said)
        git(self.two_remote, "merge-base", "--is-ancestor", local, "main")  # raises unless main holds it

    def test_9m_a_branch_refused_after_the_set_moved_is_said_so_and_is_finished_once_it_holds_its_line(self):
        closed = self.close_main(self.two)
        commit = advance(self.two, "v9m")
        lander = self.lander()
        made = lander._commit

        def closes_after_the_rehearsal(record):
            closed.touch()
            return made(record)
        lander._commit = closes_after_the_rehearsal
        started = time.time()
        result = lander.land({"two": "HEAD"}, deadline=300)
        self.assertEqual(result["state"], "set-pushed", self.said)
        self.assertIn("hook: main is closed", result["behind"][0])
        self.assertEqual(self.set_json()["projects"]["two"]["commit"], commit)
        self.assertNotEqual(git(self.two_remote, "rev-parse", "main"), commit)
        record = landings.read(self.store, result["landing"])
        self.assertEqual(record["behind"], ["two main"])
        self.assertNotIn("closed", json.dumps(record))
        self.wait_settled(record["job"], timeout=30)  # the job gives lock set back now, not at its deadline
        self.assertLess(time.time() - started, 120)
        self.assertEqual(self.c.job(record["job"]).refresh().get("outcome"), "finding")
        self.assertIn(f"{result['landing']} still behind", self.lander().reconcile())
        # The branch comes to hold the line by another route (a merge on the remote): the landing is finished.
        ahead = advance(self.two, "v9m and more")
        git(self.two, "push", "-q", "--no-verify", "origin", f"{ahead}:refs/heads/main")
        self.assertIn(f"{result['landing']} finished", self.lander().reconcile())
        self.assertEqual(landings.read(self.store, result["landing"])["state"], "landed")
        self.assertFalse([r for r in self.remote_refs(self.two_remote) if "refs/landed/" in r])
        closed.unlink()
        self.assertEqual(self.lander().land({"two": "HEAD"})["state"], "landed", self.said)
        self.assertEqual(self.set_json()["projects"]["two"]["commit"], ahead)

    def test_9n_a_push_the_scrub_would_refuse_ends_the_landing_before_any_check_runs(self):
        import os
        from unittest import mock
        from wb import hooks
        hook = self.two / ".git" / "hooks" / "pre-push"  # as wb setup writes it: pushes from here are scrubbed
        hook.write_text(hooks.stub("pre-push"), encoding="utf-8")
        self.addCleanup(hook.unlink, missing_ok=True)
        rules = self.root / "rules.toml"
        rules.write_text("", encoding="utf-8")
        clean = git(self.two, "rev-parse", "HEAD")
        self.addCleanup(git, self.two, "reset", "-q", "--hard", clean)
        for text in ("a forbiddenword here\n", "nothing here\n"):  # the second commit takes the word out again
            (self.two / "notes.txt").write_text(text, encoding="utf-8")
            git(self.two, "add", "-A")
            git(self.two, "commit", "-q", "-m", "notes")
        before = git(self.home, "rev-parse", "main"), len(self.c.jobs(limit=500))
        with mock.patch.dict(os.environ, {"ORTHRUS_SCRUB_RULES_FILE": str(rules),
                                          "ORTHRUS_SCRUB_TERMS_FILE": str(self.root / "terms.txt")}):
            self.assertEqual(hooks.push_would_find(self.two, clean, "refs/heads/main", clean), [])
            for dry in (True, False):  # a dry landing is refused as early: it never reaches the rehearsal
                with self.assertRaises(WorkspaceError) as raised:
                    self.lander().land({"two": "HEAD"}, dry=dry)
                self.assertIn("nothing was checked or landed", str(raised.exception))
                self.assertIn("two main: ", str(raised.exception))
                self.assertNotIn("forbiddenword", str(raised.exception))  # a personal term is never printed
        self.assertEqual((git(self.home, "rev-parse", "main"), len(self.c.jobs(limit=500))), before)  # no check ran
        hook.unlink()
        self.assertEqual(hooks.push_would_find(self.two, "HEAD", "refs/heads/main", clean), [])  # not scrubbed here

    def test_9o_a_configured_remote_is_where_a_landing_publishes(self):
        from wb import config as wbconfig
        forge = self.root / "remotes" / "lib-forge.git"  # [workspace] remote names it; origin is left behind
        git(self.root, "clone", "-q", "--bare", str(self.lib_remote), str(forge))
        git(self.lib, "remote", "add", "forge", str(forge))
        git(self.lib, "fetch", "-q", "forge")
        git(self.lib, "remote", "set-head", "forge", "main")
        before = git(self.lib_remote, "rev-parse", "main")
        values = {**self.d.config.values, "workspace": {**self.d.config.values["workspace"], "remote": "forge"}}
        workspace = Workspace(wbconfig.Config(self.d.config.folder, values, getattr(self.d.config, "origins", {})))
        try:
            commit = advance(self.lib, "v9o")
            result = Lander(workspace, self.c, say=self.said.append).land({"lib": "HEAD"})
            self.assertEqual(result["state"], "landed", self.said)
            self.assertEqual(self.set_json()["projects"]["lib"]["commit"], commit)
            self.assertEqual(git(forge, "rev-parse", "main"), commit)
            self.assertFalse([r for r in self.remote_refs(forge) if "refs/landed/" in r])
            self.assertEqual(git(self.lib_remote, "rev-parse", "main"), before)  # origin was never pushed to
        finally:
            git(self.lib, "push", "-q", "--no-verify", "origin", "HEAD:main")  # the later tests land lib on origin
            git(self.lib, "fetch", "-q", "origin")
            git(self.lib, "remote", "remove", "forge")

    def test_9p_a_pull_request_that_cannot_be_marked_merged_leaves_the_landing_landed(self):
        from wb import forge
        asked = []
        def broken(repo, remote, base, commit, say, auth=None):
            asked.append((Path(repo), remote, base, commit))
            raise RuntimeError("the forge is down")
        commit = advance(self.lib, "v9p")
        with mock.patch.object(forge, "mark_landed", broken):
            result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(asked, [(self.lib, "origin", "main", commit)])
        self.assertEqual(git(self.lib_remote, "rev-parse", "main"), commit)
        self.assertTrue(self.said[-1].startswith(f"warning: the pull request for {commit[:12]} could not be marked"),
                        self.said[-1])

    def gated(self, **ci):
        workspace = Workspace(self.d.config)
        workspace.ci = {**workspace.ci, **ci}
        return Lander(workspace, self.c, say=self.said.append)

    def test_9q_only_a_named_lander_lands(self):
        from wb import setwork
        who = lambda name: [sys.executable, "-c", f"print({name!r})"]  # noqa: E731
        commit = advance(self.lib, "gated")
        before = (git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main"))
        jobs = len(self.c.jobs(limit=500))
        other = self.gated(landers=["kim"], lander_command=who("lee"))
        with self.assertRaises(WorkspaceError) as caught:  # a dry landing is open to anyone: see test_9q2
            other.land({"lib": "HEAD"})
        self.assertIn("only kim may land", str(caught.exception))
        with self.assertRaises(WorkspaceError):
            other.reconcile()
        self.assertEqual(len(self.c.jobs(limit=500)), jobs)  # nothing was checked
        self.assertEqual((git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main")), before)
        lander = self.gated(landers=["kim"], lander_command=who("kim"))
        stopped = lander.land({"lib": "HEAD"}, deadline=5, stop_after="set")  # landed, branch behind
        self.assertEqual(landings.read(self.store, stopped["landing"])["caller"], "kim")
        self.wait_settled(landings.read(self.store, stopped["landing"])["job"])
        self.said.clear()  # a dry landing by anyone else says what is open, and finishes nothing
        self.assertEqual(other.land({"lib": "HEAD"}, dry=True)["state"], "unchanged", self.said)
        self.assertTrue(any(s.startswith(f"open landing(s) {stopped['landing']} (set-pushed): only kim may finish")
                            for s in self.said), self.said)
        self.assertEqual(landings.read(self.store, stopped["landing"])["state"], "set-pushed")
        self.assertNotEqual(git(self.lib_remote, "rev-parse", "main"), commit)
        told = []
        self.assertEqual(setwork.settle(other, told.append), [])  # wb work sync by anyone else pushes nothing
        self.assertIn(stopped["landing"], told[0])
        self.assertIn("only kim may finish", told[0])
        self.assertNotEqual(git(self.lib_remote, "rev-parse", "main"), commit)
        done = setwork.settle(self.gated(landers=["kim"], lander_command=who("kim")), told.append)
        self.assertTrue(any(stopped["landing"] in d for d in done), done)
        self.assertEqual(git(self.lib_remote, "rev-parse", "main"), commit)

    def test_9q2_anyone_may_make_a_dry_landing_and_is_told_what_to_hand_over(self):
        from wb.client import WbError
        who = lambda name: [sys.executable, "-c", f"print({name!r})"]  # noqa: E731
        commit = advance(self.lib, "dry by another")
        refs = {remote: self.remote_refs(remote) for remote in (self.home, self.lib_remote)}
        # lee is no lander and has no landing token (the file is missing): neither is asked of a dry landing
        other = self.gated(landers=["kim", "ann"], lander_command=who("lee"),
                           landing_token_file=str(self.root / "no-such-token"))
        self.said.clear()
        result = other.land({"lib": "HEAD"}, dry=True)
        self.assertEqual(result["state"], "dry", self.said)
        self.assertEqual(json.loads(result["set_json"])["projects"]["lib"]["commit"], commit)
        self.assertIn(f"lib {commit[:8]}", result["message"].splitlines()[0])
        self.assertEqual(result["handoff"], f"wb land lib={commit}")
        self.assertEqual(self.said[-1], f"validated. Hand it to kim or ann: wb land lib={commit}")
        self.assertIsNone(landings.read(self.store, result["landing"]))  # no record, so nothing to clean up
        self.assertEqual({remote: self.remote_refs(remote) for remote in refs}, refs)  # nothing moved anywhere
        done = self.c.jobs(command="ci.land", limit=1)[0]
        self.assertEqual((done["outcome"], done["data"]["state"]), ("ok", "dry"), done.get("summary"))
        # What changes the Store or the Set is a lander's, and is refused before anything is checked.
        jobs = len(self.c.jobs(limit=500))
        hold = {"lib:mod": {"file": str(self.root / "x.jar"), "commit": commit, "reason": "r"}}
        for flag, kwargs in (("set=<ref>", {"targets": {"lib": "HEAD", "set": "HEAD"}}),
                             ("--hold", {"holds": hold}), ("--drop-hold", {"drop_holds": ["lib:mod"]}),
                             ("--third", {"third": {"t": {"source": "s", "licence": "MIT"}}}),
                             ("platform.<key>", {"platform": {"gradle": "9.0"}}),
                             ("--doctor-exempt", {"doctor_exempt": {"lib:docs/*": "why"}}),
                             ("--doctor-unexempt", {"doctor_unexempt": ["lib:docs/*"]})):
            with self.subTest(flag=flag), self.assertRaises(WorkspaceError) as caught:
                other.land(kwargs.pop("targets", {"lib": "HEAD"}), dry=True, **kwargs)
            self.assertIn(f"a dry landing by a non-lander takes project targets only; {flag} changes the Store or "
                          "the Set", str(caught.exception))
        self.assertEqual(len(self.c.jobs(limit=500)), jobs)
        # set.land and set.reach are wb land's plumbing: the daemon refuses them from anything else.
        base = git(self.home, "rev-parse", "main")
        for command, params in (("set.land", {"landing": "lbyhand", "base": base, "projects": {}, "dry": True}),
                                ("set.reach", {"base": base, "projects": {}})):
            with self.subTest(command=command), self.assertRaises(WbError) as refused:
                self.c.submit(command, params)
            self.assertIn("is plumbing of wb land and is not run directly; use wb land", str(refused.exception))
        git(self.lib, "reset", "-q", "--hard", "HEAD~1")  # the later tests land lib from its line

    def test_9r_every_push_of_a_landing_carries_the_landing_credential(self):
        token = self.root / "landing-token"
        token.write_text("tok\n", encoding="utf-8")
        advance(self.lib, "credential")
        pushes, real = [], subprocess.run
        def spy(args, *rest, **kwargs):
            if list(args[:2]) == ["git", "push"]:
                pushes.append((args, kwargs.get("env") or {}))
            return real(args, *rest, **kwargs)
        lander = self.gated(landing_user="lander", landing_token_file=str(token))
        with mock.patch("wb.land.subprocess.run", spy):
            result = lander.land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        remote_pushes = [(a, e) for a, e in pushes if "--no-verify" not in a]  # not the Set change into its home
        self.assertTrue(any("refs/heads/main" in " ".join(a) for a, _ in remote_pushes), pushes)
        for args, env in remote_pushes:
            keys = {env.get(f"GIT_CONFIG_KEY_{i}"): env.get(f"GIT_CONFIG_VALUE_{i}")
                    for i in range(int(env.get("GIT_CONFIG_COUNT") or 0))}
            self.assertEqual(keys.get("http.extraHeader"), f"Authorization: {lander.gate.auth()}", args)
            self.assertEqual(keys.get("credential.helper"), "", args)
        token.unlink()
        with self.assertRaises(WorkspaceError) as caught:
            self.gated(landing_token_file=str(token)).land({"lib": "HEAD"})
        self.assertIn("missing or empty", str(caught.exception))

    def test_9s_a_branch_the_forge_bars_the_landing_credential_from_ends_the_landing_before_the_set_moves(self):
        from wb import forge
        advance(self.lib, "barred")
        before = (git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main"))
        asked = []
        def can_push(repo, remote, branch, auth=None):
            asked.append(branch)
            return False
        with mock.patch.object(forge, "can_push", can_push):
            with self.assertRaises(WorkspaceError) as caught:
                self.lander().land({"lib": "HEAD"})
        self.assertIn("may not push lib main", str(caught.exception))
        self.assertEqual(asked[0], "main")
        self.assertEqual((git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main")), before)
        self.assertFalse([r for r in self.remote_refs(self.lib_remote) if "refs/landed/" in r])
        result = self.lander().land({"lib": "HEAD"})  # the forge that cannot say is left to the push
        self.assertEqual(result["state"], "landed", self.said)

    def ci_runs_since(self, before: set) -> list:
        return [job for job in self.c.jobs(limit=500) if job.get("job") not in before and job.get("command") == "ci.run"]

    def test_9t1_branch_naming_another_branch_moves_the_line_and_needs_move_branch_off_the_default(self):
        landed = self.lander().land({"two": "HEAD"})["state"]  # two's line at its HEAD, on main
        self.assertIn(landed, ("landed", "unchanged"), self.said)
        main_before = git(self.two_remote, "rev-parse", "main")
        commit = advance(self.two, "v9t")
        before = git(self.home, "rev-parse", "main")
        with self.assertRaises(WorkspaceError) as raised:  # --branch read as "where the commit comes from"
            self.lander().land({"two": "HEAD"}, branch="side")
        self.assertIn("--move-branch", str(raised.exception))
        self.assertIn("not the branch the commit comes from", str(raised.exception))
        self.assertEqual(git(self.home, "rev-parse", "main"), before)
        self.said.clear()
        result = self.lander().land({"two": "HEAD"}, branch="side", move_branch=True)
        self.assertEqual(result["state"], "landed", self.said)
        self.assertIn("two: the tracked branch changes from main to side", self.said)
        line = self.set_json()["projects"]["two"]
        self.assertEqual((line["commit"], line["branch"]), (commit, "side"))
        self.assertEqual(git(self.two_remote, "rev-parse", "side"), commit)
        self.assertEqual(git(self.two_remote, "rev-parse", "main"), main_before)  # behind the line, as in the field
        self.assertIn("onto side", git(self.home, "log", "-1", "--format=%s", "main"))

    def test_9t2_the_same_commit_on_the_same_branch_is_a_no_op(self):
        before = git(self.home, "rev-parse", "main")
        self.assertEqual(self.lander().land({"two": "HEAD"}, branch="side")["state"], "unchanged")
        self.assertEqual(self.lander().land({"two": "HEAD"})["state"], "unchanged")
        self.assertEqual(git(self.home, "rev-parse", "main"), before)

    def test_9t3_the_same_commit_moves_onto_the_default_branch_by_fast_forward_on_its_recorded_passes(self):
        commit = git(self.two, "rev-parse", "HEAD")
        self.assertEqual(self.set_json()["projects"]["two"]["commit"], commit)
        jobs = {job.get("job") for job in self.c.jobs(limit=500)}
        self.said.clear()
        result = self.lander().land({"two": commit}, branch="main")  # back onto the default: no --move-branch
        self.assertEqual(result["state"], "landed", self.said)
        self.assertIn("two: the tracked branch changes from side to main", self.said)
        line = self.set_json()["projects"]["two"]
        self.assertEqual((line["commit"], line["branch"]), (commit, "main"))
        self.assertEqual(git(self.two_remote, "rev-parse", "main"), commit)  # fast-forwarded
        message = git(self.home, "log", "-1", "--format=%B", "main")
        self.assertIn(f"Land two {commit[:8]} onto main", message)
        self.assertIn("tracked branch side -> on main", message)
        runs = self.ci_runs_since(jobs)
        self.assertTrue(runs)  # the gate was asked, and the passes the commit earned stood: nothing was built again
        for job in runs:
            self.assertIn("0 job(s) passed", job.get("summary") or "", job)

    def test_9t4_a_branch_holding_commits_the_landed_commit_lacks_is_refused_before_any_check(self):
        commit = advance(self.two, "v9t4")
        self.assertEqual(self.lander().land({"two": "HEAD"})["state"], "landed", self.said)
        other = self.root / "two-side"  # another clone puts a commit on side that the line lacks
        git(self.root, "clone", "-q", "-b", "side", str(self.two_remote), str(other))
        (other / "side.txt").write_text("side", encoding="utf-8")
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "side")
        git(other, "push", "-q", "--no-verify", "origin", "HEAD:side")
        git(self.two, "fetch", "-q", "origin")
        before = git(self.home, "rev-parse", "main"), git(self.two_remote, "rev-parse", "side")
        jobs = {job.get("job") for job in self.c.jobs(limit=500)}
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"two": commit}, branch="side", move_branch=True)
        self.assertIn("cannot fast-forward", str(raised.exception))
        self.assertIn("nothing was landed", str(raised.exception))
        self.assertEqual((git(self.home, "rev-parse", "main"), git(self.two_remote, "rev-parse", "side")), before)
        self.assertEqual(self.set_json()["projects"]["two"]["branch"], "main")
        self.assertFalse(self.ci_runs_since(jobs))  # refused before any check ran
        self.assertFalse([r for r in self.remote_refs(self.two_remote) if "refs/landed/" in r])

    def test_y_the_backup_keeps_the_set_and_the_seeded_bytes(self):
        from wb import backup
        folder = Path(tempfile.mkdtemp(prefix="wb-backup-"))
        bundled = backup._set_bundle(self.d.config, folder)
        self.assertIn("set.bundle", bundled)
        self.assertEqual(subprocess.run(["git", "bundle", "verify", str(folder / "set.bundle")], cwd=self.home,
                                        capture_output=True).returncode, 0)
        seeded = backup._seeded(self.d.config, folder)
        self.assertTrue(any(name.endswith("/adapter.jar") for name in seeded), seeded)  # test_9's hold bytes

    def test_z_a_landing_made_elsewhere_is_built_on(self):
        remote = self.root / "remotes" / "set.git"
        git(self.root, "clone", "-q", "--bare", str(self.home), str(remote))
        git(self.home, "remote", "add", "origin", str(remote))
        elsewhere = self.root / "elsewhere"  # another machine's landing, pushed to the Set's remote
        git(self.root, "clone", "-q", str(remote), str(elsewhere))
        data = json.loads((elsewhere / "set.json").read_text(encoding="utf-8"))
        data["doctor"] = {"exempt": ["evidence/**"]}
        (elsewhere / "set.json").write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        git(elsewhere, "commit", "-q", "-am", "elsewhere")
        git(elsewhere, "push", "-q", "origin", "main")
        commit = advance(self.lib, "v6")
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(git(remote, "rev-parse", "main"), git(self.home, "rev-parse", "main"))  # pushed: the commit point
        landed = json.loads(git(remote, "show", "main:set.json"))
        self.assertEqual((landed["projects"]["lib"]["commit"], landed["doctor"]), (commit, {"exempt": ["evidence/**"]}))
        self.assertTrue(any("moved elsewhere" in s for s in self.said), self.said)


# A consumer's check that resolves its producer's file the way set.jar does: from the set the run builds against
# (-Pset.dir, which ci.run hands a step's ./gradlew in GRADLE_OPTS) and the Store, and that needs a symbol in it.
CONSUMER_CHECK = """import json, os, pathlib, sys
values = dict(a[len("-Dorg.gradle.project."):].split("=", 1) for a in os.environ.get("GRADLE_OPTS", "").split()
              if a.startswith("-Dorg.gradle.project.") and "=" in a)
doc = json.loads((pathlib.Path(values["set.dir"]) / "set.json").read_text(encoding="utf-8"))
item = doc["projects"]["lib"]["artifacts"]["mod"]
data = (pathlib.Path(values["set.store"]) / "files" / item["sha256"] / item["file"]).read_text(encoding="utf-8")
need = pathlib.Path("needs.txt").read_text(encoding="utf-8").strip()
if need not in data:
    sys.exit(f"cannot find symbol {need} in lib {item['sha256'][:12]}")
out = pathlib.Path("out")
out.mkdir(exist_ok=True)
(out / "app-1.jar").write_text("app built against " + item["sha256"], encoding="utf-8")
"""
CONSUMER = """schema = 1
gate = ["build"]

[project]
name = "app"

[uses]
lib = "mod"

[artifacts.mod]
check = "build"
file = "out/app-*.jar"{mod_id}

[checks.build]
steps = [["{{python}}", "check.py"]]
{launch}"""


class Reach(unittest.TestCase):
    """A producer and its consumer: landed together, the consumer builds against the producer's new line; a producer
    landed alone reaches the consumer, whose gate runs against the would-be set (or whose pass stands); a
    byte-identical producer reaches nobody; and the Set gate refuses a private URL and two builds of one mod id."""

    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-reach-"))
        cls.root = root
        cls.lib, cls.lib_remote = project(root, "lib")
        cls.app, cls.app_remote = project(root, "app")
        cls.home = root / "set.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(cls.home))
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        platform = {"java": 26, "gradle": {"version": "9.8.1"}}
        (seed / "set.json").write_text(json.dumps({**EMPTY_SET, "platform": platform}, indent=1) + "\n",
                                       encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", str(cls.home), "main")
        out = root / "out"
        cls.store = out / "store"
        # The set's Gradle in the Store, so a run hands its steps -Pset.dir and -Pset.store (never run here).
        binary = cls.store / "gradle" / "9.8.1" / "gradle-9.8.1" / "bin" / "gradle"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text('#!/bin/sh\necho gradle "$@"\n', encoding="utf-8")
        binary.chmod(0o755)
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [modules.ci]

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""

            [modules.ci.projects.app]
            repo = '{cls.app}'
            jdk = ""
            """, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.said = []

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def lander(self):
        self.said.clear()
        return Lander(Workspace(self.d.config), self.c, say=self.said.append)

    def set_json(self):
        return json.loads(git(self.home, "show", "main:set.json"))

    def consumer(self, needs: str, mod_id: str = "", launch: str = "") -> str:
        (self.app / "project.toml").write_text(CONSUMER.format(
            mod_id=f'\nmod_id = "{mod_id}"' if mod_id else "", launch=launch), encoding="utf-8")
        (self.app / "check.py").write_text(CONSUMER_CHECK, encoding="utf-8")
        (self.app / "needs.txt").write_text(needs + "\n", encoding="utf-8")
        git(self.app, "add", "-A")
        git(self.app, "commit", "-q", "-m", f"needs {needs}")
        return git(self.app, "rev-parse", "HEAD")

    def test_1_a_producer_and_a_consumer_needing_its_new_symbol_land_together(self):
        self.assertEqual(self.lander().land({"lib": "HEAD"})["state"], "landed", self.said)  # lib v1: no symbol yet
        lib = advance(self.lib, "v2 EMISSIVE_PARTICLES")
        app = self.consumer("EMISSIVE_PARTICLES")
        result = self.lander().land({"lib": "HEAD", "app": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        lines = self.set_json()["projects"]
        self.assertEqual((lines["lib"]["commit"], lines["app"]["commit"]), (lib, app))
        # app ran after lib, against the would-be set that names lib's new file, not against the head.
        order = [s for s in self.said if s.startswith("checking ")]
        self.assertTrue(order[0].startswith("checking lib") and order[1].startswith("checking app"), order)
        self.assertIn("would-be set candidate-", order[1])
        tree = git(self.app, "rev-parse", "HEAD^{tree}")
        record = json.loads(next((self.store / "passes" / "app" / tree).glob("build.*.json")).read_text("utf-8"))
        self.assertTrue(record["set"].startswith("candidate-"), record)
        built = (self.store / "files" / lines["app"]["artifacts"]["mod"]["sha256"] / "app-1.jar").read_text("utf-8")
        self.assertEqual(built, "app built against " + lines["lib"]["artifacts"]["mod"]["sha256"])

    def test_2_a_producer_alone_reaches_its_consumer_and_a_recorded_pass_stands(self):
        app = self.set_json()["projects"]["app"]["commit"]
        advance(self.lib, "v3 EMISSIVE_PARTICLES")
        dry = self.lander().land({"lib": "HEAD"}, dry=True)  # who breaks: the consumer runs against the would-be set
        self.assertEqual(dry["state"], "dry", self.said)
        self.assertEqual(dry["reached"]["app"]["why"], ["uses lib"])
        self.assertTrue(any(s.startswith("reached app") and "checking it" in s for s in self.said), self.said)
        landed = self.c.jobs(command="ci.land", limit=1)[0]  # a dry landing did what it was asked: it is no finding
        landed = self.c.job(landed["job"]).wait(timeout=60)
        self.assertEqual((landed["outcome"], landed["data"]["state"]), ("ok", "dry"), landed.get("summary"))
        self.assertIn("would land; nothing was published", landed["summary"])
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual((result["reached"]["app"]["commit"], result["reached"]["app"]["stands"]), (app, True))
        self.assertTrue(any(s.startswith("reached app") and "its pass stands" in s for s in self.said), self.said)
        self.assertIn(f"reached app at {app[:12]} (uses lib): gate passed",
                      git(self.home, "log", "-1", "--format=%B", "main"))

    def test_3_a_byte_identical_producer_reaches_nobody(self):
        (self.lib / "README.md").write_text("docs only\n", encoding="utf-8")
        git(self.lib, "add", "-A")
        git(self.lib, "commit", "-q", "-m", "docs")
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual((result["state"], result["reached"]), ("landed", {}), self.said)
        self.assertTrue(any("byte-identical" in s for s in self.said), self.said)

    def test_4_a_producer_that_breaks_its_consumer_lands_nothing(self):
        before = (git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main"))
        advance(self.lib, "v5 without the symbol")
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"lib": "HEAD"})
        self.assertIn("would break what it reaches", str(raised.exception))
        self.assertIn("app", str(raised.exception))
        self.assertEqual((git(self.home, "rev-parse", "main"), git(self.lib_remote, "rev-parse", "main")), before)
        git(self.lib, "reset", "-q", "--hard", "HEAD~1")

    def test_5_the_set_gate_refuses_two_builds_of_one_mod_id_and_warns_of_none_declared(self):
        launch = '\n[launch.default]\nmembers = ["app:mod@both", "lib:mod@both"]\n'
        self.consumer("EMISSIVE_PARTICLES", mod_id="app", launch=launch)
        result = self.lander().land({"app": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(self.set_json()["projects"]["app"]["artifacts"]["mod"]["mod_id"], "app")
        self.assertTrue(any("warning:" in s and "lib:mod@both declares no mod id" in s for s in self.said), self.said)
        said = len(self.said)  # a landing that moves neither the launch's project nor its member is not told again
        # It moves no project, and the Set is not a project here: it commits as the Set's home is configured.
        beside = self.lander().land({}, doctor_exempt={"app:tools/recorded.txt": "it records a commit on purpose"})
        self.assertEqual(beside["state"], "landed", self.said)
        self.assertIn("doctor exempt app:tools/recorded.txt", git(self.home, "log", "-1", "--format=%s", "main"))
        self.assertFalse([s for s in self.said[said:] if "warning:" in s], self.said[said:])
        logged = [str(line) for line in self.c.logs(job=self.c.jobs(command="ci.land", limit=1)[0]["job"], limit=200)]
        self.assertTrue(any("lib:mod@both declares no mod id" in text for text in logged), logged)  # the log has it
        before = git(self.home, "rev-parse", "main")
        manifest = (self.lib / "project.toml").read_text(encoding="utf-8")
        (self.lib / "project.toml").write_text(manifest.replace('file = "out/lib-*.jar"',
                                                                'file = "out/lib-*.jar"\nmod_id = "app"'),
                                               encoding="utf-8")
        advance(self.lib, "v6 EMISSIVE_PARTICLES")
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"lib": "HEAD"})
        self.assertIn("two builds of one mod id: app from app:mod@both, lib:mod@both", str(raised.exception))
        self.assertEqual(git(self.home, "rev-parse", "main"), before)

    def test_6_the_set_gate_refuses_a_url_a_public_set_may_not_carry(self):
        from wb_core import setfile
        drive = "Z:" + "\\repos\\lib"  # a drive path, built so no literal one sits in the tree
        for url, why in (("file:///srv/git/lib.git", "file:"), (drive, "local path"),
                         ("/srv/git/lib.git", "local path"), ("http://example.org/lib.git", "not encrypted"),
                         ("https://user:secret@example.org/lib.git", "credentials"),
                         ("https://token@example.org/lib.git", "credentials"),
                         ("https://127.0.0.1/lib.git", "private"), ("https://buildbox/lib.git", "private"),
                         ("ssh://me@example.org/lib.git", "credentials")):
            self.assertIn(why, setfile.url_problem(url) or "", url)
        scp = "git" + "@example.org:org/lib.git"  # git's scp-like address, not anyone's mail
        for url in ("https://github.com/org/lib.git", scp, "ssh://git@example.org/lib.git"):
            self.assertIsNone(setfile.url_problem(url), url)
        self.assertEqual(setfile.private_urls({"projects": {"lib": {"url": "https://a:b@example.org/x"}}}),
                         ["projects.lib.url: credentials in the URL; a public set names none"])  # never the URL
        before = git(self.home, "rev-parse", "main")
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({}, urls={"lib": "http://example.org/lib.git"})
        self.assertIn("not encrypted", str(raised.exception))
        self.assertEqual(git(self.home, "rev-parse", "main"), before)

    def test_7_a_landing_says_which_host_checks_its_commit_never_passed(self):
        git(self.lib, "reset", "-q", "--hard", "HEAD~1")  # back to its line: the commit test 5 could not land
        manifest = (self.lib / "project.toml").read_text(encoding="utf-8")
        step = 'steps = [["{python}", "-c", "pass"]]\n'  # slow is for the whole tree; keyed is for one file of it
        (self.lib / "project.toml").write_text(manifest + f'\n[checks.slow]\non = "host"\n{step}\n[checks.keyed]\n'
                                               f'on = "host"\n{step}inputs = ["README.md"]\n', encoding="utf-8")
        commit = advance(self.lib, "v7 EMISSIVE_PARTICLES")
        lander = self.lander()
        self.assertEqual(lander.land({"lib": "HEAD"})["state"], "landed", self.said)  # said, and nothing is refused
        note = [s for s in self.said if s.startswith("note: ")]
        self.assertEqual(note, [f"note: lib {commit[:12]} has no pass for slow: a host check outside the gate "
                                "list is not waited for (wb check slow)"])
        # keyed is not named: its pass may stand from another tree, which the records by tree do not say. app has none.

        class Passed:  # the same commit once its host check has a pass: nothing is said
            def submit(self, command, params):
                return self

            def wait(self, _):
                return {"data": {"passed": ["build", "slow"]}}
        self.said.clear()
        lander.client = Passed()
        lander._unrun("lib", commit)
        self.assertEqual(self.said, [])

        class Broken:  # the note is only a note: a status that cannot be asked stops no landing
            def submit(self, command, params):
                raise OSError("the daemon went away")
        lander.client = Broken()
        lander._unrun("lib", commit)
        self.assertEqual(self.said, ["note: lib's host checks could not be asked after (the daemon went away); the "
                                     "landing goes on"])

    def test_8_the_set_gate_knows_a_member_with_no_metadata_file_by_its_mod_class(self):
        launch = '\n[launch.default]\nmembers = ["app:mod@both", "lib:mod@both"]\n'
        (self.app / "project.toml").write_text(CONSUMER.format(mod_id="", launch=launch), encoding="utf-8")
        # app's build is a real JAR now: one class annotated @Mod(modid = "twin"), no mcmod.info, no declared mod_id.
        (self.app / "check.py").write_text(CONSUMER_CHECK + textwrap.dedent(f"""
            import zipfile
            with zipfile.ZipFile(out / "app-1.jar", "w") as archive:
                archive.writestr("m/Main.class", bytes.fromhex("{mod_class("twin").hex()}"))
            """), encoding="utf-8")
        git(self.app, "add", "-A")
        git(self.app, "commit", "-q", "-m", "a JAR that says what it is in its classes")
        self.assertEqual(self.lander().land({"app": "HEAD"})["state"], "landed", self.said)
        warned = [s for s in self.said if "declares no mod id" in s]
        self.assertTrue(warned and all("member lib:mod@both" in s for s in warned), self.said)  # never app:mod
        before = git(self.home, "rev-parse", "main")
        manifest = (self.lib / "project.toml").read_text(encoding="utf-8")
        (self.lib / "project.toml").write_text(manifest.replace('file = "out/lib-*.jar"',
                                                                'file = "out/lib-*.jar"\nmod_id = "twin"'),
                                               encoding="utf-8")
        advance(self.lib, "v8 EMISSIVE_PARTICLES")
        with self.assertRaises(WorkspaceError) as raised:  # so a second build of that id is seen
            self.lander().land({"lib": "HEAD"})
        self.assertIn("two builds of one mod id: twin from app:mod@both, lib:mod@both", str(raised.exception))
        self.assertEqual(git(self.home, "rev-parse", "main"), before)



NATIVE = ('\n[checks.native]\non = "host"\nsteps = [["{python}", "-c", "import pathlib, sys; '
          "sys.exit(1 if pathlib.Path('src.txt').read_text().startswith('broken') else 0)\"]]\n")


class HostGate(unittest.TestCase):
    """A gate that lists a host check, with a host runner beside the daemon: a landing runs the host half on the host
    and needs it as it needs the container half, before the lock and again under it; the push gate, ci.gate and
    ci.status need it too; and a project the machine does not trust is refused with that reason."""

    @classmethod
    def setUpClass(cls):
        from wb_core.hostclient import HostClient
        from wb_host.runner import HostServer, Runner
        root = Path(tempfile.mkdtemp(prefix="wb-host-gate-"))
        cls.root = root
        cls.lib, cls.lib_remote = project(root, "lib")
        cls.app, cls.app_remote = project(root, "app")
        for repo, name in ((cls.lib, "lib"), (cls.app, "app")):
            manifest = MANIFEST.format(name=name).replace('gate = ["build"]', 'gate = ["build", "native"]')
            (repo / "project.toml").write_text(manifest + NATIVE, encoding="utf-8")
            git(repo, "commit", "-q", "-am", "a host check in the gate")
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
        config = f"""
            [workspace]
            set = '{cls.home}'

            [lab]
            trusted = ['lib']

            [runner]
            lab_home = '{root / "lab"}'
            lease_file = '{root / "lab" / "lease" / "gpu.lock"}'
            coordination_dir = '{root / "lab" / "coordination"}'

            [modules.ci]

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""

            [modules.ci.projects.app]
            repo = '{cls.app}'
            jdk = ""
            """
        # Only to resolve the runner's settings as the daemon does: the same out root, a state of its own.
        probe = Daemon(config, root=root, state=root / "probe-state", paths_out=True)
        cls.runner = Runner(probe.settings, probe.modules)
        probe.hub.close()
        cls.server = HostServer(cls.runner, "host-token-for-tests", 0)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.d = Daemon(config, files={"core/host.toml": "enabled = true\n"}, root=root, paths_out=True,
                       host_client=HostClient(url, "host-token-for-tests")).start()
        cls.c = cls.d.client
        cls.said = []

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()
        cls.server.shutdown()

    def lander(self):
        self.said.clear()
        return Lander(Workspace(self.d.config), self.c, say=self.said.append)

    def set_json(self):
        return json.loads(git(self.home, "show", "main:set.json"))

    def line(self, commit):
        return f"refs/heads/feat/x {commit} refs/heads/feat/x {'0' * 40}"

    def unpassed(self, commit):
        """What set.land asks under the lock: the gate checks of lib's commit with no pass record under the key the
        head set gives them."""
        from wb_ci import land
        from wb_core.module import Context
        config = {"projects": {"lib": {"repo": str(self.lib), "jdk": ""}}, "store": str(self.store),
                  "records": str(self.root / "out" / "ci" / "records")}
        ctx = Context({"job": "asked", "command": "set.land", "module": "ci", "machine": "container",
                       "work": str(self.root / "asked" / "work"), "out": str(self.root / "asked" / "out"),
                       "module_config": config}, lambda *a, **k: None)
        return land._unpassed(ctx, "lib", commit, self.set_json())[1]

    def test_1_a_landing_runs_the_host_half_of_the_gate_and_both_passes_are_in_the_store(self):
        from wb_core import passes
        commit = git(self.lib, "rev-parse", "HEAD")
        tree = git(self.lib, "rev-parse", "HEAD^{tree}")
        self.assertEqual(self.lander().land({"lib": "HEAD"})["state"], "landed", self.said)
        self.assertEqual(self.set_json()["projects"]["lib"]["commit"], commit)
        self.assertEqual([s for s in self.said if s.startswith("note: ")], [])  # nothing was landed without
        records = {p.name.split(".")[0]: json.loads(p.read_text(encoding="utf-8"))
                   for p in (self.store / "passes" / "lib" / tree).glob("*.json")}
        self.assertEqual(sorted(records), ["build", "native"])
        self.assertEqual(records["native"]["runner"], "host")
        self.assertEqual(records["native"]["key"], passes.key("native", tree, records["native"]["identity"]))
        self.assertEqual(sorted(passes.read_gate(self.store, "lib", tree)["checks"]), ["build", "native"])
        workspace = Workspace(self.d.config)
        verdict = workspace.gate(workspace.projects()["lib"], [self.line(commit)])
        self.assertEqual((verdict["refused"], verdict["notes"]), ([], []))

    def test_2_a_failing_host_check_lands_nothing(self):
        before = self.set_json()
        advance(self.lib, "broken v2")
        with self.assertRaisesRegex(WorkspaceError, "did not pass its gate checks"):
            self.lander().land({"lib": "HEAD"})
        self.assertEqual(self.set_json(), before)
        git(self.lib, "reset", "-q", "--hard", "HEAD~1")

    def test_3_the_container_half_alone_is_refused_by_everything_that_reads_the_gate(self):
        before = self.set_json()
        commit = advance(self.lib, "v3")
        lander = self.lander()
        # A client that runs only the container half, as one from before a gate could list a host check would.
        lander._submit_gate = lambda name, at, candidate: [self.c.submit("ci.run", {
            "project": name, "commit": at, **({"set": candidate} if candidate else {})})]
        with self.assertRaisesRegex(WorkspaceError, "lib .* has not passed native: wb check in lib at that commit"):
            lander.land({"lib": "HEAD"})                               # set.land, composing the landing
        self.assertEqual(self.set_json(), before)
        self.assertEqual(self.unpassed(commit), ["native"])            # ... and what it asks again under the lock
        status = self.c.submit("ci.status", {"project": "lib", "commit": commit}).wait(None)
        self.assertEqual((status["outcome"], status["data"]["passed"], status["data"]["missing"]),
                         ("finding", ["build"], ["native"]))
        gated = self.c.submit("ci.gate", {"project": "lib", "refs": [self.line(commit)]}).wait(None)
        self.assertEqual(gated["outcome"], "finding", gated)
        workspace = Workspace(self.d.config)
        verdict = workspace.gate(workspace.projects()["lib"], [self.line(commit)])  # the push hook
        self.assertEqual(len(verdict["refused"]), 1, verdict)
        self.assertIn("native", verdict["refused"][0]["reason"])
        # The whole landing then runs what is missing, and the same commit lands.
        self.assertEqual(self.lander().land({"lib": "HEAD"})["state"], "landed", self.said)
        verdict = workspace.gate(workspace.projects()["lib"], [self.line(commit)])
        self.assertEqual(verdict["refused"], [])
        self.assertEqual(self.unpassed(commit), [])

    def test_4_a_project_the_machine_does_not_trust_is_refused_with_that_reason(self):
        before = self.set_json()
        with self.assertRaisesRegex(WorkspaceError, r"app is not in \[lab\] trusted"):
            self.lander().land({"app": "HEAD"})
        self.assertEqual(self.set_json(), before)

    def test_5_a_reached_consumers_host_check_is_run_with_its_gate(self):
        lander = self.lander()
        submitted = []

        class Job:
            id = "j_fake"

            def __init__(self, command):
                self.command = command

            def wait(self, _):
                return {"outcome": "ok" if self.command == "ci.run" else "finding", "summary": "native failed"}

        class Client:
            def submit(self, command, params):
                submitted.append((command, params))
                return Job(command)
        lander.client = Client()
        commit = git(self.lib, "rev-parse", "HEAD")
        with self.assertRaisesRegex(WorkspaceError, "would break what it reaches.*native failed"):
            lander._check_reached({"lib": {"commit": commit, "why": ["uses"]}}, "c1")
        self.assertEqual(submitted, [("ci.run", {"project": "lib", "commit": commit, "set": "c1"}),
                                     ("ci.host-run", {"project": "lib", "commit": commit, "checks": ["native"],
                                                      "set": "c1"})])


class StoreCopy(unittest.TestCase):
    """The store copy a landing makes: the artifacts [modules.release.landing] lists of each moved line, copied by
    release.land-copy into a fake bucket after the branches move; a refused copy leaves the landing as it is and is
    run again by the next wb land; a dry landing copies nothing."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modules" / "release" / "tests"))
        import fake_channels as fakes
        cls.bucket = fakes.Bucket("fakeaccesskeyid0000", "fake-secret-access-key", "orthrus-maven")
        cls.public = fakes.Public(cls.bucket)
        cls.servers = [fakes.serve(cls.bucket), fakes.serve(cls.public)]
        root = Path(tempfile.mkdtemp(prefix="wb-land-copy-"))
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
        secrets = root / "secrets"
        secrets.mkdir()
        (secrets / "key_id").write_text("fakeaccesskeyid0000", encoding="ascii")
        (secrets / "secret").write_text("fake-secret-access-key", encoding="ascii")
        out = root / "out"
        cls.store = out / "store"
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [secrets.copy_key_id]
            host = '{(secrets / "key_id").as_posix()}'
            [secrets.copy_secret]
            host = '{(secrets / "secret").as_posix()}'

            [modules.ci]

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""

            [modules.release]
            store = '{cls.store.as_posix()}'
            timeout = "30s"
            landing = {{ channel = "store", artifacts = {{ lib = ["mod"] }} }}

            [modules.release.channels.store]
            kind = "store"
            base_url = "{cls.bucket.url}"
            bucket = "orthrus-maven"
            public_url = "{cls.public.url}"
            project = "store"
            secret = "copy_secret"
            key_id_secret = "copy_key_id"
            """, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.said = []

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()
        for server in cls.servers:
            server.shutdown()
            server.server_close()

    def lander(self):
        self.said.clear()
        return Lander(Workspace(self.d.config), self.c, say=self.said.append)

    @staticmethod
    def key(text: str) -> str:
        """The bucket key of the lib-1.jar a build of src.txt = text makes (the build copies src.txt into it)."""
        return f"store/files/{hashlib.sha256(text.encode()).hexdigest()}/lib-1.jar"

    def test_1_a_landing_copies_its_listed_files_after_its_branches_move(self):
        commit = advance(self.lib, "c1")
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(git(self.lib_remote, "rev-parse", "main"), commit)
        self.assertEqual(result["copy"]["state"], "done", self.said)
        self.assertEqual(self.bucket.objects[self.key("c1")]["body"], b"c1")
        record = landings.read(self.store, result["landing"])
        self.assertEqual((record["copy"]["state"], record["copy"]["tries"]), ("done", 1))
        self.assertTrue(any(line.startswith("store copy: copied landing") for line in self.said), self.said)

    def test_2_a_refused_copy_leaves_the_landing_and_the_next_landing_runs_it_again(self):
        self.bucket.put(self.key("c2"), b"not these bytes")
        commit = advance(self.lib, "c2")
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(git(self.lib_remote, "rev-parse", "main"), commit, "the landing stands")
        self.assertEqual(result["copy"]["state"], "failed", self.said)
        self.assertTrue(any("next wb land runs the copy again" in line for line in self.said), self.said)
        self.assertEqual(landings.read(self.store, result["landing"])["copy"]["state"], "failed")

        del self.bucket.objects[self.key("c2")]  # whoever wrote those bytes takes them away
        again = self.lander().land({"lib": "HEAD"})
        self.assertEqual(again["state"], "unchanged")
        record = landings.read(self.store, result["landing"])
        self.assertEqual((record["copy"]["state"], record["copy"]["tries"]), ("done", 2), self.said)
        self.assertEqual(self.bucket.objects[self.key("c2")]["body"], b"c2")
        self.assertFalse(landings.copies_due(self.store))

    def test_3_a_dry_landing_copies_nothing(self):
        advance(self.lib, "c3")
        writes = len(self.bucket.sent("PUT"))
        result = self.lander().land({"lib": "HEAD"}, dry=True)
        self.assertEqual(result["state"], "dry", self.said)
        self.assertNotIn("copy", result)
        self.assertEqual(len(self.bucket.sent("PUT")), writes)
        self.assertNotIn(self.key("c3"), self.bucket.objects)


class Recording:
    """A client that names each command submitted through it, and otherwise is the client it wraps."""

    def __init__(self, client):
        self.client, self.submitted = client, []

    def submit(self, command, params=None, **kwargs):
        self.submitted.append(command)
        return self.client.submit(command, params, **kwargs)

    def __getattr__(self, name):
        return getattr(self.client, name)


def new_root(repo: Path, tree: str, message: str, parent: str | None = None) -> str:
    """A commit of ``tree`` on a new history (no parent, or ``parent``), as a squash onto a new root makes it."""
    return git(repo, "commit-tree", tree, "-m", message, *(["-p", parent] if parent else []))


PLATFORM_BUILD = """import json, os, pathlib, re
# A JAR whose manifest names the platform (as Quadrature's Quadrature-Platform did): its bytes depend on the set.
found = re.search(r"-Dorg.gradle.project.set.dir=(\\S+)", os.environ.get("GRADLE_OPTS", ""))
platform = json.loads((pathlib.Path(found.group(1)) / "set.json").read_text())["platform"] if found else {}
logic = platform.get("logic", "")
out = pathlib.Path("out")
out.mkdir(exist_ok=True)
(out / "plat-1.jar").write_text(pathlib.Path("src.txt").read_text() + " platform " + logic)
"""


class SetDependentBuild(unittest.TestCase):
    """A tree whose bytes depend on the set (as Quadrature's mod JAR did while its manifest named the platform): built
    under the head first, then landed with a change to the Set's files that moves platform.logic, its check run again
    against the would-be set gives other bytes. The Store's index keeps both builds, each under its set identity, and
    the landing carries the bytes of the set it lands in, which the pass record under that set names."""

    @classmethod
    def setUpClass(cls):
        from wb_core import setfile
        root = Path(tempfile.mkdtemp(prefix="wb-set-dependent-"))
        cls.root = root
        cls.plat, _ = project(root, "plat")
        (cls.plat / "build.py").write_text(PLATFORM_BUILD, encoding="utf-8")
        (cls.plat / "project.toml").write_text(MANIFEST.format(name="plat").split("[checks.build]")[0]
                                               + '[checks.build]\nsteps = [["{python}", "build.py"]]\n',
                                               encoding="utf-8")
        git(cls.plat, "add", "-A")
        git(cls.plat, "commit", "-q", "-m", "a build that names the platform")
        cls.home = root / "set.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(cls.home))
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        cls.seed_doc = {**EMPTY_SET, "platform": {"java": 26, "gradle": {"version": "9.8.1"}}}
        (seed / "set.json").write_text(setfile.dump(cls.seed_doc), encoding="utf-8")
        (seed / "project.toml").write_text('schema = 1\ngate = ["schema"]\n\n[project]\nname = "set"\n\n'
                                           '[checks.schema]\nsteps = [["{python}", "-c", "pass"]]\n', encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", str(cls.home), "main")
        cls.set_checkout = root / "data" / "Set"
        git(root, "clone", "-q", str(cls.home), str(cls.set_checkout))
        git(cls.set_checkout, "config", "user.name", "t")
        git(cls.set_checkout, "config", "user.email", "t@example.invalid")
        out = root / "out"
        cls.store = out / "store"
        binary = cls.store / "gradle" / "9.8.1" / "gradle-9.8.1" / "bin" / "gradle"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text('#!/bin/sh\necho gradle "$@"\n', encoding="utf-8")
        binary.chmod(0o755)
        cls.head = git(cls.home, "rev-parse", "main")
        setfile.export(out / "sets", cls.head, git(cls.home, "show", "main:set.json") + "\n")
        terms = root / "terms.txt"
        terms.write_text("forbiddenword\n", encoding="utf-8")
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [modules.ci]
            tool_env = {{ ORTHRUS_SCRUB_TERMS_FILE = '{terms.as_posix()}' }}

            [modules.ci.projects.plat]
            repo = '{cls.plat}'
            jdk = ""

            [modules.ci.projects.set]
            repo = '{cls.set_checkout}'
            jdk = ""
            """, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.said = []

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def test_1_a_tree_built_under_two_sets_lands_the_bytes_of_the_set_it_lands_in(self):
        from wb_core import artifacts, passes
        commit = git(self.plat, "rev-parse", "HEAD")
        tree = git(self.plat, "rev-parse", "HEAD^{tree}")
        # Built under the head first.
        first = self.c.submit("ci.run", {"project": "plat", "commit": commit, "set": self.head}).result(timeout=300)
        self.assertEqual(first.outcome, "ok", first.summary)
        before = first.data["stored"]["plat-1.jar"]["sha256"]
        self.assertEqual(before, hashlib.sha256(b"v1 platform ").hexdigest())
        # The landing moves the Set's build logic, so the check runs again against the would-be set.
        (self.set_checkout / "build-logic").mkdir()
        (self.set_checkout / "build-logic" / "README.md").write_text("set.base\n", encoding="utf-8")
        git(self.set_checkout, "add", "-A")
        git(self.set_checkout, "commit", "-q", "-m", "build-logic")
        logic = git(self.set_checkout, "rev-parse", "HEAD:build-logic")
        result = Lander(Workspace(self.d.config), self.c, say=self.said.append).land({"set": "HEAD", "plat": commit})
        self.assertEqual(result["state"], "landed", self.said)
        landed = json.loads(git(self.home, "show", "main:set.json"))
        self.assertEqual(landed["platform"]["logic"], logic)
        after = hashlib.sha256(f"v1 platform {logic}".encode()).hexdigest()
        line = landed["projects"]["plat"]
        self.assertEqual((line["commit"], line["artifacts"]["mod"]["sha256"]), (commit, after))
        # The pass record under the landed set names those bytes; the one under the head the first build's.
        records = {}
        for path in (self.store / "passes" / "plat" / tree).glob("build.*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            records[record["identity"]] = record["artifacts"]["plat-1.jar"]["sha256"]
        self.assertEqual(sorted(records.values()), sorted([before, after]))
        identity_before = first.data["identity"]
        identity_after = next(i for i, digest in records.items() if digest == after)
        self.assertEqual(records[identity_before], before)
        # The index loses nothing: the first build stays first, each build is found under its identity (and under a
        # set revision it was seen under), and two sets' builds are no disagreement.
        index = artifacts.find(self.store, "plat", tree)
        self.assertEqual(index["artifacts"]["plat-1.jar"]["sha256"], before)
        self.assertNotIn("disagreements", index)
        self.assertEqual(set(index["builds"]), {identity_before, identity_after})
        self.assertIn(self.head, index["builds"][identity_before]["sets"])
        self.assertEqual(artifacts.find(self.store, "plat", tree, identity_after)["artifacts"]["plat-1.jar"]["sha256"],
                         after)
        self.assertEqual(artifacts.find(self.store, "plat", tree, revision=self.head)["artifacts"]["plat-1.jar"]
                         ["sha256"], before)
        for digest in (before, after):
            self.assertEqual(artifacts.path_of(self.store, digest, "plat-1.jar").name, "plat-1.jar")
        self.assertTrue(passes.read_gate(self.store, "plat", tree))

    def test_2_a_cold_rebuild_runs_under_the_set_the_first_build_ran_under(self):
        from wb_core import artifacts
        tree = git(self.plat, "rev-parse", "HEAD^{tree}")
        verified = self.c.submit("store.verify", {"project": "plat", "again": True}).result(timeout=600)
        self.assertEqual(verified.outcome, "ok", verified.summary)
        index = artifacts.find(self.store, "plat", tree)
        verdict = index["verified"]
        self.assertTrue(verdict["reproduced"], verdict)
        self.assertEqual(verdict["set"], self.head)  # not the head the landing left, whose bytes are other
        self.assertEqual(index["builds"][verdict["identity"]]["verified"], verdict)


class Reroot(unittest.TestCase):
    """wb land --reroot: four projects whose histories were replaced by new roots holding the same trees land in one
    Set commit that changes their commit fields alone, with no check submitted and no pass record written; a commit
    whose tree differs, one that descends from the line and one whose branch was not moved first are refused before
    anything is submitted, and set.land refuses a differing tree itself; a dry re-root publishes nothing, and one
    stopped after the Set moved is finished by the next wb land; commits rewritten above a root the old line shares,
    with the line's tree, are accepted and change only the commit field."""

    NAMES = ("cubature", "orthlib", "quadrature", "riven")

    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-reroot-"))
        cls.repos = {name: project(root, name) for name in cls.NAMES}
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
        projects = "".join(f"""
            [modules.ci.projects.{name}]
            repo = '{cls.repos[name][0]}'
            jdk = ""
            """ for name in cls.NAMES)
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [modules.ci]
            """ + projects, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.said = []
        landed = Lander(Workspace(cls.d.config), cls.c, say=cls.said.append).land({n: "HEAD" for n in cls.NAMES})
        assert landed["state"] == "landed", cls.said

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def lander(self):
        self.said.clear()
        self.client = Recording(self.c)
        return Lander(Workspace(self.d.config), self.client, say=self.said.append)

    def set_json(self):
        return json.loads(git(self.home, "show", "main:set.json"))

    def passes(self) -> list[str]:
        return sorted(str(p.relative_to(self.store)) for p in (self.store / "passes").rglob("*.json"))

    def roots(self) -> dict[str, str]:
        """A new root per project with the tree its line names, OrthLib's as two commits (a release root of another
        tree, then the landed tree on it); each remote's main is moved to it, as the owner's swap on the forge."""
        lines, made = self.set_json()["projects"], {}
        for name in self.NAMES:
            repo, remote = self.repos[name]
            tree = git(repo, "rev-parse", f"{lines[name]['commit']}^{{tree}}")
            if name == "orthlib":
                (repo / "release.txt").write_text("0.5.0", encoding="utf-8")
                git(repo, "add", "release.txt")
                release = git(repo, "write-tree")
                git(repo, "rm", "-q", "--cached", "release.txt")
                (repo / "release.txt").unlink()
                made[name] = new_root(repo, tree, "OrthLib", new_root(repo, release, "OrthLib 0.5.0"))
            else:
                made[name] = new_root(repo, tree, name)
            git(repo, "push", "-q", "--force", "origin", f"{made[name]}:refs/heads/main")
        return made

    def test_1_a_commit_a_reroot_may_not_land_is_refused_before_anything_is_submitted(self):
        repo, remote = self.repos["riven"]
        line = self.set_json()["projects"]["riven"]
        before = git(self.home, "rev-parse", "main")
        other = git(repo, "commit-tree", git(repo, "hash-object", "-w", "-t", "tree", "/dev/null"), "-m", "empty")
        on_line = git(repo, "commit-tree", f"{line['commit']}^{{tree}}", "-p", line["commit"], "-m", "same tree")
        cases = {other: "the trees must be equal", on_line: "descends from its line"}
        for commit, said in cases.items():
            lander = self.lander()
            with self.assertRaises(WorkspaceError) as raised:
                lander.land({"riven": commit}, reroot=True)
            self.assertIn(said, str(raised.exception))
            self.assertEqual(self.client.submitted, [])
        root = new_root(repo, git(repo, "rev-parse", f"{line['commit']}^{{tree}}"), "riven")  # remote not swapped
        lander = self.lander()
        with self.assertRaises(WorkspaceError) as raised:
            lander.land({"riven": root}, reroot=True)
        self.assertIn("a re-root never forces a branch", str(raised.exception))
        with self.assertRaises(WorkspaceError) as raised:
            self.lander().land({"riven": root}, reroot=True, tag="v1")
        self.assertIn("drop --tag", str(raised.exception))
        self.assertEqual(self.client.submitted, [])
        # set.land judges the trees itself, whatever submits it.
        envelope = self.c.submit("set.land", {"landing": "lrerootrefused", "base": before, "reroot": True,
                                              "projects": {"riven": {"commit": other, "branch": "main"}}},
                                 verb="land").wait(None)
        self.assertNotEqual(envelope.get("outcome"), "ok")
        self.assertIn("the trees must be equal", str(envelope.get("summary")))
        self.assertEqual(git(self.home, "rev-parse", "main"), before)
        self.assertEqual(git(remote, "rev-parse", "main"), line["commit"])

    def test_2_four_projects_reroot_in_one_set_commit_that_changes_only_their_commits(self):
        made = self.roots()
        before, lines, passes = git(self.home, "rev-parse", "main"), self.set_json()["projects"], self.passes()
        dry = self.lander().land(made, reroot=True, dry=True)
        self.assertEqual(dry["state"], "dry", self.said)
        self.assertEqual(git(self.home, "rev-parse", "main"), before)  # a dry re-root publishes nothing
        self.assertIsNone(landings.read(self.store, dry["landing"]))  # a dry set.land writes no record
        lander = self.lander()
        result = lander.land(made, reroot=True)
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(self.client.submitted, ["set.land"])  # no ci.run, ci.host-run, ci.status or set.reach
        self.assertEqual(self.passes(), passes)  # no pass record was asked for or written
        head = git(self.home, "rev-parse", "main")
        self.assertEqual(git(self.home, "rev-parse", f"{head}^"), before)  # one Set commit on the head
        after = self.set_json()["projects"]
        self.assertEqual(sorted(after), sorted(lines))
        for name in self.NAMES:
            self.assertEqual(after[name]["commit"], made[name])
            self.assertEqual({k: v for k, v in after[name].items() if k != "commit"},
                             {k: v for k, v in lines[name].items() if k != "commit"})  # artifacts, sha256s, branch
            self.assertEqual(git(self.repos[name][1], "rev-parse", "main"), made[name])
            self.assertFalse([r for r in git(self.repos[name][1], "for-each-ref", "--format=%(refname)").split()
                              if r.startswith("refs/landed/")])
        message = git(self.home, "log", "-1", "--format=%B", "main")
        self.assertTrue(message.startswith("Re-root cubature "), message)
        self.assertIn("no check ran and every artifact stands", message)
        record = landings.read(self.store, result["landing"])
        self.assertEqual((record["state"], record.get("reroot")), ("landed", True))
        self.assertEqual(self.lander().land(made, reroot=True)["state"], "unchanged")

    def test_3_a_reroot_stopped_after_the_set_moved_is_finished_by_the_next_landing(self):
        repo, remote = self.repos["quadrature"]
        line = self.set_json()["projects"]["quadrature"]
        root = new_root(repo, git(repo, "rev-parse", f"{line['commit']}^{{tree}}"), "quadrature again")
        git(repo, "push", "-q", "--force", "origin", f"{root}:refs/heads/main")
        result = self.lander().land({"quadrature": root}, reroot=True, deadline=5, stop_after="set")
        self.assertEqual(result["state"], "set-pushed", self.said)
        self.assertEqual(self.set_json()["projects"]["quadrature"]["commit"], root)
        self.wait_ended(result["landing"])
        lander = self.lander()
        done = lander.reconcile()
        self.assertIn(f"{result['landing']} finished", done)
        self.assertEqual(landings.read(self.store, result["landing"])["state"], "landed")
        self.assertEqual(self.client.submitted, [])  # finishing runs no check either

    def test_4_a_rewrite_above_a_shared_root_lands_but_a_descendant_of_the_line_does_not(self):
        repo, remote = self.repos["riven"]
        root = self.set_json()["projects"]["riven"]["commit"]  # a parentless root since test 2
        git(repo, "checkout", "-q", "-B", "work", root)
        (repo / "src.txt").write_text("v2", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "v2")
        child = git(repo, "rev-parse", "HEAD")
        git(repo, "push", "-q", "origin", f"{child}:refs/heads/main")
        self.assertEqual(self.lander().land({"riven": child})["state"], "landed", self.said)
        line = self.set_json()["projects"]["riven"]
        self.assertEqual(line["commit"], child)
        # The same tree, rewritten above the root the line's history shares (as an author or committer rewrite makes it).
        rewritten = new_root(repo, f"{child}^{{tree}}", "v2, rewritten", root)
        self.assertEqual(git(repo, "merge-base", child, rewritten), root)
        self.assertNotEqual(rewritten, child)
        git(repo, "push", "-q", "--force", "origin", f"{rewritten}:refs/heads/main")
        on_line = new_root(repo, f"{child}^{{tree}}", "on the line", child)
        lander = self.lander()
        with self.assertRaises(WorkspaceError) as raised:
            lander.land({"riven": on_line}, reroot=True)
        self.assertIn("descends from its line", str(raised.exception))
        self.assertEqual(self.client.submitted, [])
        before, lines, passes = git(self.home, "rev-parse", "main"), self.set_json()["projects"], self.passes()
        lander = self.lander()
        result = lander.land({"riven": rewritten}, reroot=True)
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(self.client.submitted, ["set.land"])
        self.assertEqual(self.passes(), passes)
        self.assertEqual(git(self.home, "rev-parse", "main^"), before)
        after = self.set_json()["projects"]
        self.assertEqual(after["riven"]["commit"], rewritten)
        for name in self.NAMES:  # only riven's commit field changed; every artifact and its sha256 stand
            self.assertEqual({k: v for k, v in after[name].items() if k != "commit"},
                             {k: v for k, v in lines[name].items() if k != "commit"})
            if name != "riven":
                self.assertEqual(after[name]["commit"], lines[name]["commit"])
        self.assertEqual(git(remote, "rev-parse", "main"), rewritten)
        # set.land itself accepts the rewritten commit and refuses a descendant of the line.
        head = git(self.home, "rev-parse", "main")
        envelope = self.c.submit("set.land", {"landing": "lrerootdescends", "base": head, "reroot": True,
                                              "projects": {"riven": {"commit": new_root(repo, f"{rewritten}^{{tree}}",
                                                                                         "child", rewritten),
                                                                     "branch": "main"}}}, verb="land").wait(None)
        self.assertNotEqual(envelope.get("outcome"), "ok")
        self.assertIn("descends from its line", str(envelope.get("summary")))
        self.assertEqual(git(self.home, "rev-parse", "main"), head)

    def wait_ended(self, landing: str, timeout: float = 60):
        record = landings.read(self.store, landing)
        end = time.time() + timeout
        while time.time() < end:
            if self.c.job(record["job"]).refresh().state in ("settled", "cancelled", "interrupted"):
                return
            time.sleep(0.3)
        self.fail(f"{record['job']} did not settle")


class PublicSet(unittest.TestCase):
    """The public Set: after each landing that moves what it carries, its repository takes exactly one commit on the
    previous one, whose set.json carries the listed lines alone (with the url and reasons it gives them), no holds and
    no doctor.exempt entry of another project, with every artifact's SHA-256 as the Set has it; its own files stay its
    own; a private name appears nowhere in its tree or history; a move of a line it does not carry makes no commit;
    a commit holding a forbidden word is refused, the landing standing and the step run again by the next landing."""

    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-public-"))
        cls.root = root
        cls.pub, cls.pub_remote = project(root, "pub")
        cls.lab, _ = project(root, "secretlab")
        cls.home = root / "set.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(cls.home))
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "set.json").write_text(json.dumps(EMPTY_SET, indent=1) + "\n", encoding="utf-8")
        (seed / "tools").mkdir()
        (seed / "tools" / "checkout.py").write_text("every line\n", encoding="utf-8")
        (seed / "README.md").write_text("The Set\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", str(cls.home), "main")
        cls.public = root / "public.git"  # seeded as the owner prepares it: its own checkout.py, no lines yet
        git(root, "init", "-q", "--bare", "-b", "main", str(cls.public))
        git(cls.public, "config", "user.name", "Org")
        git(cls.public, "config", "user.email", "org@example.org")
        first = root / "first"
        git(root, "clone", "-q", str(cls.public), str(first))
        (first / "tools").mkdir()
        (first / "tools" / "checkout.py").write_text("lines with a url only\n", encoding="utf-8")
        (first / "set.json").write_text(json.dumps({"schema": 1, "projects": {}}, indent=1) + "\n", encoding="utf-8")
        git(first, "add", "-A")
        git(first, "commit", "-q", "-m", "The Set: public lines")
        git(first, "push", "-q", "origin", "main")
        cls.first = git(cls.public, "rev-parse", "main")
        out = root / "out"
        cls.store = out / "store"
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [workspace.public]
            repo = '{cls.public}'
            lines = ['pub']
            urls = {{ pub = 'https://example.org/pub.git' }}
            reasons = {{ 'pub:docs/**' = 'recorded evidence, not a live pin' }}
            own = ['tools/checkout.py']
            forbid = ['secretlab']

            [modules.ci]

            [modules.ci.projects.pub]
            repo = '{cls.pub}'
            jdk = ""

            [modules.ci.projects.secretlab]
            repo = '{cls.lab}'
            jdk = ""
            """, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.said = []

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def lander(self):
        self.said.clear()
        return Lander(Workspace(self.d.config), self.c, say=self.said.append)

    def internal(self):
        return json.loads(git(self.home, "show", "main:set.json"))

    def exported(self, rev="main"):
        return json.loads(git(self.public, "show", f"{rev}:set.json"))

    def commits(self):
        return git(self.public, "rev-list", "main").splitlines()

    def assert_nothing_private(self):
        every = git(self.public, "rev-list", "--all").splitlines()
        for commit in every:
            found = subprocess.run(["git", "grep", "-i", "-l", "secretlab", commit], cwd=self.public,
                                   capture_output=True, text=True)
            self.assertEqual(found.returncode, 1, found.stdout)
        self.assertNotIn("secretlab", git(self.public, "log", "--all", "--format=%an %ae %cn %ce %B").lower())

    def test_1_derive_keeps_the_listed_lines_alone(self):
        from wb import public
        art = {"mod": {"sha256": "a" * 64, "file": "pub-1.jar", "glob": "out/pub-*.jar", "check": "build"}}
        doc = {"schema": 1, "projects": {"pub": {"branch": "main", "commit": "1" * 40, "artifacts": art},
                                         "secretlab": {"branch": "main", "commit": "2" * 40, "artifacts": {}}},
               "third": {"gson": {"module": "g:a:1", "repository": "https://example.org/m", "files": {}},
                         "labtool": {"file": "t.jar", "sha256": "4" * 64, "source": "secretlab's own build"}},
               "platform": {"java": 26}, "future": {"secretlab": 1},
               "holds": {"pub:mod@secretlab": {"commit": "3" * 40, "artifacts": {}, "reason": "r",
                                               "since": "2026-12-01"}},
               "doctor": {"exempt": ["evidence/**",
                                     {"project": "pub", "path": "docs/**", "reason": "secretlab's records"},
                                     {"project": "secretlab", "path": "x/**", "reason": "its own"}]}}
        values = {**public.DEFAULTS, "repo": "x", "lines": ["pub"], "urls": {"pub": "https://example.org/pub.git"},
                  "reasons": {"pub:docs/**": "recorded evidence"}}
        from wb_core import setfile
        with mock.patch.object(setfile, "TOP", setfile.TOP | {"future"}):  # a key the Set gains later
            derived = public.derive(values, json.dumps(doc), {"gson", "cubature"})
        self.assertEqual(list(derived["projects"]), ["pub"])
        self.assertEqual(derived["projects"]["pub"]["artifacts"], art)  # every SHA-256 as the Set has it
        self.assertEqual(derived["projects"]["pub"]["url"], "https://example.org/pub.git")
        self.assertNotIn("holds", derived)
        self.assertEqual(derived["third"], {"gson": doc["third"]["gson"]})  # what no public line uses stays
        self.assertEqual(derived["platform"], doc["platform"])
        self.assertEqual(list(derived), ["schema", "projects", "third", "platform", "doctor"])  # never a new key
        self.assertEqual(derived["doctor"]["exempt"], ["evidence/**", {"project": "pub", "path": "docs/**",
                                                                       "reason": "recorded evidence"}])
        text = public.text_of(derived)
        self.assertNotIn("secretlab", text)
        self.assertNotIn('"holds"', text)
        self.assertEqual(public.problems(values, derived), [])
        self.assertEqual(len(public.problems(values, {**derived, "holds": doc["holds"],
                                                      "projects": doc["projects"]})), 2)
        self.assertEqual(public.problems(values, {**derived, "future": 1}),
                         ["set.json carries future, which a public set does not"])

    def test_1_what_a_line_uses_and_what_a_third_entry_says(self):
        from wb import public
        from wb_core import setfile
        manifest = {"uses": {"orthlib": {}, "codechickenlib": {}},
                    "launch": {"play": {"members": ["pub:mod@both", "fugue@both", "wbdrive@client", "bad"],
                                        "place": {"scalar@both": "+Scalar.jar"},
                                        "runtime": {"kind": "cleanroom", "version": "0.7.7-alpha", "third": "rt"}},
                               "base": {"jvm": {"both": []}}}}
        self.assertEqual(public.used_names(manifest),
                         {"orthlib", "codechickenlib", "pub", "fugue", "wbdrive", "scalar", "rt"})
        third = {"a": {"source": "https://github.com/org/a/tree/886a6f6/mods/drive-agent, rebuilt from that tree"},
                 "b": {"source": "built from http://lab.example.org/b."},
                 "c": {"source": "from file:///srv/c.jar or git@nas:me/c (see above)"},
                 "d": {"source": "rebuilt from https://me:token@example.org/d"}}
        found = setfile.private_urls({"third": third})
        self.assertEqual([item.split(":")[0] for item in found], ["third.b.source", "third.c.source",
                                                                  "third.d.source"])
        self.assertFalse(any("token" in item for item in found))  # never the URL itself

    def test_2_a_landing_appends_one_public_commit_on_the_previous_one(self):
        result = self.lander().land({"pub": "HEAD", "secretlab": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(result["public"]["state"], "done", self.said)
        self.assertEqual(self.commits(), [result["public"]["commit"], self.first])  # one commit, on the seed
        exported, internal = self.exported(), self.internal()
        self.assertEqual(sorted(internal["projects"]), ["pub", "secretlab"])
        self.assertEqual(list(exported["projects"]), ["pub"])
        self.assertEqual(exported["projects"]["pub"]["artifacts"], internal["projects"]["pub"]["artifacts"])
        self.assertEqual(exported["projects"]["pub"]["commit"], internal["projects"]["pub"]["commit"])
        self.assertEqual(git(self.public, "show", "main:tools/checkout.py"), "lines with a url only")  # its own
        self.assertEqual(git(self.public, "show", "main:README.md"), "The Set")  # the Set's
        message = git(self.public, "log", "-1", "--format=%B", "main")
        self.assertTrue(message.startswith("The Set: pub "), message)
        self.assertNotIn(git(self.home, "rev-parse", "main")[:12], message)  # never the Set's own revision
        self.assertEqual(git(self.public, "log", "-1", "--format=%an <%ae>", "main"), "Org <org@example.org>")
        record = landings.read(self.store, result["landing"])
        self.assertEqual(record["public"]["state"], "done")
        self.assert_nothing_private()

    def test_3_a_move_of_a_line_it_does_not_carry_makes_no_commit(self):
        before = self.commits()
        advance(self.lab, "lab v2")
        result = self.lander().land({"secretlab": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(result["public"]["state"], "done")
        self.assertEqual(self.commits(), before)
        advance(self.pub, "pub v2")
        result = self.lander().land({"pub": "HEAD"})
        self.assertEqual(self.commits(), [result["public"]["commit"], *before])  # one more, on the previous one
        self.assertEqual(self.exported()["projects"]["pub"], {**self.internal()["projects"]["pub"],
                                                              "url": "https://example.org/pub.git"})
        self.assert_nothing_private()

    def test_4_a_forbidden_word_is_refused_the_landing_stands_and_the_next_landing_runs_it_again(self):
        before = self.commits()
        result = self.lander().land({}, doctor_exempt={"pub:notes/**": "kept for secretlab"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(result["public"]["state"], "failed", self.said)
        self.assertIn("holds 'secretlab'", result["public"]["summary"])
        self.assertTrue(any("public Set step" in line for line in self.said), self.said)
        self.assertEqual(self.commits(), before)  # refused before its branch moved
        failed = result["landing"]
        self.assertEqual(landings.read(self.store, failed)["public"]["state"], "failed")
        result = self.lander().land({}, doctor_unexempt=["pub:notes/**"])
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(landings.read(self.store, failed)["public"]["state"], "failed")  # tried first, still held
        self.assertEqual(result["public"]["state"], "done")
        self.lander().reconcile()
        self.assertEqual(landings.read(self.store, failed)["public"]["state"], "done")  # nothing left to carry
        self.assert_nothing_private()

    def test_5_wb_mirror_never_carries_the_set_where_a_public_set_is_kept(self):
        from wb.mirror import Mirror
        mirror = self.root / "mirror.git"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(mirror))
        git(self.home, "remote", "add", "github", str(mirror))
        config = self.d.config
        config.values.setdefault("workspace", {})["mirrors"] = ["github"]
        said = []
        carried = Mirror(Workspace(config), "github", say=said.append).carry(["set"])
        self.assertEqual(carried["projects"]["set"]["state"], "refused", said)
        self.assertIn("never mirrored", carried["projects"]["set"]["why"])
        self.assertEqual(git(mirror, "for-each-ref"), "")

    def set_file(self, path: str, text: str | None):
        """Adds (or, with None, removes) a file of the Set's own tree, as a commit on its home's main."""
        work = self.root / "set-work"
        if not work.exists():
            git(self.root, "clone", "-q", str(self.home), str(work))
        git(work, "pull", "-q", "--ff-only", "origin", "main")
        if text is None:
            git(work, "rm", "-q", path)
        else:
            (work / path).parent.mkdir(parents=True, exist_ok=True)
            (work / path).write_text(text, encoding="utf-8")
            git(work, "add", path)
        git(work, "commit", "-q", "-m", f"{path}")
        git(work, "push", "-q", "origin", "HEAD:main")

    def test_6_a_forbidden_word_in_a_path_is_refused_whatever_the_file_holds(self):
        from wb import public
        before = self.commits()
        self.set_file("tools/SecretLab_sync.py", "print('nothing to see')\n")
        try:
            with self.assertRaises(WorkspaceError) as caught:
                public.Public(Workspace(self.d.config), say=self.said.append).run()
            self.assertIn("the path tools/SecretLab_sync.py holds 'secretlab'", str(caught.exception))
            self.assertEqual(self.commits(), before)
        finally:
            self.set_file("tools/SecretLab_sync.py", None)
        self.assertEqual(public.Public(Workspace(self.d.config), say=self.said.append).run(dry=True)["state"],
                         "current")

    def test_7_the_repository_path_may_start_with_a_tilde(self):
        from wb import public
        settings = self.d.config.values["workspace"]["public"]
        saved = settings["repo"]
        settings["repo"] = "~/public.git"
        try:
            with mock.patch.dict("os.environ", {"HOME": str(self.root)}):
                made = public.Public(Workspace(self.d.config), say=self.said.append)
                self.assertEqual(made.repo, self.public)
                self.assertEqual(made.run(dry=True)["state"], "current")
        finally:
            settings["repo"] = saved

    def test_8_a_step_still_owed_is_dropped_once_no_public_set_is_kept(self):
        last = max(landings._every(self.store), key=lambda record: record["id"])
        landings.move(self.store, last["id"], last["state"], public={"state": "failed", "tries": 1, "summary": "x"})
        settings = self.d.config.values["workspace"]["public"]
        saved = settings["repo"]
        settings["repo"] = ""
        try:
            lander = self.lander()
            lander.reconcile()
            self.assertEqual(landings.read(self.store, last["id"])["public"]["state"], "dropped")
            self.assertFalse(any("warning" in line for line in self.said), self.said)
            lander.reconcile()
            self.assertFalse(any("public Set" in line for line in self.said[1:]), self.said)  # never run again
        finally:
            settings["repo"] = saved

    def test_9_reroot_makes_one_parentless_commit_keeps_the_old_tip_and_refuses_a_second(self):
        from wb import cli, public
        def kept():
            return public.Public(Workspace(self.d.config), say=self.said.append)
        def ref(name):
            return git(self.public, "for-each-ref", "--format=%(objectname)", name)
        old, tree = git(self.public, "rev-parse", "main"), git(self.public, "rev-parse", "main^{tree}")
        self.assertGreater(len(self.commits()), 1)
        planned = kept().reroot(dry=True)
        self.assertEqual((planned["state"], git(self.public, "rev-parse", "main"), ref(public.REROOTED)),
                         ("dry", old, ""))
        with mock.patch.object(public.Public, "_judge", side_effect=WorkspaceError("a forbidden word")), \
                self.assertRaises(WorkspaceError):
            kept().reroot()
        self.assertEqual((git(self.public, "rev-parse", "main"), ref(public.REROOTED)), (old, ""))
        self.d.config.values["modules"]["ci"]["landers"] = ["somebody-else"]
        try:
            args = cli.build_parser().parse_args(["public", "--reroot"])
            with mock.patch.object(public, "Workspace", lambda: Workspace(self.d.config)):
                self.assertEqual(args.function(args), 2)
        finally:
            self.d.config.values["modules"]["ci"].pop("landers")
        self.assertEqual(git(self.public, "rev-parse", "main"), old)
        other, real = git(self.public, "rev-parse", "main~1"), public.Public._git

        def raced(self_, *args, **options):
            if args[:2] == ("update-ref", "refs/heads/main"):  # another run moves the branch just before this one
                git(self.public, "update-ref", "refs/heads/main", other)
            return real(self_, *args, **options)
        with mock.patch.object(public.Public, "_git", raced), self.assertRaises(WorkspaceError) as raised:
            kept().reroot()
        self.assertIn("moved while this commit was made; run it again", str(raised.exception))
        self.assertEqual((git(self.public, "rev-parse", "main"), ref(public.REROOTED)), (other, ""))
        git(self.public, "update-ref", "refs/heads/main", old)
        # A run that stopped before the branch moved, which an ordinary wb public then moved on.
        git(self.public, "update-ref", public.REROOTED, other)
        self.assertEqual(kept().reroot(dry=True)["state"], "dry")
        self.assertEqual(ref(public.REROOTED), other)
        made = kept().reroot()
        self.assertEqual((made["state"], made["replaced"], self.commits()), ("rerooted", old, [made["commit"]]))
        self.assertEqual(git(self.public, "rev-parse", "main^{tree}"), tree)
        self.assertEqual(git(self.public, "show", "-s", "--format=%P %an <%ae>", "main"), "Org <org@example.org>")
        self.assertEqual(ref(public.REROOTED), old)
        self.assert_nothing_private()
        with self.assertRaises(WorkspaceError) as raised:
            kept().reroot()
        self.assertIn("would orphan every set.pin made since", str(raised.exception))
        self.assertEqual(kept().run(dry=True)["state"], "current")  # the next export goes on from it


class MirrorFollow(unittest.TestCase):
    """A mirror that follows landings ([workspace.mirror.github] follow = true): each landing owes it a step
    mirror:github, which carries the line it moved, its tag and the Set there once its branches are on the landing
    remote, with that remote's own credentials and never the landing token; a push the mirror refuses leaves the
    landing landed and the step owed, and the next landing pays it; with follow off no step is owed, and one still owed
    is dropped. Every remote is a bare repository on disk."""

    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="wb-follow-"))
        cls.root = root
        cls.lib, cls.lib_remote = project(root, "lib")
        cls.lib_mirror = root / "github" / "lib.git"
        cls.set_mirror = root / "github" / "set.git"
        for bare in (cls.lib_mirror, cls.set_mirror):
            bare.parent.mkdir(parents=True, exist_ok=True)
            git(root, "init", "-q", "--bare", "-b", "main", str(bare))
        git(cls.lib, "remote", "add", "github", str(cls.lib_mirror))
        cls.home = root / "set.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(cls.home))
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "set.json").write_text(json.dumps(EMPTY_SET, indent=1) + "\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", str(cls.home), "main")
        git(cls.home, "remote", "add", "github", str(cls.set_mirror))
        cls.token = root / "landing-token"
        cls.token.write_text("tok\n", encoding="utf-8")
        out = root / "out"
        cls.store = out / "store"
        cls.d = Daemon(f"""
            [workspace]
            set = '{cls.home}'

            [workspace.mirror.github]
            follow = true

            [modules.ci]
            landing_user = 'lander'
            landing_token_file = '{cls.token.as_posix()}'

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""
            """, root=root, paths_out=True).start()
        cls.c = cls.d.client
        cls.said = []

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def lander(self):
        self.said.clear()
        return Lander(Workspace(self.d.config), self.c, say=self.said.append)

    def follows(self, on: bool):
        self.d.config.values["workspace"]["mirror"]["github"]["follow"] = on

    def tip(self, bare: Path, ref="refs/heads/main"):
        done = subprocess.run(["git", "rev-parse", "-q", "--verify", ref], cwd=bare, capture_output=True, text=True)
        return done.stdout.strip() or None

    def test_1_a_landing_carries_its_line_tag_and_set_there_without_the_landing_token(self):
        commit = advance(self.lib, "followed")
        pushes, real = [], subprocess.run
        def spy(args, *rest, **kwargs):
            if list(args[:2]) == ["git", "push"]:
                pushes.append((list(args), kwargs.get("env") or {}))
            return real(args, *rest, **kwargs)
        lander = self.lander()
        with mock.patch("subprocess.run", spy):
            result = lander.land({"lib": "HEAD"}, tag="v1")
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(result["mirrors"]["github"]["state"], "done", self.said)
        self.assertEqual(self.tip(self.lib_mirror), commit)
        self.assertEqual(self.tip(self.lib_mirror, "refs/tags/v1^{commit}"), commit)
        self.assertEqual(self.tip(self.set_mirror), git(self.home, "rev-parse", "main"))
        record = landings.read(self.store, result["landing"])
        self.assertEqual(record["mirror:github"]["state"], "done")
        auth = lander.gate.auth()
        to_mirror = [(a, e) for a, e in pushes if "github" in a]
        self.assertEqual(len(to_mirror), 3, pushes)  # lib's line, its tag, the Set
        for args, env in to_mirror:
            self.assertFalse([v for v in env.values() if auth in str(v)], args)  # never the landing credential
            keys = [env.get(f"GIT_CONFIG_KEY_{i}") for i in range(int(env.get("GIT_CONFIG_COUNT") or 0))]
            self.assertNotIn("http.extraHeader", keys, args)  # no header of the landing's
            # git's config entries are the caller's own (a runner may set some, such as safe.directory): none added
            self.assertEqual({k: v for k, v in env.items() if k.startswith("GIT_CONFIG")},
                             {k: v for k, v in os.environ.items() if k.startswith("GIT_CONFIG")}, args)
        to_landing = [(a, e) for a, e in pushes if "origin" in a]
        self.assertTrue(to_landing, pushes)
        for args, env in to_landing:
            self.assertIn(f"Authorization: {auth}", env.values(), args)  # the landing remote's pushes keep it

    def test_2_a_refused_push_leaves_the_landing_landed_and_the_next_landing_pays_it(self):
        from wb import mirror
        line = self.tip(self.lib_mirror)
        stray = git(self.lib_mirror, "commit-tree", f"{line}^{{tree}}", "-m", "stray")  # diverged from the line
        git(self.lib_mirror, "update-ref", "refs/heads/main", stray)
        commit = advance(self.lib, "refused on the mirror")
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["state"], "landed", self.said)
        self.assertEqual(result["mirrors"]["github"]["state"], "failed", self.said)
        self.assertIn("has diverged", result["mirrors"]["github"]["summary"])
        self.assertEqual(git(self.lib_remote, "rev-parse", "main"), commit)  # the landing stands
        self.assertEqual(self.tip(self.lib_mirror), stray)  # nothing forced
        owed = result["landing"]
        self.assertEqual(landings.read(self.store, owed)["mirror:github"]["state"], "failed")
        self.assertEqual(mirror.behind(Workspace(self.d.config)), {"github": 1})
        git(self.lib_mirror, "update-ref", "refs/heads/main", line)  # the owner puts the mirror back
        later = advance(self.lib, "the next landing")
        result = self.lander().land({"lib": "HEAD"})
        self.assertEqual(result["mirrors"]["github"]["state"], "done", self.said)
        self.assertEqual(landings.read(self.store, owed)["mirror:github"]["state"], "done")  # paid on the way
        self.assertEqual(self.tip(self.lib_mirror), later)
        self.assertEqual(mirror.behind(Workspace(self.d.config)), {"github": 0})

    def test_3_with_follow_off_no_step_is_owed_and_one_still_owed_is_dropped(self):
        self.follows(False)
        try:
            before = self.tip(self.lib_mirror)
            advance(self.lib, "not followed")
            result = self.lander().land({"lib": "HEAD"})
            self.assertEqual(result["state"], "landed", self.said)
            self.assertNotIn("mirrors", result)
            self.assertEqual(landings.mirror_steps(landings.read(self.store, result["landing"])), {})
            self.assertEqual(self.tip(self.lib_mirror), before)  # only wb mirror carries anything there now
            landings.move(self.store, result["landing"], "landed", **{"mirror:github": {"state": "failed"}})
            self.lander().reconcile()
            self.assertEqual(landings.read(self.store, result["landing"])["mirror:github"]["state"], "dropped")
            self.assertEqual(self.tip(self.lib_mirror), before)
        finally:
            self.follows(True)


if __name__ == "__main__":
    unittest.main()
