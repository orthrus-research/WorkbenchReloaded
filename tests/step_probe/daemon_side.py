"""Workbench's side of the step-user check, run in a throwaway container after image/entrypoint.sh has dropped to
Workbench's uid: it lays out a clean tree and a home as ci.run does, runs step.py as the step user through the actions
engine, and stops a long step, then prints what it saw as one JSON line."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

SRC = Path("/src")
for folder in ("modules/tools/src", "modules/tools", "modules/ci", "modules/build", "modules/lab", "core", "sdk/python"):
    sys.path.insert(0, str(SRC / folder))

from orthrus_tools import actions  # noqa: E402
from wb_ci import commands as ci  # noqa: E402


def status(name: str) -> str:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(name + ":"):
            return line.split(":", 1)[1].strip()
    return ""


def status_of(pid: str) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return "gone"


report = {"uid": os.getuid(), "cap_eff": status("CapEff"), "groups": sorted(os.getgroups())}
user = ci._step_user()  # this job's user of the pool, as ci.run takes it
report["step_user"] = [user.uid, user.gid, user.group] if user else None
if user is None:
    print(json.dumps(report))
    sys.exit(0)
from wb_core import steps as step_users  # noqa: E402

uid, gid, steps, engine_user = user.uid, user.gid, user.area, user.engine_user
work = step_users.passage(steps / "trees", user) / "probe-j1"
tree = work / "Probe"
tree.mkdir(parents=True)
os.chown(work, -1, gid)
os.chmod(work, 0o2750)
git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(tree)]
subprocess.run([*git, "init", "-q"], check=True)
(tree / "README.md").write_text("probe\n")
subprocess.run([*git, "add", "-A"], check=True)
subprocess.run([*git, "commit", "-q", "-m", "probe"], check=True)
ci._open_to_steps(tree, gid)
# The Gradle home, as ci.run makes it before any step runs: the shared home laid out as a live one is, everything in
# it Workbench's (its daemon folder too, which Gradle sets to 700 and only an owner may), and the job's user given a
# home of its own by _gradle_home, with what Gradle runs from it Workbench's and closed to steps
from wb_core.module import Context as GradleContext  # noqa: E402

shared_gradle = Path("/var/lib/wb/cache/gradle")
(shared_gradle / "daemon" / "9.8.1").mkdir(parents=True, exist_ok=True)
(shared_gradle / "caches" / "modules-2").mkdir(parents=True, exist_ok=True)
ci._serve_repository = lambda ctx, home: {}  # toolchain's rescue repository is not this check's


def gradle_ctx() -> GradleContext:
    return GradleContext({"job": "jgradle", "command": "run", "module": "ci", "machine": "container",
                          "work": "/tmp/jgradle/work", "out": "/tmp/jgradle/out", "module_config": {},
                          "jdks": {"26": "/opt/jdk/26"}}, lambda *a, **k: None)


def gradle_home_of(who) -> Path:
    """The Gradle home _gradle_home gives ``who``, as the job that took that user would get it."""
    taken = step_users._taken
    step_users._taken = who
    try:
        return ci._gradle_home(gradle_ctx())[0]
    finally:
        step_users._taken = taken


gradle_home = gradle_home_of(user)
report["gradle_home"] = str(gradle_home)
report["gradle_home_mode"] = oct(gradle_home.stat().st_mode & 0o7777)
home = step_users.passage(steps / "homes", user) / "probe-j1"
home.mkdir(parents=True)
os.chown(home, -1, gid)
os.chmod(home, 0o2770)

# Workbench's state as the daemon fills it after the entrypoint closed it: files it writes later, with its ordinary
# umask, in the folders the entrypoint made private, the install id made as the service makes it, and a release copy
# whose tools the steps import
state = Path("/var/lib/wb")
secret = os.environ["PROBE_STATE_MARKER"]
for name in ("db", "logs"):
    (state / name).mkdir(exist_ok=True)  # as the daemon makes them when the entrypoint has not
(state / "db" / "wb.sqlite").write_text(secret)
(state / "jobs" / "j0" / "out").mkdir(parents=True)
(state / "jobs" / "j0" / "out" / "result.txt").write_text(secret)
(state / "logs" / "wb.log").write_text(secret)
from wb_core import service  # noqa: E402

(state / "install-id").unlink(missing_ok=True)
service._install_id(state)
report["install_id_mode"] = oct((state / "install-id").stat().st_mode & 0o777)
tools = state / "releases" / "probe-release" / "modules" / "tools" / "src"
tools.mkdir(parents=True)
(tools / "probe_tool.py").write_text("VALUE = 42" + chr(10))
report["state_mode"] = oct(state.stat().st_mode & 0o777)

# The pin cache is Workbench's and closed to steps: the run's steps get a view of it that they may add to
# (ci._pin_view), and what they added is taken into the cache once its bytes are its name's (ci._keep_pins)
import hashlib  # noqa: E402

pins = Path("/tmp/probe-pins")
pins.mkdir(mode=0o755)
held_pin = hashlib.sha256(b"held").hexdigest()
(pins / held_pin).write_bytes(b"held")
pin_view = ci._pin_view(pins, home.with_name(home.name + ".pins"), user)
report["pin_view_mode"] = oct(pin_view.stat().st_mode & 0o7777)

log = Path("/tmp/probe-step.log")
env = {"HOME": str(home), "PATH": os.environ["PATH"], "PROBE_MARKERS": os.environ["PROBE_MARKERS"],
       "PROBE_TREE": str(tree), "PROBE_HOME": str(home), "PYTHONPATH": str(tools), "PROBE_GRADLE_HOME": str(gradle_home),
       "PROBE_PINS": str(pins), "WB_PIN_CACHE": str(pin_view), "PROBE_PIN_HELD": held_pin}
code = actions.run_step(["python3", "/probe/step.py"], log, tree, env, base={}, stop=threading.Event(),
                        user=engine_user)[0]
lines = log.read_text().splitlines()
report["step_exit"] = code
report["step"] = json.loads(next((l for l in reversed(lines) if l.startswith("{")), "{}"))
report["pins_kept"] = ci._keep_pins(pin_view, pins)
report["pins_held"] = {entry.name: [entry.read_bytes().decode(), entry.stat().st_uid] for entry in sorted(pins.iterdir())}

# Workbench, as its own uid, still reads git in the tree the step wrote, and the step could not change .git
report["git_status_after"] = subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True).stdout

# Workbench stops a step that runs on: the stop event kills it, its whole group
stop = threading.Event()
started = time.monotonic()
threading.Timer(1.5, stop.set).start()
killed = actions.run_step(["sh", "-c", "sleep 120 & sleep 120"], Path("/tmp/probe-sleep.log"), tree, env, base={},
                          stop=stop, user=engine_user)[0]
report["stop_seconds"] = round(time.monotonic() - started, 1)
report["stop_exit"] = killed
time.sleep(0.5)
left = subprocess.run(["pgrep", "-u", str(uid), "sleep"], capture_output=True, text=True).stdout.split()
# a killed process not yet reaped is a zombie: it no longer runs
report["sleeps_left"] = [pid for pid in left if status_of(pid) != "Z"]

# Workbench's own git on a tree reads no global config from the steps' home: a step plants one that would run a
# command (core.fsmonitor), then the engine reads the tree with the environment it gives its own git
from types import SimpleNamespace  # noqa: E402

marker = Path("/tmp/fsmonitor-ran")
planted = actions.run_step(["sh", "-c", f"printf '[core]\\n\\tfsmonitor = touch {marker}\\n' > \"$HOME/.gitconfig\""],
                           Path("/tmp/probe-plant.log"), tree, env, base={}, stop=threading.Event(), user=engine_user)[0]
guarded = SimpleNamespace(step_user=engine_user, env={"HOME": str(home), "PATH": os.environ["PATH"]})
marker.unlink(missing_ok=True)
actions.working_tree(tree, None, actions.own_git_environment(guarded))
report["fsmonitor_planted"] = planted == 0
report["fsmonitor_ran_guarded"] = marker.exists()
marker.unlink(missing_ok=True)
actions.working_tree(tree, None, guarded.env)  # the control: without the guard the planted config runs
report["fsmonitor_ran_unguarded"] = marker.exists()
report["fsmonitor_ran_as"] = marker.stat().st_uid if marker.exists() else None

# A project's Python environment is built by the step user and then Workbench's: the step user runs it, never changes it
from wb_core import environments  # noqa: E402


class Ctx:
    machine = "container"

    def progress(self, *args, **kwargs):
        pass

    def run(self, args, timeout=None, inherit=True, env=None, **kwargs):
        done = subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=timeout,
                              env=env if not inherit else {**os.environ, **(env or {})})
        return subprocess.CompletedProcess(args, done.returncode, done.stdout + done.stderr, "")


requirements = tree / "requirements.txt"
requirements.write_text("# nothing to install: no network needed\n")
cache = Path("/var/lib/wb/cache/python")
cache.mkdir(parents=True, exist_ok=True)
python = Path(environments.python_from(Ctx(), [requirements], cache, "the probe"))
folder = python.parent.parent
report["env_owner"] = folder.stat().st_uid
report["env_python_owner"] = (folder / "pyvenv.cfg").stat().st_uid
report["env_runs_as_step"] = actions.run_step([str(python), "-c", "print('ok')"], Path("/tmp/probe-env.log"), tree, env,
                                              base={}, stop=threading.Event(), user=engine_user)[0] == 0
report["env_writable_by_step"] = actions.run_step(
    ["sh", "-c", f"touch {folder}/pyvenv.cfg 2>/dev/null || touch {folder}/bin/planted"], Path("/tmp/probe-envw.log"),
    tree, env, base={}, stop=threading.Event(), user=engine_user)[0] == 0
report["env_ready"] = (folder / "ready").exists()

# {run_dir} in a run by the engine as ci.run starts it: the records folder is Workbench's alone, so the steps write in
# the run's own folder of the steps' area (ci._steps_run_folder), and the engine copies what they left into the records
# at the run's end; the step cannot write in the records itself (before, {run_dir} was the records folder, and a step
# that wrote in it failed)
records = Path("/tmp/probe-records")
records.mkdir(mode=0o755)
writer = Path("/tmp/probe-run-step.py")
writer.write_text("""import pathlib, sys
folder, records = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
(folder / "bake").mkdir()
(folder / "bake" / "tile.txt").write_text("baked")
def tries(write):
    try:
        write()
        return True
    except OSError:
        return False
print("RECORDS", tries(lambda: (records / "forged.txt").write_text("x")), tries(lambda: (records / "summary.json").write_text("x")))
""")
run_config = work / "probe-actions.toml"
run_config.write_text("""[workflows]
ci = ["write"]

[jobs.write]
steps = [{ name = "write", run = ["python3", "/tmp/probe-run-step.py", "{run_dir}", "/tmp/probe-records/probe-run"] }]
""")
steps_run = ci._steps_run_folder(work, user)
run_document = actions.execute(tree, ["ci"], config=run_config, runs=records, run_id="probe-run",
                               environ={"PATH": os.environ["PATH"], "HOME": str(home)}, python="python3",
                               step_user=engine_user, steps_run_dir=steps_run)
report["run_dir_status"] = run_document.get("status")
report["run_dir_folder_mode"] = oct(steps_run.stat().st_mode & 0o7777)
kept = records / "probe-run" / "bake" / "tile.txt"
report["run_dir_kept"] = kept.read_text() if kept.exists() else None
step_log = records / "probe-run" / "write" / "01-write.log"
said = [l for l in (step_log.read_text().splitlines() if step_log.exists() else []) if l.startswith("RECORDS")]
report["run_dir_writes_records"] = [part == "True" for part in said[0].split()[1:]] if said else None
report["run_dir_summary_ours"] = json.loads((records / "probe-run" / "summary.json").read_text()).get("runId")

# probe and the world sampler, run for real by Workbench's code with a job's folders under the state's closed jobs/:
# the step user must get what it reads (classes, run folders, the windows file) in the steps' area, or it cannot run
# at all, as it could not live before this was so
sys.path.insert(0, str(SRC / "modules/probe"))
sys.path.insert(0, str(SRC / "modules/world"))
from wb_core.module import Context, EnvironmentProblem  # noqa: E402


def job_context(job: str) -> Context:
    folder = Path("/var/lib/wb/jobs") / job
    return Context({"job": job, "command": "probe", "module": "probe", "machine": "container",
                    "work": str(folder / "work"), "out": str(folder / "out"), "module_config": {},
                    "jdks": {"26": "/opt/jdk/26"}}, lambda *a, **k: None)


from wb_probe import commands as probes  # noqa: E402

source = Path("/tmp/probe-src/StepProbe.java")
source.parent.mkdir(parents=True, exist_ok=True)
source.write_text("public class StepProbe { public static void main(String[] a) throws Exception {\n"
                  "  String uid = new String(java.nio.file.Files.readAllBytes(java.nio.file.Path.of(\"/proc/self/status\")));\n"
                  "  System.out.println(!uid.contains(\"Uid:\\t1000\\t\") && !uid.contains(\"Uid:\\t0\\t\") ?\"PROBE_OK as the step user\" : \"not the step user\"); } }\n")
try:
    matrix = probes.jdk_matrix(job_context("jprobe"), [str(source)], [], 17, ["26"], "", "PROBE_OK", [], [], 60)
    report["probe_passed"], report["probe_why"] = matrix["passed"], [r["why"] for r in matrix["runs"]]
except Exception as error:  # noqa: BLE001 - recorded, the test says what it expected
    report["probe_passed"], report["probe_why"] = False, [f"{type(error).__name__}: {error}"]
report["probe_area_left"] = (Path(os.environ.get("WB_STEPS_DIR", "/var/lib/wb-steps")) / "jobs" / "jprobe" / "probe").exists()

from wb_world import sampler  # noqa: E402

sampler_dir = Path("/tmp/probe-sampler")
sampler_dir.mkdir(parents=True, exist_ok=True)
(sampler_dir / "fake_sampler.py").write_text(
    "import os, sys\n"
    "try:\n"
    "    open(sys.argv[1], encoding='utf-8').read(); said = 'READ-WINDOWS'\n"
    "except OSError as error:\n"
    "    said = 'NO-WINDOWS ' + type(error).__name__\n"
    "print(f'uid={os.getuid()} {said}', flush=True)\n"
    "sys.exit(3)\n")
window = sampler.parse_window({"name": "w", "seed": 1, "columns": [0, 0, 8, 8], "layers": ["height"]}, {}, "probe")
try:
    sampler.run(job_context("jworld"), ["python3", "fake_sampler.py", "{windows}", "{out}"], sampler_dir, [window],
                number=1, threads=1, order="forward", label="probe")
    report["sampler_said"] = "the stand-in sampler unexpectedly passed"
except EnvironmentProblem as error:
    report["sampler_said"] = str(error)

# A second run, with a user of the pool of its own, its tree and home its group's: the first run's user cannot write
# them, rename its folder or list the runs, while the second run's own steps write its tree
other = step_users.take(steps, step_users.pool(), user.group, wait=0)
report["other_user"] = [other.uid, other.gid, other.group]
work_b = step_users.passage(steps / "trees", other) / "probe-j2"
tree_b = work_b / "Probe"
tree_b.mkdir(parents=True)
(tree_b / "README.md").write_text("second run\n")
os.chown(work_b, -1, other.gid)
os.chmod(work_b, 0o2750)
step_users.open_to_steps(tree_b, other)
home_b = step_users.passage(steps / "homes", other) / "probe-j2"
home_b.mkdir(parents=True)
os.chown(home_b, -1, other.gid)
os.chmod(home_b, 0o2770)
attempts = r"""
import json, os, sys
tree_b, home_b, work_b, trees = sys.argv[1:5]
def tries(fn):
    try:
        fn()
        return True
    except OSError:
        return False
print(json.dumps({
    "writes_other_tree": tries(lambda: open(os.path.join(tree_b, "planted"), "w").write("x")),
    "writes_other_tracked": tries(lambda: open(os.path.join(tree_b, "README.md"), "a").write("x")),
    "writes_other_home": tries(lambda: open(os.path.join(home_b, ".planted"), "w").write("x")),
    "renames_other_run": tries(lambda: os.rename(work_b, work_b + "-moved")),
    "lists_runs": tries(lambda: os.listdir(trees)),
    "writes_own_tree": tries(lambda: open(os.path.join(tree_b, "build.out"), "w").write("x")),
}))
"""
cross = Path("/tmp/probe-cross.py")
cross.write_text(attempts)
for name, who in (("cross_from_first", engine_user), ("cross_from_second", other.engine_user)):
    out = Path(f"/tmp/probe-{name}.log")
    actions.run_step(["python3", str(cross), str(tree_b), str(home_b), str(work_b), str(steps / "trees")], out, tree,
                     env, base={}, stop=threading.Event(), user=who)
    report[name] = json.loads(next((l for l in reversed(out.read_text().splitlines()) if l.startswith("{")), "{}"))

# A user given back with something still running as it: the next run that takes it stops that first
leftover = subprocess.Popen([*actions.step_prefix(other.engine_user), "sleep", "300"])
time.sleep(0.5)
step_users.release(other)
again = step_users.take(steps, step_users.pool(), user.group, wait=0)
time.sleep(0.5)
report["reused_uid"] = again.uid
report["leftover_stopped"] = leftover.poll() is not None
leftover.kill()
# Gradle itself, when the set's Gradle is mounted: the job's user, the second run's user, then the first again, each in
# its own home with the shared home as its read-only dependency cache; and, as the control, the first user in the shared
# home, which fails as it did live ("Could not set file mode 700" on the daemon folder Workbench made)
gradle_bin = os.environ.get("PROBE_GRADLE")
if gradle_bin:
    def gradle_build(who, home: Path, label: str):
        work_g = step_users.passage(steps / "trees", who) / f"gradle-{label}"
        project = work_g / "P"
        (project / "src" / "main" / "java" / "p").mkdir(parents=True)
        os.chown(work_g, -1, who.gid)
        os.chmod(work_g, 0o2750)
        (project / "settings.gradle").write_text("rootProject.name = 'probe'\n")
        (project / "build.gradle").write_text("plugins { id 'java' }\n"
                                              "java { toolchain { languageVersion = JavaLanguageVersion.of(26) } }\n")
        (project / "src" / "main" / "java" / "p" / "A.java").write_text("package p; public class A {}\n")
        ci._open_to_steps(project, who.gid)
        genv = {"PATH": os.environ["PATH"], "HOME": str(project), "JAVA_HOME": "/opt/jdk/26",
                "GRADLE_USER_HOME": str(home), **ci._read_only_cache(gradle_ctx(), home)}
        out = Path(f"/tmp/probe-gradle-{label}.log")
        code = actions.run_step(["sh", gradle_bin, "--no-daemon", "-q", "--stacktrace", "build", "--console=plain"], out, project, genv,
                                base={}, stop=threading.Event(), user=who.engine_user)[0]
        text = out.read_text(errors="replace") if out.exists() else ""
        lines_g = [l.strip() for l in text.splitlines()]
        at = max((i for i, l in enumerate(lines_g) if l.startswith("Caused by")), default=0)
        wrong = lines_g[at:at + 9]
        return [code, wrong]

    second = step_users.take(steps, step_users.pool(), user.group, wait=0)
    report["gradle"] = {
        "first": gradle_build(user, gradle_home, "first"),
        "second": gradle_build(second, gradle_home_of(second), "second"),
        "first_again": gradle_build(user, gradle_home, "first-again"),
        "first_in_shared_home": gradle_build(user, shared_gradle, "shared"),
    }
    report["gradle_users"] = [user.uid, second.uid]
    report["gradle_ro_cache"] = ci._read_only_cache(gradle_ctx(), gradle_home)
    step_users.release(second)

print(json.dumps(report))
