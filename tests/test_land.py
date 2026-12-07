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
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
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
            store = '{(out / "store").as_posix()}'
            records = '{(out / "records").as_posix()}'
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
            """, root=root).start()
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
            self.lander().land({"two": "HEAD"}, branch="feat/forbiddenword")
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
        self.assertRegex(said[0], r"^set [0-9a-f]{7}, 2 behind \(.+ moved\): wb work sync$")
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
        records = self.root / "out" / "records" / "gradled"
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

    def test_9k_doctor_exempt_on_the_command_line_needs_a_reason(self):
        from unittest import mock
        from wb import cli
        from wb import land as land_cli
        args = cli.build_parser().parse_args(["land", "--doctor-exempt", "lib:docs/x.md"])
        said = []
        with mock.patch.object(land_cli, "_say", said.append), \
                mock.patch.object(land_cli, "Workspace", lambda: Workspace(self.d.config)), \
                mock.patch.object(cli, "_client", lambda: self.c):
            self.assertEqual(land_cli.main(args), 2)
        self.assertIn("--doctor-exempt needs --reason", said[0])
        args = cli.build_parser().parse_args(["land", "--doctor-exempt", "lib:a.md", "--doctor-exempt", "two:b/*.md",
                                              "--doctor-unexempt", "*:evidence/**", "--reason", "recorded"])
        self.assertEqual((args.doctor_exempt, args.doctor_unexempt, args.reason),
                         (["lib:a.md", "two:b/*.md"], ["*:evidence/**"], "recorded"))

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
            store = '{cls.store.as_posix()}'
            records = '{(out / "records").as_posix()}'

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""

            [modules.ci.projects.app]
            repo = '{cls.app}'
            jdk = ""
            """, root=root).start()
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
            store = '{cls.store.as_posix()}'
            records = '{(out / "records").as_posix()}'

            [modules.ci.projects.lib]
            repo = '{cls.lib}'
            jdk = ""

            [modules.ci.projects.app]
            repo = '{cls.app}'
            jdk = ""
            """
        probe = Daemon(config, root=root / "probe")  # only to resolve the runner's settings as the daemon does
        cls.runner = Runner(probe.settings, probe.modules)
        probe.hub.close()
        cls.server = HostServer(cls.runner, "host-token-for-tests", 0)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.d = Daemon(config, files={"core/host.toml": "enabled = true\n"}, root=root,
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
                  "records": str(self.root / "out" / "records")}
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
            store = '{cls.store.as_posix()}'
            records = '{(out / "records").as_posix()}'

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
            """, root=root).start()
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


if __name__ == "__main__":
    unittest.main()
