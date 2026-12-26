"""The proof of the old routes' retirement, answered on the host from git and config.

wb doctor --migration names every WB_PIN_CACHE read, sourceCommit, pin file, refresh task and sibling
commit on a converted project's set-named branch (sibling commits in prose only with --prose), and each refresh
schedule, with project, branch, file and line, skips the paths set.json and the commit's own project.toml exempt,
and confirms that the old lock path and each checkout's old route to it are the lease. wb doctor reports health
alone: stale hook stubs, stuck lanes, old config keys, the daemon and the host runner, each with its fix, and exits
1 only on one of those."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401  (puts the SDK, core and host on the path)

from wb import doctor  # noqa: E402
from wb.workspace import Workspace  # noqa: E402

ACTIONS = '[workflows]\nci = ["check"]\n\n[jobs.check]\nsteps = [{ name = "ok", run = ["python", "-c", "0"] }]\n'
PROJECT = '[project]\nname = "demo"\n\n[checks.check]\nsteps = [{ name = "ok", run = ["python", "-c", "0"] }]\n'


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, files: dict, message: str, remove=()) -> str:
    for name in remove:
        git(repo, "rm", "-q", name)
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class Config:
    def __init__(self, values, folder, origins=None):
        self.values, self.folder, self.origins = values, folder, origins or {}

    def origin(self, dotted):
        return self.origins.get(dotted)


def temporary(test) -> Path:
    root = Path(tempfile.mkdtemp(prefix="wb-doctor-"))
    test.addCleanup(shutil.rmtree, root, True)
    return root


def link(target: Path, at: Path):
    """A folder link as the old route made them: a symlink."""
    at.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, at, target_is_directory=True)


class Doctor(unittest.TestCase):
    def setUp(self):
        self.root = root = temporary(self)
        for name in ("Alpha", "Beta", "Gamma", "Set"):
            (root / name).mkdir()
            git(root / name, "init", "-q", "-b", "main")
            (root / name / ".git" / "info").mkdir(exist_ok=True)
            (root / name / ".git" / "info" / "exclude").write_text(".local/\n", encoding="utf-8")
        self.beta_old = commit(root / "Beta", {"project.toml": PROJECT}, "beta one")
        self.beta = commit(root / "Beta", {"src/b.txt": "b\n"}, "beta two")
        commit(root / "Gamma", {"actions.toml": ACTIONS, "build.gradle": "def x = System.getenv('WB_PIN_CACHE')\n"},
               "gamma, not converted")
        alpha_own = commit(root / "Alpha", {"project.toml": PROJECT}, "alpha one")
        sha256 = "ab" * 32
        self.alpha = commit(root / "Alpha", {
            "build.gradle": "def cache = System.getenv('WB_PIN_CACHE')\ntasks.register('refreshBeta') {}\n"
                            "tasks.register('heiAsyncRepairJar') {}\n",
            "dev/cc.lock.json": json.dumps({"name": "Beta", "sha256": sha256}) + "\n",
            "runtime.lock.json": '{"sourceCommit": "none"}\n',
            "docs/notes.md": f"Beta landed at {self.beta}.\nBeta before: {self.beta_old}\nOur own: {alpha_own}\n"
                             f"A hash: {sha256}\n",
            "evidence/old.md": f"WB_PIN_CACHE and {self.beta}\n",
        }, "alpha two")
        set_file = {"schema": 1, "projects": {"alpha": {"branch": "main", "commit": self.alpha},
                                              "beta": {"branch": "main", "commit": self.beta}},
                    "doctor": {"exempt": ["evidence/**"]}}
        commit(root / "Set", {"set.json": json.dumps(set_file)}, "the set")
        lab = root / "Lab"
        (lab / "cubic-lab").mkdir(parents=True)
        (lab / "coordination").mkdir()
        (lab / "cubic-lab" / "native-measurement.lock").write_text("\n", encoding="utf-8")
        link(lab / "cubic-lab", root / "Alpha" / ".local" / "cubic-lab")
        link(lab / "coordination", root / "Alpha" / ".local" / "coordination")
        (root / "Beta" / ".local" / "coordination").mkdir(parents=True)
        values = {"paths": {"out": str(root / "out")}, "modules": {"ci": {"projects_root": str(root),
                                     "projects": {"alpha": {"repo": "Alpha"}, "beta": {"repo": "Beta"},
                                                  "gamma": {"repo": "Gamma"}, "set": {"repo": "Set"}}}},
                  "workspace": {"set": str(root / "Set" / ".git")},
                  "schedules": {"pins": {"command": "toolchain.refresh-pins", "every": "1h"},
                                "market": {"command": "vast.market", "every": "30m"},
                                "off": {"command": "ci.sync", "every": "1h", "enabled": False}}}
        self.workspace = Workspace(Config(values, root / "config", {"schedules.pins.command": "schedules.toml:2"}))
        self.settings = SimpleNamespace(runner={"lab_home": str(lab),
                                                "lease_file": str(lab / "cubic-lab" / "native-measurement.lock"),
                                                "coordination_dir": str(lab / "coordination")}, lab={})

    def report(self, prose=True):
        return doctor.migration(self.workspace, self.settings, prose=prose)

    def test_the_old_names_the_daemon_counted_are_findings_with_what_replaces_them(self):
        uses = [{"name": "ci.store-refill", "uses": 3, "last_by": "flow/p14", "last_day": "2026-12-18",
                 "instead": "store.refill"},
                {"name": "wb show", "uses": 1, "last_by": None, "last_day": "2026-12-17", "instead": "wb job"}]
        report = doctor.migration(self.workspace, self.settings, uses=uses)
        old = [f for f in report["findings"] if f["kind"] == "old name"]
        self.assertEqual([(f["text"], f["fix"]) for f in old],
                         [("ci.store-refill: 3 uses, last by flow/p14 on 2026-12-18", "use store.refill"),
                          ("wb show: 1 use, last by an unnamed caller on 2026-12-17", "use wb job")])
        self.assertIn("  workbench  machine  daemon  old name: ci.store-refill: 3 uses, last by flow/p14 on "
                      "2026-12-18 (fix: use store.refill)", doctor.show(report))
        quiet = doctor.migration(self.workspace, self.settings, uses=[])
        self.assertIn("old names: none used in the last 30 days", quiet["confirmed"])
        self.assertFalse([f for f in quiet["findings"] if f["kind"] == "old name"])
        down = doctor.migration(self.workspace, self.settings, uses={"error": "connection refused"})
        self.assertIn("old names in use were not checked: the daemon did not answer (connection refused)",
                      down["notes"])
        self.assertIn("old names in use: the daemon was not asked", self.report()["notes"])

    def test_every_pin_on_a_set_named_branch_is_named_with_its_file_and_line(self):
        report = self.report()
        found = {(f["project"], f["kind"], f["file"], f["line"]) for f in report["findings"]
                 if f["kind"] not in ("lease", "refresh schedule")}
        self.assertEqual(found, {
            ("alpha", "WB_PIN_CACHE", "build.gradle", 1),
            ("alpha", "refresh task", "build.gradle", 2),
            ("alpha", "pin file", "dev/cc.lock.json", 1),
            ("alpha", "sourceCommit", "runtime.lock.json", 1),
            ("alpha", "sibling commit", "docs/notes.md", 1),
            ("alpha", "sibling commit", "docs/notes.md", 2),
        })
        branches = {f["branch"] for f in report["findings"] if f["project"] == "alpha"}
        self.assertEqual(branches, {f"main (landed {self.alpha[:12]} = tip)"})
        text = doctor.show(report)
        self.assertIn(f"alpha  main (landed {self.alpha[:12]} = tip)  docs/notes.md:2  sibling commit: beta "
                      f"{self.beta_old[:12]}", text)

    def test_a_commit_permalink_is_a_citation_and_a_bare_sha_beside_it_still_a_pin(self):
        beta = "https://github.com/example-org/Beta"
        tip = commit(self.root / "Alpha", {"docs/links.md": (
            f"The rule: {beta}/blob/{self.beta}/src/b.txt#L1.\n"
            f"Its tree {beta}/tree/{self.beta_old}/src and the commit {beta}/commit/{self.beta}.\n"
            f"Pinned {self.beta}, as {beta}/commit/{self.beta} shows.\n"
            f'"commit": "{self.beta_old}"\n'
            f"Not a permalink: https://example.org/beta/blob/{self.beta_old}/x\n"
            f"Pinned to [`{self.beta}`]({beta}/commit/{self.beta}).\n"
            f"Shown as another: [`{self.beta_old}`]({beta}/commit/{self.beta}).\n")}, "alpha three")
        at_tip = {(f["kind"], f["line"]) for f in self.report()["findings"]
                  if f["branch"] == f"main (main {tip[:12]})" and f["file"] == "docs/links.md"}
        self.assertEqual(at_tip, {("sibling commit", 3), ("sibling commit", 4), ("sibling commit", 5),
                                  ("sibling commit", 7)})

    def test_exempt_paths_and_unconverted_branches_are_not_read(self):
        report = self.report()
        self.assertFalse([f for f in report["findings"] if f["file"].startswith("evidence/")])
        self.assertFalse([f for f in report["findings"] if f["project"] == "gamma"])
        self.assertTrue(any(note.startswith("gamma: main") and "not converted" in note for note in report["notes"]))
        self.assertEqual(report["exempt"], ["evidence/**"])

    def test_a_projects_own_exempt_entry_leaves_only_its_tree_alone(self):
        data = json.loads(git(self.root / "Set", "show", "HEAD:set.json"))
        data["doctor"]["exempt"] += [
            {"project": "alpha", "path": "docs/*.md", "reason": "recorded", "since": "2026-11-24"},
            {"project": "beta", "path": "build.gradle", "reason": "not alpha's", "since": "2026-11-24"}]
        commit(self.root / "Set", {"set.json": json.dumps(data)}, "alpha's docs exempt")
        report = self.report()
        files = {(f["project"], f["file"]) for f in report["findings"] if f["kind"] not in ("lease", "refresh schedule")}
        self.assertNotIn(("alpha", "docs/notes.md"), files)
        self.assertIn(("alpha", "build.gradle"), files)  # beta's entry does not reach alpha's tree
        self.assertEqual(report["exempt"], ["evidence/**", "alpha:docs/*.md", "beta:build.gradle"])
        self.assertIn("doctor --migration: exempt (set.json doctor.exempt): evidence/**, alpha:docs/*.md, "
                      "beta:build.gradle",
                      doctor.show(report))

    def test_a_set_with_a_malformed_exempt_entry_does_not_parse(self):
        from wb_core import setfile
        good = {"schema": 1, "doctor": {"exempt": ["evidence/**", {"project": "alpha", "path": "docs/*.md",
                                                                   "reason": "recorded"}]}}
        self.assertEqual(setfile.check(good), [])
        bad = {"schema": 1, "doctor": {"exempt": ["../x", {"project": "alpha", "path": "**"},
                                                  {"project": "a b", "path": "x", "reason": "r"}]}}
        self.assertEqual(setfile.check(bad), [
            "doctor.exempt[0]: '../x': a glob has no empty, '.' or '..' part",
            "doctor.exempt[1] has no reason", "doctor.exempt[1]: '**' names every file of the tree",
            "doctor.exempt[2].project is not a project name or '*'"])
        text = setfile.dump({"schema": 1, "doctor": {"exempt": [
            {"project": "beta", "path": "b", "reason": "r"}, "z/**", {"project": "alpha", "path": "a", "reason": "r"},
            "a/**"]}})
        self.assertEqual([e if isinstance(e, str) else e["project"] for e in json.loads(text)["doctor"]["exempt"]],
                         ["a/**", "z/**", "alpha", "beta"])  # one way to write it

    def test_a_landed_commit_behind_its_branch_is_read_as_well_as_the_tip(self):
        tip = commit(self.root / "Alpha", {"build.gradle": "// clean\n"}, "alpha three")
        report = self.report()
        alpha = [item for item in report["read"] if item.startswith("alpha ")]
        self.assertEqual(alpha, [f"alpha main (landed {self.alpha[:12]})", f"alpha main (main {tip[:12]})"])
        at_tip = {f["file"] for f in report["findings"] if f["branch"] == f"main (main {tip[:12]})"}
        self.assertNotIn("build.gradle", at_tip)

    def test_a_finding_both_the_landed_commit_and_the_tip_carry_is_named_once(self):
        tip = commit(self.root / "Alpha", {"build.gradle": "// clean\n"}, "alpha three")
        report = self.report()
        source = [f for f in report["findings"] if f["file"] == "runtime.lock.json"]
        self.assertEqual(len(source), 1, source)
        self.assertEqual(source[0]["branch"], f"main (landed {self.alpha[:12]}; main {tip[:12]})")
        only_landed = [f for f in report["findings"] if f["file"] == "build.gradle"]
        self.assertEqual({f["branch"] for f in only_landed}, {f"main (landed {self.alpha[:12]})"})

    def test_workbenchs_own_names_in_its_own_tree_are_not_findings_and_its_other_kinds_are(self):
        tip = commit(self.root / "Alpha", {doctor.OWN_TREE: "OWN_NAMES = ('WB_PIN_CACHE', 'sourceCommit')\n"},
                     "alpha is workbench")
        report = self.report()
        kinds = {f["kind"] for f in report["findings"] if f"main {tip[:12]}" in f["branch"]}
        self.assertNotIn("WB_PIN_CACHE", kinds)
        self.assertNotIn("sourceCommit", kinds)
        self.assertTrue({"refresh task", "pin file", "sibling commit"} <= kinds, kinds)
        self.assertIn("alpha: WB_PIN_CACHE and sourceCommit in its own tree are where Workbench declares them; not "
                      "read there", report["notes"])
        # the landed commit is not Workbench's tree yet: its own names there are still findings
        landed = {f["kind"] for f in report["findings"] if f["branch"] == f"main (landed {self.alpha[:12]})"}
        self.assertIn("WB_PIN_CACHE", landed)

    def test_sibling_commits_in_prose_are_looked_for_only_with_prose(self):
        tip = commit(self.root / "Alpha", {"gradle.properties": f"betaCommit={self.beta_old}\n",
                                           "README.md": f"Built with beta {self.beta_old}.\n"}, "alpha three")
        here = f"main {tip[:12]}"
        plain = self.report(prose=False)
        siblings = {f["file"] for f in plain["findings"] if f["kind"] == "sibling commit" and here in f["branch"]}
        self.assertEqual(siblings, {"gradle.properties"})  # docs/notes.md and README.md are prose
        self.assertIn("WB_PIN_CACHE", {f["kind"] for f in plain["findings"]})  # other kinds are still read in it
        self.assertTrue(any("--prose" in note for note in plain["notes"]))
        both = {f["file"] for f in self.report(prose=True)["findings"]
                if f["kind"] == "sibling commit" and here in f["branch"]}
        self.assertEqual(both, {"gradle.properties", "README.md", "docs/notes.md"})

    def test_a_projects_own_manifest_exempts_its_paths_with_a_reason(self):
        manifest = PROJECT + ('\n[doctor]\nexempt = [{ glob = "docs/*.md", reason = "cites the commits it read" },\n'
                              '  { glob = "dev/**" }, { glob = "**", reason = "everything" }]\n')
        tip = commit(self.root / "Alpha", {"project.toml": manifest}, "alpha exempts its docs")
        report = self.report()
        at_tip = {f["file"] for f in report["findings"] if f"main {tip[:12]}" in f["branch"]}
        self.assertNotIn("docs/notes.md", at_tip)
        self.assertIn("dev/cc.lock.json", at_tip)  # the entry without a reason is not used
        landed = {f["file"] for f in report["findings"] if f["branch"] == f"main (landed {self.alpha[:12]})"}
        self.assertIn("docs/notes.md", landed)  # the landed commit's manifest exempts nothing
        self.assertEqual(report["project_exempt"], ["alpha:docs/*.md"])
        notes = [n for n in report["notes"] if "project.toml doctor.exempt" in n]
        self.assertEqual(len(notes), 2, report["notes"])
        self.assertIn("doctor --migration: exempt (project.toml [doctor]): alpha:docs/*.md", doctor.show(report))

    def test_a_schedule_that_refreshes_pins_is_named(self):
        schedules = [f for f in self.report()["findings"] if f["kind"] == "refresh schedule"]
        self.assertEqual([(f["file"], f["line"]) for f in schedules], [("schedules.toml", 2)])
        self.assertIn("toolchain.refresh-pins", schedules[0]["text"])

    def test_the_old_lock_path_and_each_checkouts_route_to_it_are_the_lease(self):
        report = self.report()
        confirmed = "\n".join(report["confirmed"])
        self.assertIn("native-measurement.lock is the lease file", confirmed)
        self.assertIn("alpha's old lock route .local/cubic-lab/native-measurement.lock resolves to", confirmed)
        self.assertIn("alpha's old lanes folder route .local/coordination resolves to", confirmed)
        lease = [(f["project"], f["file"]) for f in report["findings"] if f["kind"] == "lease"]
        self.assertEqual(lease, [("beta", ".local/coordination")])

    def test_a_clean_machine_has_nothing_to_report(self):
        commit(self.root / "Alpha", {}, "clean", remove=["build.gradle", "dev/cc.lock.json", "runtime.lock.json",
                                                         "docs/notes.md"])
        set_file = json.loads((self.root / "Set" / "set.json").read_text(encoding="utf-8"))
        set_file["projects"]["alpha"]["commit"] = git(self.root / "Alpha", "rev-parse", "HEAD")
        commit(self.root / "Set", {"set.json": json.dumps(set_file)}, "land alpha")
        shutil.rmtree(self.root / "Beta" / ".local")
        del self.workspace.values["schedules"]["pins"]
        report = self.report()
        self.assertEqual(report["findings"], [])
        self.assertIn("doctor --migration: nothing found", doctor.show(report))


HEALTHY = {"ok": True, "version": "0.1.0", "commit": "c" * 40, "uptime_s": 5, "draining": False,
           "host": {"commit": "c" * 40}, "stalled": [], "hooks_failed": {}, "config_warnings": []}


class Health(unittest.TestCase):
    """wb doctor: health only, each finding with its fix; the old-route findings of the same machine are not its."""
    setUp, report = Doctor.setUp, Doctor.report

    def health(self, daemon=None, settings=None):
        return doctor.health(self.workspace, settings or self.settings, HEALTHY if daemon is None else daemon)

    def test_a_healthy_machine_has_nothing_to_report_whatever_the_old_routes_hold(self):
        self.assertTrue(self.report()["findings"])  # pins, schedules and an old lease route: not health
        report = self.health()
        self.assertEqual(report["findings"], [])
        self.assertIn("doctor: nothing found", doctor.show(report))
        self.assertTrue(any(line.startswith("lease: ") and "no lane is stuck" in line for line in report["confirmed"]))
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.main(SimpleNamespace(json=False), self.workspace, HEALTHY, self.settings), 0)
            self.assertEqual(doctor.main(SimpleNamespace(json=False, migration=True), self.workspace,
                                         settings=self.settings), 1)

    def test_a_stub_workbench_wrote_that_is_not_current_is_named_with_its_fix_and_no_other_hook(self):
        from wb import hooks
        folder = self.root / "Beta" / ".git" / "hooks"
        folder.mkdir(exist_ok=True)
        (folder / "pre-push").write_text(hooks.stub("pre-push").replace(
            "run wb setup in this repository, or ask the owner", "run wb setup (or commit with --no-verify)"),
            encoding="utf-8")
        (folder / "pre-commit").write_text(hooks.stub("pre-commit"), encoding="utf-8")
        (folder / "commit-msg").write_text("#!/bin/sh\necho someone else's\n", encoding="utf-8")
        alpha = self.root / "Alpha" / ".git" / "hooks"
        alpha.mkdir(exist_ok=True)
        (alpha / "pre-push").write_text("#!/bin/sh\n# Written by Workbench (ci.hook): a push needs every required "
                                        "job passed.\nexec wb run ci.gate\n", encoding="utf-8")
        report = self.health()
        stubs = [(f["project"], f["file"], f["text"].split(":")[0], f["fix"]) for f in report["findings"]
                 if f["kind"] == "hook stub"]
        self.assertEqual(stubs, [("alpha", str(alpha.resolve()), "pre-push", "wb setup --stubs"),
                                 ("beta", str(folder.resolve()), "pre-push", "wb setup --stubs")])
        self.assertIn("(fix: wb setup --stubs)", doctor.show(report))

    def test_a_stuck_lane_is_named_with_its_fix(self):
        lanes = self.root / "Lab" / "coordination"
        silent = {"state": "running", "pid": os.getpid(), "updatedUtc": "2000-01-01T00:00:00Z", "note": "a tour"}
        (lanes / "silent.json").write_text(json.dumps(silent), encoding="utf-8")
        # A holder that is gone is no finding: reading the lanes clears its lane.
        (lanes / "gone.json").write_text(json.dumps(dict(silent, pid=999999999)), encoding="utf-8")
        stuck = [f for f in self.health()["findings"] if f["kind"] == "stuck lane"]
        self.assertEqual([(f["text"].split(":")[0], f["fix"]) for f in stuck], [("silent", "wb gpu leave silent")])
        self.assertEqual(json.loads((lanes / "gone.json").read_text(encoding="utf-8"))["state"], "idle")

    def test_old_config_keys_and_the_daemons_own_warnings_are_named_once(self):
        settings = SimpleNamespace(**vars(self.settings), warnings=["workbench.toml:3: paths.store: remove the key"])
        daemon = dict(HEALTHY, config_warnings=["workbench.toml:3: paths.store: remove the key",
                                                "[core.modules] park names nope"])
        found = [f["text"] for f in self.health(daemon, settings)["findings"] if f["kind"] == "config"]
        self.assertEqual(found, ["workbench.toml:3: paths.store: remove the key", "[core.modules] park names nope"])

    def test_the_daemon_and_the_host_runner_are_health(self):
        down = self.health({"error": "connection refused"})["findings"]
        self.assertEqual([f["kind"] for f in down], ["daemon"])
        self.assertIn("wb up", down[0]["fix"])
        apart = dict(HEALTHY, host={"commit": "d" * 40}, stalled=[{"job": "j_1", "reason": "waits on j_0"}],
                     hooks_failed={"lab": {"outcome": "error", "summary": "no home"}})
        kinds = [(f["kind"], f["fix"].split(",")[0]) for f in self.health(apart)["findings"]]
        self.assertEqual(kinds, [("host runner", "wb deploy"), ("stalled job", "wb job j_1"),
                                 ("start-up hook", "wb logs")])
        unreachable = dict(HEALTHY, host={"error": "no answer"})
        self.assertEqual([f["kind"] for f in self.health(unreachable)["findings"]], ["host runner"])
        off = self.health(dict(HEALTHY, host=None))
        self.assertEqual(off["findings"], [])
        self.assertIn("host runner: the daemon has none (host: off)", off["notes"])


if __name__ == "__main__":
    unittest.main()
