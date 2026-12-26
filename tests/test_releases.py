"""Releases: a release is the commit's files and its RELEASE.json, made once; current is a link that moves to a new
release without touching the old one; a release names its commit without git; old releases go, the one in service
stays."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402,F401

from wb import releases  # noqa: E402
from wb_core.identity import source_commit  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class Config:
    def __init__(self, values, folder):
        self.values, self.folder = values, folder


class Releases(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        base = Path(self.folder.name)
        self.repo = base / "wb"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "bin").mkdir()
        (self.repo / "bin" / "wb").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "one")
        self.first = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "bin" / "wb").write_text("two\n", encoding="utf-8")
        git(self.repo, "commit", "-q", "-am", "two")
        self.second = git(self.repo, "rev-parse", "HEAD")
        self.config = Config({}, base / "config")
        self.saved = os.environ.get("WB_RELEASES")
        os.environ["WB_RELEASES"] = str(base / "releases")

    def tearDown(self):
        link = releases.current(self.config)
        if link.exists() or link.is_symlink():
            link.unlink()
        if self.saved is None:
            os.environ.pop("WB_RELEASES", None)
        else:
            os.environ["WB_RELEASES"] = self.saved
        self.folder.cleanup()

    def test_releases_never_live_in_the_config_folder(self):
        good = os.environ["WB_RELEASES"]
        os.environ["WB_RELEASES"] = str(self.config.folder / "releases")
        try:
            with self.assertRaises(RuntimeError) as raised:
                releases.root(self.config)
            self.assertIn("read as config", str(raised.exception))
        finally:
            os.environ["WB_RELEASES"] = good

    def test_a_release_is_the_commits_files_and_names_its_commit(self):
        made = releases.make(self.config, self.repo, self.first, {"tree": "t"})
        self.assertEqual((made / "bin" / "wb").read_text(encoding="utf-8"), "one\n")
        self.assertEqual(source_commit(made), self.first)  # no git in it
        self.assertEqual(releases.make(self.config, self.repo, self.first, {}), made)  # made once

    def test_current_moves_and_the_old_release_is_untouched(self):
        one = releases.make(self.config, self.repo, self.first, {})
        two = releases.make(self.config, self.repo, self.second, {})
        self.assertIsNone(releases.point(self.config, one))
        self.assertEqual((releases.current(self.config) / "bin" / "wb").read_text(encoding="utf-8"), "one\n")
        self.assertEqual(Path(os.path.realpath(releases.point(self.config, two))).name, one.name)
        self.assertEqual((releases.current(self.config) / "bin" / "wb").read_text(encoding="utf-8"), "two\n")
        self.assertEqual((one / "bin" / "wb").read_text(encoding="utf-8"), "one\n")

    def test_gc_lists_every_release_but_the_one_in_service_and_the_one_before_it(self):
        from wb import gc
        one = releases.make(self.config, self.repo, self.first, {})
        time.sleep(0.05)
        two = releases.make(self.config, self.repo, self.second, {})
        releases.point(self.config, one)
        places = gc.Places(releases=releases.root(self.config))
        self.assertEqual(gc.release_folders(places, gc.roots(places)), [])  # the one in service, and the newest
        releases.point(self.config, two)
        listed = gc.release_folders(gc.Places(releases=releases.root(self.config), previous_release=one.name),
                                    gc.roots(places))
        self.assertEqual(listed, [])  # two in service, one before it
        three = releases.root(self.config) / ("3" * 12)  # a third commit's release
        three.mkdir()
        (three / "RELEASE.json").write_text(json.dumps({"made_at": time.time()}), encoding="utf-8")
        releases.point(self.config, three)
        places = gc.Places(releases=releases.root(self.config), previous_release=two.name)
        self.assertEqual([i.path for i in gc.release_folders(places, gc.roots(places))], [str(one)])
        self.assertTrue(two.is_dir())

    def test_serving_names_the_release_current_points_at(self):
        self.assertIsNone(releases.serving(self.config))
        one = releases.make(self.config, self.repo, self.first, {"tree": "t"})
        releases.point(self.config, one)
        self.assertEqual(releases.serving(self.config), one)
        self.assertEqual(releases.info(one)["commit"], self.first)


# -- the image holds no code: what decides a build ------------------------------------------------------------------
DOCKERFILE = ("FROM scratch\nCOPY image/entrypoint.sh image/code.sh /opt/wb/\nCOPY requirements.txt /tmp/\n"
              "COPY --from=other /opt/x /opt/x\n")
PROJECT = ('schema = 1\ngate = ["check"]\n\n[project]\nname = "workbench"\n\n'
           '[checks.check]\nsteps = [["{python}", "-c", "pass"]]\n')


def workbench_repo(base: Path) -> Path:
    """A small Workbench-shaped checkout: an image folder, code, a jobs file and a suite that passes."""
    repo = base / "wb"
    files = {"image/Dockerfile": DOCKERFILE, "image/entrypoint.sh": "#!/bin/sh\n", "image/code.sh": "# code\n",
             "requirements.txt": "nothing\n", ".dockerignore": ".git\n", "core/wb_core/__init__.py": "",
             "sdk/python/wb/__init__.py": "", "sdk/python/wb/cli.py": "# one\n", "project.toml": PROJECT,
             "tests/run_all.py": "import sys\nsys.exit(0)\n"}
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8", newline="\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "one")
    return repo


def change(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8", newline="\n")
    git(repo, "commit", "-q", "-am", f"change {name}")
    return git(repo, "rev-parse", "HEAD")


class ImageInputs(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.repo = workbench_repo(Path(self.folder.name))

    def tearDown(self):
        self.folder.cleanup()

    def test_the_inputs_are_the_image_folder_its_copied_sources_and_dockerignore(self):
        from wb import compose
        names = [p.as_posix() for p in compose.image_inputs(self.repo)]
        self.assertEqual(names, [".dockerignore", "image/Dockerfile", "image/code.sh", "image/entrypoint.sh",
                                 "requirements.txt"])  # no code, and nothing from another stage

    def test_a_python_only_change_leaves_the_digest_and_an_image_input_changes_it(self):
        from wb import compose
        digest = compose.inputs_digest(self.repo)
        (self.repo / "sdk" / "python" / "wb" / "cli.py").write_text("# two\n", encoding="utf-8")
        (self.repo / "core" / "wb_core" / "new.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(compose.inputs_digest(self.repo), digest)
        for name in ("image/Dockerfile", "requirements.txt", "image/code.sh"):
            with self.subTest(name=name):
                before = (self.repo / name).read_bytes()
                (self.repo / name).write_bytes(before + b"# changed\n")
                self.assertNotEqual(compose.inputs_digest(self.repo), digest)
                (self.repo / name).write_bytes(before)
        self.assertEqual(compose.inputs_digest(self.repo), digest)
        self.assertNotEqual(compose.inputs_digest(self.repo, ["node"]), digest)  # the tools built in count

    def test_an_image_is_built_only_when_its_recorded_digest_differs(self):
        from wb import compose
        self.assertIn("no image", compose.build_reason("wb-core:dev", "abc", None))
        self.assertIn("records no inputs digest", compose.build_reason("wb-core:dev", "abc", ""))
        self.assertIn("inputs changed", compose.build_reason("wb-core:dev", "abc", "def"))
        self.assertIsNone(compose.build_reason("wb-core:dev", "abc", "abc"))

    def test_the_label_is_read_from_the_image(self):
        from unittest import mock
        from wb import compose
        with mock.patch.object(compose.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps({compose.INPUTS_LABEL: "d1", "x": "y"}), "")
            self.assertEqual(compose.image_label("wb-core:dev"), "d1")
            run.return_value = subprocess.CompletedProcess([], 0, "null\n", "")
            self.assertEqual(compose.image_label("wb-core:dev"), "")  # an image from before the label
            run.return_value = subprocess.CompletedProcess([], 1, "", "no such image")
            self.assertIsNone(compose.image_label("wb-core:dev"))


# -- image/code.sh: which code the container runs -------------------------------------------------------------------
SH = shutil.which("sh")
CODE_SCRIPT = (Path(harness.REPO) / "image" / "code.sh").as_posix()
ENTRYPOINT = (Path(harness.REPO) / "image" / "entrypoint.sh").as_posix()


def code_tree(folder: Path, commit: str | None = None) -> Path:
    for name in ("core/wb_core/__init__.py", "sdk/python/wb/__init__.py", "host/wb_host/__init__.py"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("", encoding="utf-8")
    if commit:
        (folder / "RELEASE.json").write_text(json.dumps({"tests": {"commit": "not this"}, "commit": commit}),
                                             encoding="utf-8")
    return folder


@unittest.skipIf(SH is None, "no POSIX sh on this machine")
class CodeScript(unittest.TestCase):
    """The entrypoint's choice of code, run in a POSIX sh with the container's folders moved into a temp folder."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        base = Path(self.folder.name)
        self.state, self.mount, self.baked = base / "state", base / "mount", base / "baked"
        self.state.mkdir()
        self.mount.mkdir()
        self.name = "abcdef012345"
        self.commit = self.name + "6789" * 7

    def tearDown(self):
        self.folder.cleanup()

    def run_script(self, script: str, **env) -> subprocess.CompletedProcess:
        clean = {k: v for k, v in os.environ.items() if not k.startswith("WB_")}
        clean.update({"WB_STATE_DIR": self.state.as_posix(), "WB_RELEASE_MOUNT": self.mount.as_posix(),
                      "WB_BAKED_CODE": self.baked.as_posix(), "WB_PYTHON": Path(sys.executable).as_posix(),
                      "WB_CODE_SCRIPT": CODE_SCRIPT})
        clean.update(env)
        return subprocess.run([SH, "-c", script], env=clean, capture_output=True, text=True)

    def pick(self, mode: str = "copy", **env) -> tuple[str, str, str]:
        done = self.run_script(f'. "{CODE_SCRIPT}"; wb_pick_code {mode} || exit 1; '
                               'printf "%s\\n%s\\n%s\\n" "$WB_CODE" "$PYTHONPATH" "$WB_COMMIT"', **env)
        self.assertEqual(done.returncode, 0, done.stderr)
        code, path, commit = (done.stdout.splitlines() + ["", "", ""])[:3]
        return code, path, commit

    def test_the_first_start_copies_the_release_into_the_volume_and_runs_the_copy(self):
        code_tree(self.mount, self.commit)
        code, path, commit = self.pick(WB_RELEASE=self.name)
        copy = self.state / "releases" / self.name
        self.assertEqual(code, copy.as_posix())
        self.assertTrue(path.startswith(f"{copy.as_posix()}/sdk/python:"), path)
        self.assertTrue(path.endswith(f"{self.name}/modules/tools/src"), path)  # wb.platform.CODE_ROOTS
        self.assertEqual(commit, self.commit)  # the release's own commit, not one nested in its record
        self.assertTrue((copy / "core" / "wb_core" / "__init__.py").is_file())
        self.assertEqual((self.state / "releases" / "last").read_text(encoding="utf-8").strip(), self.name)
        # Later starts run the copy even with nothing mounted: nothing on the host reaches it.
        shutil.rmtree(self.mount)
        self.mount.mkdir()
        self.assertEqual(self.pick(WB_RELEASE=self.name)[0], copy.as_posix())

    def test_the_volume_keeps_the_release_it_runs_and_the_one_before(self):
        names = ["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"]
        for name in names:
            shutil.rmtree(self.mount)
            code_tree(self.mount, name + "0" * 28)
            self.assertEqual(self.pick(WB_RELEASE=name)[0], (self.state / "releases" / name).as_posix())
        kept = sorted(p.name for p in (self.state / "releases").iterdir() if p.is_dir())
        self.assertEqual(kept, names[1:])  # the first is copied again from its mount if it is ever started

    def test_a_half_made_copy_is_never_run(self):
        code_tree(self.mount, self.commit)
        broken = self.state / "releases" / self.name
        (broken / "core").mkdir(parents=True)  # a copy cut short: no RELEASE.json
        (self.state / "releases" / f"{self.name}.part").mkdir()
        self.assertEqual(self.pick("read", WB_RELEASE=self.name)[0], self.mount.as_posix())  # read never copies
        self.assertEqual(self.pick(WB_RELEASE=self.name)[0], broken.as_posix())
        self.assertTrue((broken / "RELEASE.json").is_file())
        self.assertFalse((self.state / "releases" / f"{self.name}.part").exists())

    def test_a_checkout_is_read_in_place_with_the_commit_wb_up_gave(self):
        code_tree(self.mount)
        code, _, commit = self.pick(WB_RELEASE="", WB_SOURCE_COMMIT="feedface-dirty")
        self.assertEqual((code, commit), (self.mount.as_posix(), "feedface-dirty"))
        self.assertFalse((self.state / "releases").exists())  # a checkout is never copied as a release

    def test_without_a_mount_the_last_release_then_an_image_with_code_then_nothing(self):
        last = code_tree(self.state / "releases" / self.name, self.commit)
        (self.state / "releases" / "last").write_text(self.name + "\n", encoding="utf-8")
        self.assertEqual(self.pick()[0], last.as_posix())
        (self.state / "releases" / "last").unlink()
        code_tree(self.baked)
        code, _, commit = self.pick(WB_COMMIT="baked-commit")
        self.assertEqual((code, commit), (self.baked.as_posix(), "baked-commit"))  # an older image keeps its own
        shutil.rmtree(self.baked)
        done = self.run_script(f'. "{CODE_SCRIPT}"; wb_pick_code copy')
        self.assertEqual(done.returncode, 1)
        self.assertIn("no Workbench code to run", done.stderr)

    def test_a_release_name_is_hex_only(self):
        code_tree(self.mount, self.commit)
        done = self.run_script(f'. "{CODE_SCRIPT}"; wb_pick_code copy && printf "%s" "$WB_CODE"', WB_RELEASE="../x")
        self.assertIn("is not a release name", done.stderr)
        self.assertEqual(done.stdout, self.mount.as_posix())  # read in place, nothing written outside releases/
        self.assertFalse((self.state / "x").exists())

    @unittest.skipIf(os.geteuid() == 0, "as root the entrypoint drops privileges")
    def test_the_entrypoint_starts_its_command_on_the_chosen_code(self):
        code_tree(self.mount, self.commit)
        done = self.run_script(f'exec sh "{ENTRYPOINT}" sh -c \'printf "%s %s" "$WB_CODE" "$WB_COMMIT"\'',
                               WB_RELEASE=self.name)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, f"{(self.state / 'releases' / self.name).as_posix()} {self.commit}")
        again = self.run_script(f'exec sh "{ENTRYPOINT}" sh -c \'printf "%s" "$WB_CODE"\'',
                                WB_RELEASE_MOUNT=(self.state / "none").as_posix())
        self.assertEqual(again.stdout, (self.state / "releases" / self.name).as_posix())  # the release it ran last
        empty = self.run_script(f'exec sh "{ENTRYPOINT}" true', WB_RELEASE_MOUNT=(self.state / "none").as_posix(),
                                WB_STATE_DIR=(self.state / "fresh").as_posix())
        self.assertEqual(empty.returncode, 1)  # no code anywhere: it says so instead of starting a broken daemon
        self.assertIn("no Workbench code to run", empty.stderr)


class ComposeCode(unittest.TestCase):
    """wb up mounts the code it starts and names the release; with no release, the checkout is read in place."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        base = Path(self.folder.name)
        (base / "config").mkdir()
        (base / "config" / "workbench.toml").write_text("[core.api]\nport = 7377\n", encoding="utf-8")
        self.run_dir = base / "config" / "run"
        self.run_dir.mkdir()
        (self.run_dir / "token").write_text("t", encoding="ascii")
        self.repo = workbench_repo(base)
        self.saved = os.environ.get("WB_RELEASES")
        os.environ["WB_RELEASES"] = str(base / "releases")
        from wb import config as wbconfig
        self.config = wbconfig.load(base / "config")

    def tearDown(self):
        link = releases.current(self.config)
        if link.exists() or link.is_symlink():
            link.unlink()
        if self.saved is None:
            os.environ.pop("WB_RELEASES", None)
        else:
            os.environ["WB_RELEASES"] = self.saved
        self.folder.cleanup()

    def service(self, code):
        from wb import compose, deployment
        return compose.generate(self.config, self.run_dir, deployment.Deployment(engine=deployment.Engine("docker-desktop")), code=code)[
            "services"]["wb"]

    def test_the_release_in_service_is_mounted_read_only_and_named(self):
        from unittest import mock
        from wb import compose
        sha = git(self.repo, "rev-parse", "HEAD")
        release = releases.make(self.config, self.repo, sha, {"tree": "t"})
        releases.point(self.config, release)
        with mock.patch.object(compose, "repo_root", return_value=self.repo):
            code = compose.code_source(self.config)
        self.assertEqual((code.host, code.release), (release, sha[:12]))
        service = self.service(code)
        self.assertIn(f"{release}:{compose.RELEASE_MOUNT}:ro", service["volumes"])
        self.assertEqual(service["environment"]["WB_RELEASE"], sha[:12])
        self.assertNotIn("WB_SOURCE_COMMIT", service["environment"])
        other = Path(self.folder.name) / "other"
        self.assertEqual(compose.code_source(self.config, other).release, "other")  # what wb deploy starts

    def test_with_no_release_the_checkout_is_read_in_place(self):
        from unittest import mock
        from wb import compose
        with mock.patch.object(compose, "repo_root", return_value=self.repo):
            code = compose.code_source(self.config)
        self.assertEqual((code.host, code.release, code.commit), (self.repo, "", git(self.repo, "rev-parse", "HEAD")))
        service = self.service(code)
        self.assertEqual(service["environment"]["WB_RELEASE"], "")
        self.assertEqual(service["environment"]["WB_SOURCE_COMMIT"], code.commit)
        with mock.patch.object(compose, "repo_root", return_value=None):
            self.assertIsNone(compose.code_source(self.config))
        self.assertFalse(any(compose.RELEASE_MOUNT in v for v in self.service(None)["volumes"]))


# -- wb deploy ------------------------------------------------------------------------------------------------------
class ContainerPass(unittest.TestCase):
    """The container half of the gate, read from CI's records on the host."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.base = Path(self.folder.name)
        self.repo = workbench_repo(self.base)
        self.sha = git(self.repo, "rev-parse", "HEAD")
        self.records = self.base / "out" / "ci" / "records"
        values = {"paths": {"out": str(self.base / "out")}, "modules": {"ci": {"projects_root": str(self.base),
                                     "projects": {"workbench": {"repo": "wb"}}}}}
        self.config = Config(values, self.base / "config")

    def tearDown(self):
        self.folder.cleanup()

    def test_a_tree_ci_has_not_passed_is_named_and_a_passed_one_names_its_run(self):
        from wb import deploy
        answer = deploy.container_pass(self.config, self.repo, self.sha)
        self.assertFalse(answer["passed"])
        self.assertIn("has not passed check", answer["reason"])
        run = self.records / "workbench" / "run-1"
        run.mkdir(parents=True)
        (run / "summary.json").write_text(json.dumps({
            "trees": {"workbench": git(self.repo, "rev-parse", "HEAD^{tree}")}, "treesChanged": False,
            "jobs": {"check": {"status": "passed"}}}), encoding="utf-8")
        answer = deploy.container_pass(self.config, self.repo, self.sha)
        self.assertEqual((answer["passed"], answer["project"], answer["required"], answer["runs"]),
                         (True, "workbench", ["check"], ["run-1"]))

    def test_a_gate_that_lists_a_host_check_needs_its_pass_as_well(self):
        from wb import deploy
        (self.repo / "project.toml").write_text(
            'schema = 1\ngate = ["generated", "core"]\n[project]\nname = "workbench"\n'
            '[checks.generated]\nsteps = [["{python}", "-c", "pass"]]\n'
            '[checks.core]\non = "host"\nsteps = [["{python}", "-c", "pass"]]\n', encoding="utf-8", newline="\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "a host check in the gate")
        sha, tree = git(self.repo, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "HEAD^{tree}")

        def ran(name, jobs):
            folder = self.records / "workbench" / name
            folder.mkdir(parents=True)
            (folder / "summary.json").write_text(json.dumps({
                "trees": {"workbench": tree}, "treesChanged": False,
                "jobs": {check: {"status": "passed"} for check in jobs}}), encoding="utf-8")

        ran("run-1", ["generated"])
        answer = deploy.container_pass(self.config, self.repo, sha)
        self.assertEqual((answer["passed"], answer["host"]), (False, ["core"]))  # the container half is not the gate
        self.assertIn("has not passed core", answer["reason"])
        ran("run-2", ["core"])                                         # ci.host-run's summary, beside ci.run's
        answer = deploy.container_pass(self.config, self.repo, sha)
        self.assertEqual((answer["passed"], answer["required"], answer["host"], answer["runs"]),
                         (True, ["generated", "core"], ["core"], ["run-1"]))

    def test_the_host_suite_runs_only_the_parts_no_host_run_passed_on_the_tree(self):
        """A host check (on = "host") that ci.host-run passed on this very tree, from a clean clone on this host, is
        not run again by a deploy; a failed one, or one of another tree, still is."""
        from unittest import mock
        from wb import deploy
        project = (
            'schema = 1\ngate = ["generated"]\n[project]\nname = "workbench"\n'
            '[checks.generated]\nsteps = [["{python}", "tests/run_all.py", "--part", "generated"]]\n'
            '[checks.core]\non = "host"\nsteps = [["{python}", "tests/run_all.py", "--part", "core"]]\n'
            '[checks.modules]\non = "host"\nsteps = [["{python}", "tests/run_all.py", "--part", "modules"]]\n')
        (self.repo / "project.toml").write_text(project, encoding="utf-8", newline="\n")
        (self.repo / "tests" / "run_all.py").write_text(
            'import sys\nPARTS = ("generated", "core", "modules", "engine")\nsys.exit(0)\n', encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "checks")
        sha, tree = git(self.repo, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "HEAD^{tree}")

        def ran(name, jobs, of=tree, changed=False):
            folder = self.records / "workbench" / name
            folder.mkdir(parents=True)
            (folder / "summary.json").write_text(json.dumps({"trees": {"workbench": of}, "treesChanged": changed,
                                                             "jobs": {check: {"status": status}
                                                                      for check, status in jobs.items()}}),
                                                 encoding="utf-8")

        ran("run-1", {"generated": "passed"})
        ran("run-2", {"core": "passed", "modules": "failed"})
        ran("run-3", {"modules": "passed"}, of="0" * 40)  # another tree's pass stands for nothing here
        ran("run-3b", {"modules": "passed"}, changed=True)  # nor one whose files changed while it ran
        self.assertEqual(deploy.host_passes(self.config, self.repo, sha),
                         {"checks": ["core", "modules"], "passed": ["core"], "runs": ["run-2"]})
        suites = []

        def suite(root, at, head, parts=None):
            suites.append(parts)
            return {"passed": True, "at": "now", "seconds": 1, **({"parts": parts} if parts else {})}

        deployed = {"tree": tree, "sha": sha, "head": False}
        passed = {"passed": True, "project": "workbench", "required": ["generated"], "runs": ["run-1"], "reason": None}
        with (mock.patch.object(deploy, "host_suite", side_effect=suite),
              mock.patch.object(deploy, "container_pass", return_value=passed)):
            records = {"tested": {}, "releases": []}
            self.assertTrue(deploy.gate(self.config, self.repo, deployed, records, None)[0])
            self.assertEqual(suites, [["generated", "modules", "engine"]])  # core passed on the host already
            ran("run-4", {"modules": "passed"})
            records = {"tested": {}, "releases": []}
            self.assertTrue(deploy.gate(self.config, self.repo, deployed, records, None)[0])
            self.assertEqual(suites[-1], ["generated", "engine"])
            self.assertEqual(records["tested"][tree]["host_runs"], ["run-2", "run-4"])
        self.assertEqual(deploy.suite_parts(self.repo, sha), ("generated", "core", "modules", "engine"))
        self.assertIsNone(deploy.suite_parts(self.repo, git(self.repo, "rev-parse", "HEAD~1")))  # none: run it whole

    def test_an_unregistered_checkout_has_no_records(self):
        from wb import deploy
        answer = deploy.container_pass(Config({}, self.base / "config"), self.repo, self.sha)
        self.assertFalse(answer["passed"])
        self.assertIn("not a registered project", answer["reason"])


class Deploy(unittest.TestCase):
    """wb deploy's decisions, with docker, the daemon and the host runner replaced: what is gated, what is built,
    what is started, and that the checkout never moves."""

    def setUp(self):
        from unittest import mock
        from wb import compose, deploy
        self.folder = tempfile.TemporaryDirectory()
        base = Path(self.folder.name)
        self.repo = workbench_repo(base)
        (base / "config").mkdir()
        (base / "config" / "workbench.toml").write_text("", encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"WB_CONFIG": str(base / "config"),
                                                "WB_RELEASES": str(base / "releases")})
        self.env.start()
        self.label = None
        self.built, self.started, self.suites = [], [], []
        self.passed = True

        def build(tag, tools=None, root=None):
            self.label = compose.inputs_digest(root, tools)
            self.built.append(root)
            return 0

        def up(config, wait=90, release=None):
            self.started.append(release)
            self.serving = releases.info(release)["commit"]
            return {"commit": self.serving}

        def suite(root, sha, head):
            self.suites.append((sha, head))
            return {"passed": True, "at": "now", "seconds": 0}

        client = mock.MagicMock()
        client.jobs.return_value = []
        client.health.side_effect = lambda: {"commit": self.serving, "host": {"commit": self.serving}}
        self.patches = [
            mock.patch.object(compose, "repo_root", return_value=self.repo),
            mock.patch.object(compose, "image_label", side_effect=lambda tag: self.label),
            mock.patch.object(compose, "build", side_effect=build),
            mock.patch.object(compose, "up", side_effect=up),
            mock.patch.object(compose, "down"),
            mock.patch.object(deploy, "container_pass", side_effect=lambda config, root, sha: {
                "passed": self.passed, "project": "workbench", "required": ["check"],
                "runs": ["run-1"] if self.passed else [], "reason": None if self.passed else "has not passed check"}),
            mock.patch.object(deploy, "host_suite", side_effect=suite),
            mock.patch.object(deploy, "Client", return_value=client),
            mock.patch.object(deploy, "_restart_host_runner", return_value="restarted"),
            mock.patch.object(deploy, "_host_runner_start", return_value=None),
            mock.patch.object(deploy, "_point_hooks"),
            mock.patch.object(deploy.time, "sleep"),
            mock.patch.object(deploy, "_refresh_stubs", side_effect=lambda cli: self.stubs.append(cli)),
        ]
        self.stubs = []
        for patch in self.patches:
            patch.start()
        from wb import config as wbconfig
        self.config = wbconfig.load(base / "config")

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        link = releases.current(self.config)
        if link.exists() or link.is_symlink():
            link.unlink()
        self.env.stop()
        self.folder.cleanup()

    def deploy(self, commit=None, override=None) -> int:
        import argparse
        import contextlib
        import io
        from wb import deploy
        with contextlib.redirect_stderr(io.StringIO()) as said:
            code = deploy.main(argparse.Namespace(commit=commit, override=override, wait="1s", now=False))
        self.said = said.getvalue()
        return code

    def test_a_python_only_deploy_builds_no_image_and_an_image_change_does(self):
        first = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.deploy(), 0, self.said)
        self.assertEqual(self.built, [releases.root(self.config) / first[:12]])  # no image yet: built, from the release
        python_only = change(self.repo, "sdk/python/wb/cli.py", "# two\n")
        self.assertEqual(self.deploy(), 0, self.said)
        self.assertEqual(len(self.built), 1, self.said)  # a restart on the new release, no build
        self.assertIn("no image build", self.said)
        self.assertEqual(self.started[-1], releases.root(self.config) / python_only[:12])
        self.assertEqual(releases.serving(self.config).name, python_only[:12])
        record = releases.info(releases.serving(self.config))
        self.assertEqual((record["ci"]["passed"], record["ci"]["runs"], record["tests"]["passed"]),
                         (True, ["run-1"], True))  # both halves of the gate, in RELEASE.json
        image_change = change(self.repo, "image/Dockerfile", DOCKERFILE + "# a new layer\n")
        self.assertEqual(self.deploy(), 0, self.said)
        self.assertEqual(self.built[-1], releases.root(self.config) / image_change[:12])
        records = json.loads((Path(self.config.folder) / "run" / "deploys.json").read_text(encoding="utf-8"))
        self.assertEqual([r["image"]["built"] for r in records["releases"]], [True, False, True])

    def test_the_hook_stubs_are_refreshed_with_the_new_releases_cli(self):
        self.assertEqual(self.deploy(), 0, self.said)
        self.assertEqual(self.stubs, [releases.cli_command(self.config)])

    def test_refreshing_the_stubs_says_what_the_release_did_and_never_fails_the_deploy(self):
        from wb import deploy
        from unittest import mock
        self.patches[-1].stop()  # the real step
        try:
            folder = Path(self.folder.name)
            said = []
            for name, script in (("new", 'echo "hooks: 3 stubs refreshed in riven (pre-commit, commit-msg, '
                                         f'pre-push)"\necho "$@" > "{folder / "args"}"\n'),
                                 ("old", 'echo "wb: error: unrecognized arguments: --stubs" >&2\nexit 2\n')):
                cli = folder / f"{name}-wb"
                cli.write_text("#!/bin/sh\n" + script, encoding="utf-8")
                cli.chmod(0o755)
                with mock.patch.object(deploy, "_say", side_effect=said.append):
                    deploy._refresh_stubs(str(cli))
            self.assertEqual((folder / "args").read_text(encoding="utf-8").strip(), "setup --stubs")
            self.assertEqual(said[0], "hooks: 3 stubs refreshed in riven (pre-commit, commit-msg, pre-push)")
            self.assertEqual(said[1], "hooks: wb setup --stubs did not finish (wb: error: unrecognized arguments: "
                                      "--stubs); `wb doctor` names a stale stub")
        finally:
            self.patches[-1].start()

    def test_a_tree_without_a_container_pass_is_not_deployed(self):
        self.passed = False
        self.assertEqual(self.deploy(), 1)
        self.assertIn("container pass is missing", self.said)
        self.assertEqual((self.built, self.started, self.suites), ([], [], []))
        self.assertIsNone(releases.serving(self.config))

    def test_an_override_skips_the_gate_and_is_recorded(self):
        self.passed = False
        self.assertEqual(self.deploy(override="fixing the gate itself"), 0, self.said)
        self.assertEqual(self.suites, [])
        record = releases.info(releases.serving(self.config))
        self.assertEqual(record["override"], "fixing the gate itself")
        self.assertFalse(record["ci"]["passed"])

    def test_commit_deploys_an_export_and_never_switches_the_checkout(self):
        old = git(self.repo, "rev-parse", "HEAD")
        head = change(self.repo, "sdk/python/wb/cli.py", "# two\n")
        (self.repo / "sdk" / "python" / "wb" / "cli.py").write_text("# uncommitted\n", encoding="utf-8")
        status = git(self.repo, "status", "--porcelain")
        self.assertEqual(self.deploy(commit=old[:8]), 0, self.said)  # a dirty checkout does not stop --commit
        self.assertEqual((git(self.repo, "rev-parse", "HEAD"), git(self.repo, "branch", "--show-current")),
                         (head, "main"))
        self.assertEqual(git(self.repo, "status", "--porcelain"), status)
        release = releases.serving(self.config)
        self.assertEqual(release.name, old[:12])
        self.assertEqual((release / "sdk" / "python" / "wb" / "cli.py").read_text(encoding="utf-8"), "# one\n")
        self.assertEqual(self.suites, [(old, False)])  # the host suite ran on the export, not the checkout
        self.assertEqual(self.deploy(commit="no-such-commit"), 2)
        self.assertIn("is not a commit", self.said)

    def test_the_host_suite_of_a_commit_runs_in_a_clone_of_it(self):
        from wb import deploy
        from unittest import mock
        self.patches[6].stop()  # the real host suite
        try:
            passing = git(self.repo, "rev-parse", "HEAD")
            failing = change(self.repo, "tests/run_all.py", "import sys\nsys.exit(1)\n")
            self.assertTrue(deploy.host_suite(self.repo, passing, head=False)["passed"])
            self.assertFalse(deploy.host_suite(self.repo, failing, head=False)["passed"])
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), failing)
            self.assertEqual(git(self.repo, "status", "--porcelain"), "")
            # the clone's suite imports the clone's code, though PYTHONPATH names the checkout's (as bin/wb sets it)
            own = change(self.repo, "tests/run_all.py",
                         "import importlib.util, os, sys\n"
                         "spec = importlib.util.find_spec('wb')\n"
                         "here = os.path.realpath(os.getcwd())\n"
                         "sys.exit(0 if os.path.realpath(spec.origin).startswith(here + os.sep) else 3)\n")
            checkout = os.pathsep.join(str(self.repo / p) for p in ("sdk/python", "core", "host"))
            with mock.patch.dict(os.environ, {"PYTHONPATH": checkout}):
                self.assertTrue(deploy.host_suite(self.repo, own, head=False)["passed"])
        finally:
            self.patches[6].start()


# -- wb setup: the shim on PATH and the first release ---------------------------------------------------------------
class Restart(unittest.TestCase):
    """wb restart, with the same fakes as Deploy (no docker, no daemon, no host runner): it drains, restarts the
    release already in service and the host runner, and records one line; no gate, no build, no new release."""

    setUp, tearDown, deploy = Deploy.setUp, Deploy.tearDown, Deploy.deploy

    def restart(self, wait="0s", now=False) -> int:
        import argparse
        import contextlib
        import io
        from wb import deploy
        with contextlib.redirect_stderr(io.StringIO()) as said:
            code = deploy.restart(argparse.Namespace(wait=wait, now=now))
        self.said = said.getvalue()
        return code

    def client(self):
        from wb import deploy
        return deploy.Client.return_value

    def records(self) -> dict:
        return json.loads((Path(self.config.folder) / "run" / "deploys.json").read_text(encoding="utf-8"))

    def drains(self) -> list:
        return [c.args[2] for c in self.client().request.call_args_list if c.args[:2] == ("POST", "/v1/drain")]

    def in_service(self):
        """A deploy first, so a release is in service; then what the deploy did is forgotten."""
        from wb import compose, deploy
        self.assertEqual(self.deploy(), 0, self.said)
        release = releases.serving(self.config)
        self.built.clear(), self.started.clear(), self.suites.clear(), self.stubs.clear()
        for fake in (compose.down, deploy._restart_host_runner, deploy._point_hooks, self.client().request):
            fake.reset_mock()
        return release

    def test_it_drains_then_restarts_the_release_in_service_with_no_gate_build_or_release(self):
        from wb import compose, deploy
        release = self.in_service()
        made = sorted(path.name for path in releases.root(self.config).iterdir())
        self.passed = False  # a gate would refuse now: none is asked
        self.assertEqual(self.restart(), 0, self.said)
        self.assertEqual(self.drains(), [{"on": True}])
        self.assertEqual(compose.down.call_count, 1)
        self.assertEqual(self.started, [release])  # the same release, up again
        self.assertEqual(deploy._restart_host_runner.call_count, 1)
        self.assertEqual((self.built, self.suites, self.stubs), ([], [], []))  # no image, no suite, hooks untouched
        deploy._point_hooks.assert_not_called()
        self.assertEqual(sorted(path.name for path in releases.root(self.config).iterdir()), made)
        self.assertEqual(releases.serving(self.config), release)
        records = self.records()
        self.assertEqual(len(records["releases"]), 1)  # what wb gc reads of the deploys is left alone
        line = records["restarts"][-1]
        self.assertEqual((line["release"], line["commit"], line["now"], line["cut"], line["problems"]),
                         (release.name, releases.info(release)["commit"], False, [], []))
        self.assertIn(f"restarting the daemon and the host runner on release {release.name}", self.said)
        self.assertTrue(all(row.startswith("wb restart: ") for row in self.said.splitlines()), self.said)

    def test_a_job_still_running_after_the_wait_stops_it_and_lifts_the_drain(self):
        from wb import compose
        self.in_service()
        self.client().jobs.return_value = [{"job": "j_tour", "command": "lab.tour"}]
        self.assertEqual(self.restart(), 1, self.said)
        self.assertEqual(self.drains(), [{"on": True}, {"on": False}])
        self.assertIn("still running, so nothing was restarted: j_tour lab.tour; restart later, wait longer with "
                      "--wait, or cut them with --now", self.said)
        compose.down.assert_not_called()
        self.assertEqual(self.started, [])
        self.assertNotIn("restarts", self.records())  # nothing happened, so nothing is recorded

    def test_now_skips_the_drain_and_names_the_jobs_it_cuts(self):
        self.in_service()
        self.client().jobs.return_value = [{"job": "j_tour", "command": "lab.tour"}]
        self.assertEqual(self.restart(now=True), 0, self.said)
        self.assertEqual(self.drains(), [])
        self.client().job.assert_not_called()  # cut by the restart itself, not cancelled one by one
        self.assertIn("--now: no drain; the restart cuts 1 running job(s): j_tour lab.tour", self.said)
        line = self.records()["restarts"][-1]
        self.assertEqual((line["now"], line["cut"]), (True, ["j_tour"]))

    def test_a_host_runner_on_another_commit_is_a_problem_and_is_recorded(self):
        from wb import deploy
        release = self.in_service()
        deploy._host_runner_start.return_value = str(releases.current(self.config) / "bin" / "wb")
        self.client().health.side_effect = lambda: {"commit": self.serving, "host": {"commit": "f" * 40}}
        self.assertEqual(self.restart(), 3, self.said)
        problems = self.records()["restarts"][-1]["problems"]
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith("the host runner runs ffffff"), problems)
        self.assertNotIn("host install", self.said)  # its unit starts the release link: nothing to point
        self.assertEqual(releases.serving(self.config), release)

    def test_a_daemon_that_does_not_come_back_is_recorded(self):
        from unittest import mock
        from wb import compose
        self.in_service()
        with mock.patch.object(compose, "up", side_effect=compose.ComposeError("no engine")):
            self.assertEqual(self.restart(), 3, self.said)
        self.assertIn("the daemon did not come back: no engine", self.said)
        self.assertEqual(self.records()["restarts"][-1]["problems"], ["the daemon did not come back: no engine"])

    def test_with_no_release_in_service_it_restarts_what_wb_up_starts(self):
        from unittest import mock
        from wb import compose
        self.serving = "c" * 40
        with mock.patch.object(compose, "up", side_effect=lambda config, wait=90, release=None:
                               self.started.append(release) or {"commit": self.serving}):
            self.assertEqual(self.restart(), 0, self.said)
        self.assertEqual(self.started, [None])  # compose.up's own choice: the checkout, read in place
        self.assertIn("this checkout (no release is in service)", self.said)
        line = self.records()["restarts"][-1]
        self.assertEqual((line["release"], line["commit"], line["problems"]), (None, "c" * 40, []))

    def test_a_wait_that_is_no_duration_is_refused_before_anything_runs(self):
        from wb import compose
        self.assertEqual(self.restart(wait="soon"), 2)
        self.assertIn("--wait takes a duration", self.said)
        compose.down.assert_not_called()
        self.assertEqual(self.drains(), [])


class Setup(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        self.folder = tempfile.TemporaryDirectory()
        self.base = Path(self.folder.name)
        self.repo = workbench_repo(self.base)
        self.bin = self.base / "bin"
        self.env = mock.patch.dict(os.environ, {"WB_RELEASES": str(self.base / "releases"), "WB_BIN": str(self.bin)})
        self.env.start()
        self.config = Config({}, self.base / "config")

    def tearDown(self):
        link = releases.current(self.config)
        if link.exists() or link.is_symlink():
            link.unlink()
        self.env.stop()
        self.folder.cleanup()

    def install(self, path_value: str = "") -> tuple[int, str]:
        import contextlib
        import io
        from unittest import mock
        from wb import setup
        with mock.patch.dict(os.environ, {"PATH": path_value}), contextlib.redirect_stdout(io.StringIO()) as out:
            code = setup.install_shims(self.config)
        return code, out.getvalue()

    def test_the_shim_runs_the_release_in_service_and_path_is_only_ever_printed(self):
        from wb import setup
        code, said = self.install()
        self.assertEqual(code, 0)
        target = releases.current(self.config) / "bin"
        names = sorted(p.name for p in self.bin.iterdir())
        self.assertEqual(names, ["wb"])
        for path in self.bin.iterdir():
            text = path.read_text(encoding="utf-8")
            self.assertIn(setup.SHIM_MARKER, text)
            self.assertTrue(str(target) in text or target.as_posix() in text, text)
        self.assertIn("does not change PATH", said)
        self.assertIn(setup.path_command(self.bin), said)  # the exact command, for the person to run
        self.assertIn(str(self.bin), setup.path_command(self.bin))
        code, said = self.install(str(self.bin))
        self.assertEqual((code, said.count("not on PATH")), (0, 0))  # on PATH: nothing to print
        self.assertIn("keep (already the shim)", [s["action"] for s in setup.shim_steps(self.config)])

    def test_another_file_named_wb_is_never_overwritten(self):
        self.bin.mkdir()
        (self.bin / "wb").write_text("someone else's\n", encoding="utf-8")
        code, said = self.install()
        self.assertEqual(code, 1)
        self.assertIn("another file", said)
        self.assertEqual((self.bin / "wb").read_text(encoding="utf-8"), "someone else's\n")

    def test_a_machine_with_no_release_gets_a_bootstrap_release_from_the_clone(self):
        from unittest import mock
        from wb import deploy, setup
        sha = git(self.repo, "rev-parse", "HEAD")
        answer = {"passed": False, "project": "workbench", "required": ["check"], "runs": [], "reason": "untested"}
        with mock.patch.object(setup, "REPO", self.repo), \
                mock.patch.object(deploy, "container_pass", return_value=answer):
            steps = setup.release_step(self.config)
            self.assertIn(f"make the first from {sha[:12]} (marked bootstrap)", steps["action"])
            made = setup.bootstrap(self.config)
            self.assertEqual(made["release"].name, sha[:12])
            self.assertEqual(releases.serving(self.config), made["release"])
            record = releases.info(made["release"])
            self.assertEqual((record["bootstrap"], record["commit"], record["ci"]["reason"]), (True, sha, "untested"))
            self.assertIsNone(setup.bootstrap(self.config))  # one release is enough; wb deploy makes the rest
            self.assertIn("in service", setup.release_step(self.config)["action"])
        self.assertTrue(setup.cli_command(self.config).endswith("/bin/wb"))


class Nightly(unittest.TestCase):
    """Retention and the backup run each night from the release in service: setup installs a timer for each, and the
    backup keeps only its newest runs, touching nothing else."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.base = Path(self.folder.name)
        self.config = Config({}, self.base / "config")
        self.addCleanup(self.folder.cleanup)
        from unittest import mock
        environment = mock.patch.dict(os.environ, {"WB_RELEASES": str(self.base / "releases")})
        environment.start()
        self.addCleanup(environment.stop)

    def test_each_night_runs_retention_then_the_backup_from_the_release_in_service(self):
        from wb import nightly
        lines = [nightly.line(self.config, task) for task in nightly.TASKS]
        self.assertEqual(len(lines), 2)
        current = str(releases.current(self.config))
        self.assertTrue(all(current in line for line in lines), lines)
        self.assertTrue(lines[0].endswith("gc --nightly") and lines[1].endswith("backup"), lines)

    def test_setup_installs_each_timer_the_user_lacks_and_undo_removes_them(self):
        import subprocess
        from unittest import mock
        from wb import nightly
        home = self.base / "home"
        folder = nightly.units_folder(home)
        folder.mkdir(parents=True)
        (folder / "wb-gc.timer").write_text("old", encoding="utf-8")  # one is installed already
        calls = []

        def systemctl(argv, **_):
            calls.append(argv[2:])
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(nightly.subprocess, "run", side_effect=systemctl):
            actions = [step["action"] for step in nightly.steps(self.config, home)]
            self.assertEqual(actions[0], "keep (installed)")
            self.assertTrue(actions[1].startswith("install the timer wb-backup.timer"), actions)
            said = []
            self.assertEqual(nightly.install(self.config, say=said.append, home=home), 0)
            self.assertIn(["enable", "--now", "wb-gc.timer"], calls)
            timer = (folder / "wb-gc.timer").read_text(encoding="utf-8")  # rewritten to the release's path
            self.assertIn("OnCalendar=*-*-* 03:31:00", timer)
            self.assertIn("Persistent=true", timer)
            service = (folder / "wb-backup.service").read_text(encoding="utf-8")
            self.assertIn(f"ExecStart={releases.current(self.config) / 'bin' / 'wb'} backup", service)
            nightly.remove(say=said.append, home=home)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), [])
            self.assertIn(["disable", "--now", "wb-backup.timer"], calls)

    def test_a_backup_keeps_its_newest_runs_and_nothing_else_is_touched(self):
        from wb import backup
        root = self.base / "wb-backup"
        for n in range(5):
            made = root / f"2026112{n}-030000"
            made.mkdir(parents=True)
            (made / "manifest.json").write_text("{}", encoding="utf-8")
        (root / "2026-11-23").mkdir()  # a folder someone named by hand
        (root / "20261120-040000").mkdir()  # named like one, without its manifest: not one it made
        gone = backup.prune(root, keep=3)
        self.assertEqual([p.name for p in gone], ["20261120-030000", "20261121-030000"])
        self.assertEqual(sorted(p.name for p in root.iterdir()),
                         ["2026-11-23", "20261120-040000", "20261122-030000", "20261123-030000", "20261124-030000"])
        self.assertEqual(backup.prune(root, keep=3), [])


if __name__ == "__main__":
    unittest.main()
