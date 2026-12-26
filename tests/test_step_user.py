"""A check's steps run as a user of their own: where the container's secrets are found, when ci.run asks for a step
user, and, in a throwaway container of Workbench's image with this checkout's entrypoint, that a step reads no secret
or token, cannot write Workbench's state, the tree's .git or what Gradle runs, can write its tree and home, and is
still stopped when Workbench stops it."""

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO  # noqa: E402

for folder in ("modules/tools", "modules/build", "modules/lab", "modules/ci", "host"):
    sys.path.insert(0, str(REPO / folder))

from wb import config as wbconfig  # noqa: E402
from wb import deployment  # noqa: E402
from wb_ci import commands as ci  # noqa: E402
from wb_core import settings  # noqa: E402

IMAGE = os.environ.get("WB_STEP_TEST_IMAGE", "wb-core:dev")
PROBE = REPO / "tests" / "step_probe"


class SecretsFolder(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_the_compose_files_folder_wins_then_the_private_one_then_the_old(self):
        new, old = self.root / "new", self.root / "old"
        new.mkdir()
        old.mkdir()
        (old / "only_old").write_text("o", encoding="ascii")
        (new / "wb_token").write_text("n", encoding="ascii")
        with mock.patch.dict(os.environ, {"WB_SECRETS_DIR": str(new)}), \
                mock.patch.object(settings, "OLD_SECRETS_DIR", old):
            self.assertEqual(settings.secrets_dir(), new)
            self.assertEqual(settings.mounted_secret("wb_token"), new / "wb_token")
            # a compose file from before the private folder mounted it under /run/secrets
            self.assertEqual(settings.mounted_secret("only_old"), old / "only_old")
            self.assertIsNone(settings.mounted_secret("nowhere"))


class StepUser(unittest.TestCase):
    def test_only_the_containers_entrypoint_makes_steps_run_as_a_user_of_their_own(self):
        from wb_core import steps
        self.addCleanup(setattr, steps, "_taken", None)
        steps._taken = None
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in ("WB_STEP_UID", "WB_STEP_UIDS", "WB_STEP_GID", "WB_STEPS_DIR"):
                os.environ.pop(key, None)
            self.assertIsNone(ci._step_user())
        with mock.patch.dict(os.environ, {"WB_STEP_UID": "1100", "WB_STEP_GID": "1100", "WB_STEPS_DIR": "/s"}):
            os.environ.pop("WB_STEP_UIDS", None)
            self.assertEqual(ci._step_user(), steps.StepUser(1100, 1100, Path("/s"), 1100))


def _store_gradle() -> Path | None:
    """A Gradle distribution for the part of the check that runs Gradle as step users: WB_STEP_TEST_GRADLE, else the
    newest in this machine's Store (the paths config's out, then store/gradle), else none, and that part is skipped."""
    named = os.environ.get("WB_STEP_TEST_GRADLE")
    if named:
        return Path(named)
    try:
        out = tomllib.loads((wbconfig.default_folder() / "paths.toml").read_text(encoding="utf-8")).get("out")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    found = sorted(Path(out).glob("store/gradle/*/*/bin/gradle")) if out else []
    return found[-1].parent.parent if found else None


def _container_ready() -> str | None:
    if os.environ.get("WB_STEP_TEST") == "0":
        return "WB_STEP_TEST=0"
    command = deployment.engine_cli()
    if shutil.which(command[0]) is None:
        return f"no {command[0]}"
    try:
        if subprocess.run([*command, "image", "inspect", IMAGE], capture_output=True, timeout=60).returncode != 0:
            return f"no image {IMAGE}"
    except (OSError, subprocess.TimeoutExpired):
        return "docker does not answer"
    return None


@unittest.skipIf(_container_ready(), f"the step-user check needs docker and Workbench's image: {_container_ready()}")
class InTheContainer(unittest.TestCase):
    """Workbench's image with this checkout's entrypoint and code, never the running Workbench: made-up secrets laid
    out as the compose file lays them, a stand-in daemon (step_probe/daemon_side.py) and a hostile step (step.py)."""

    def test_a_step_reaches_no_secret_and_writes_only_its_tree_and_home(self):
        root = Path(tempfile.mkdtemp(prefix="wb-step-user-"))
        self.addCleanup(shutil.rmtree, root, True)
        markers = {name: "wbprobe-" + secrets.token_hex(12) for name in ("wb_token", "vast_api_key", "config_token",
                                                                         "config_secret", "state")}
        for name in ("wb_token", "vast_api_key"):
            (root / name).write_text(markers[name], encoding="ascii")
        config = root / "config"
        (config / "run").mkdir(parents=True)
        (config / "secrets").mkdir()
        (config / "run" / "token").write_text(markers["config_token"], encoding="ascii")
        (config / "secrets" / "release_mirror_secret").write_text(markers["config_secret"], encoding="ascii")
        path = str
        gradle = _store_gradle()
        gradle_args = ["-v", f"{path(gradle)}:/gradle:ro", "-e", "PROBE_GRADLE=/gradle/bin/gradle"] if gradle else []
        # --init as the compose file has it (init: true): something reaps what a stopped step leaves
        args = [*deployment.engine_cli(), "run", "--rm", "--init", "--name", f"wb-step-user-{secrets.token_hex(4)}",
                "-e", "WB_CODE_SCRIPT=/probe/code-stub.sh", "-e", f"PROBE_MARKERS={','.join(markers.values())}",
                "-e", f"PROBE_STATE_MARKER={markers['state']}",
                "-e", "WB_SECRETS_DIR=/run/wb/secrets", "-e", "WB_CONFIG=/run/wb/config",
                "-v", f"{path(root / 'wb_token')}:/run/wb/secrets/wb_token:ro",
                "-v", f"{path(root / 'vast_api_key')}:/run/wb/secrets/vast_api_key:ro",
                "-v", f"{path(config)}:/run/wb/config:ro",
                "-v", f"{path(REPO)}:/src:ro", "-v", f"{path(PROBE)}:/probe:ro", *gradle_args,
                "--entrypoint", "sh", IMAGE, "/src/image/entrypoint.sh", "python3", "/probe/daemon_side.py"]
        done = subprocess.run(args, capture_output=True, text=True, timeout=600)
        line = next((l for l in reversed(done.stdout.splitlines()) if l.startswith("{")), None)
        self.assertIsNotNone(line, done.stdout[-2000:] + done.stderr[-2000:])
        report = json.loads(line)
        step = report["step"]
        context = json.dumps(report, indent=1)
        # Workbench: its uid, only the capabilities that start and stop a step, and the step group
        self.assertEqual((report["uid"], report["cap_eff"]), (1000, "00000000000000e0"), context)
        # this job's user is the pool's first, with a group of its own and the common step group
        self.assertEqual(report["step_user"], [1101, 1101, 1100], context)
        self.assertTrue({1100, 1101, 1102}.issubset(report["groups"]), context)
        # the step: its own user, nothing to regain, no secret anywhere it can read
        self.assertEqual((step["uid"], step["gid"], step["groups"]), (1101, 1101, [1100]), context)
        self.assertEqual((step["cap_eff"], step["no_new_privs"]), ("0000000000000000", "1"), context)
        self.assertEqual(step["secrets_found"], [], context)
        for reach in ("lists_private", "lists_etc_wb", "lists_run_secrets"):
            self.assertFalse(step[reach], f"{reach}: {context}")
        for denied in ("writes_state", "writes_git_config", "writes_git_hook", "writes_gradle_init",
                       "writes_gradle_properties", "replaces_gradle_init", "writes_shared_gradle"):
            self.assertFalse(step[denied], f"{denied}: {context}")
        for allowed in ("writes_tree", "writes_tracked", "writes_home", "writes_gradle_home"):
            self.assertTrue(step[allowed], f"{allowed}: {context}")
        # the job's user has a Gradle home of its own, Workbench's and sticky, in the area beside the shared home
        self.assertEqual(report["gradle_home"], "/var/lib/wb/cache/gradle-steps/1101", context)
        self.assertEqual(report["gradle_home_mode"], "0o3770", context)
        # Workbench's state: passed through, never listed; what the daemon writes later in its private folders and the
        # install id it makes stay its own, while the release's tools still import
        self.assertEqual((report["state_mode"], report["install_id_mode"]), ("0o711", "0o600"), context)
        for denied in ("lists_state", "lists_jobs", "lists_logs", "reads_db", "reads_job_output", "reads_install_id"):
            self.assertFalse(step[denied], f"{denied}: {context}")
        self.assertTrue(step["imports_release_tools"], context)
        # the pin cache stays Workbench's: a step adds to its view of it, and only a file whose bytes are its name's
        # is taken into the cache, as Workbench's own; a forged name, a link and a swapped held pin are not
        held, fetched = (hashlib.sha256(data).hexdigest() for data in (b"held", b"fetched"))
        self.assertFalse(step["writes_pin_cache"], context)
        for allowed in ("reads_held_pin", "adds_pin", "adds_forged_pin", "swaps_held_pin"):
            self.assertTrue(step[allowed], f"{allowed}: {context}")
        self.assertEqual(report["pin_view_mode"], "0o2770", context)
        self.assertEqual(report["pins_kept"], [fetched], context)
        self.assertEqual(report["pins_held"], {held: ["held", 1000], fetched: ["fetched", 1000]}, context)
        # Workbench still reads the tree with git afterwards (its .git untouched), and stops a step that runs on
        self.assertIn("README.md", report["git_status_after"], context)
        self.assertLess(report["stop_seconds"], 10, context)
        self.assertEqual(report["sleeps_left"], [], context)
        # Workbench's own git reads no global config from the steps' home; without the guard the planted one runs
        # as Workbench, which shows the probe would catch it
        self.assertTrue(report["fsmonitor_planted"], context)
        self.assertFalse(report["fsmonitor_ran_guarded"], context)
        self.assertTrue(report["fsmonitor_ran_unguarded"], context)
        self.assertEqual(report["fsmonitor_ran_as"], 1000, context)
        # a project's Python environment: built by the step user, then Workbench's, run by the step user, never changed
        self.assertEqual((report["env_owner"], report["env_python_owner"]), (1000, 1000), context)
        self.assertTrue(report["env_runs_as_step"], context)
        self.assertFalse(report["env_writable_by_step"], context)
        self.assertTrue(report["env_ready"], context)
        # {run_dir}: the steps write in a folder of the run's own (ci._steps_run_folder), never in the records, which stay
        # Workbench's; the engine copies what they left there at the run's end
        self.assertEqual(report["run_dir_status"], "ok", context)
        self.assertEqual(report["run_dir_folder_mode"], "0o2770", context)
        self.assertEqual(report["run_dir_kept"], "baked", context)
        self.assertEqual(report["run_dir_writes_records"], [False, False], context)
        self.assertEqual(report["run_dir_summary_ours"], "probe-run", context)
        # probe and the world sampler, run for real with a job's folders under the closed jobs/: the step user gets what it
        # reads in the steps' area (before, the probe could not load its own class and the sampler its windows file)
        self.assertTrue(report["probe_passed"], context)
        self.assertEqual(report["probe_why"], ["passed"], context)
        self.assertFalse(report["probe_area_left"], context)
        self.assertRegex(report["sampler_said"], r"uid=11\d\d READ-WINDOWS", context)  # a step user, never Workbench
        # a second run has a user of its own, and the first run's steps cannot touch its tree, home or folder
        self.assertEqual(report["other_user"], [1102, 1102, 1100], context)
        first, second = report["cross_from_first"], report["cross_from_second"]
        for denied in ("writes_other_tree", "writes_other_tracked", "writes_other_home", "renames_other_run",
                       "lists_runs"):
            self.assertFalse(first[denied], f"{denied}: {context}")
        self.assertTrue(second["writes_own_tree"], context)
        self.assertFalse(first["writes_own_tree"], context)  # the same write as the first run's user: refused
        # a user given back with something still running as it: the next run takes it and stops that first
        self.assertEqual(report["reused_uid"], 1102, context)
        self.assertTrue(report["leftover_stopped"], context)
        # Gradle itself, when this machine has the set's Gradle: two users of the pool build in turn, each in its own
        # home, the shared one their read-only dependency cache; in the shared home (Workbench's, and read-only to
        # steps) the step user's Gradle cannot start, as no container build could while steps used it
        if gradle is None:
            self.skipTest("no Gradle distribution (WB_STEP_TEST_GRADLE, or the Store's): Gradle as step users not run")
        builds = report["gradle"]
        self.assertEqual(report["gradle_users"][0], 1101, context)
        self.assertNotEqual(report["gradle_users"][1], 1101, context)
        for run in ("first", "second", "first_again"):
            self.assertEqual(builds[run][0], 0, f"{run}: {context}")
        self.assertNotEqual(builds["first_in_shared_home"][0], 0, context)
        self.assertEqual(report["gradle_ro_cache"], {"GRADLE_RO_DEP_CACHE": "/var/lib/wb/cache/gradle/caches"}, context)


if __name__ == "__main__":
    unittest.main()
