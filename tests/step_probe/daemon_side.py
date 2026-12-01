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


report = {"uid": os.getuid(), "cap_eff": status("CapEff"), "groups": os.getgroups()}
user = ci._step_user()
report["step_user"] = list(user[:2]) if user else None
if user is None:
    print(json.dumps(report))
    sys.exit(0)
uid, gid, steps = user
work = steps / "trees" / "probe-j1"
tree = work / "Probe"
tree.mkdir(parents=True)
git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(tree)]
subprocess.run([*git, "init", "-q"], check=True)
(tree / "README.md").write_text("probe\n")
subprocess.run([*git, "add", "-A"], check=True)
subprocess.run([*git, "commit", "-q", "-m", "probe"], check=True)
ci._open_to_steps(tree, gid)
# as _gradle_home does before any step runs: what Gradle runs from its home is Workbench's and closed to steps
gradle = Path("/var/lib/wb/cache/gradle")
(gradle / "init.d").mkdir(parents=True, exist_ok=True)
(gradle / "init.d" / "workbench.gradle").write_text("// Workbench's\n")
ci._close_to_steps(gradle / "init.d")
home = steps / "homes" / "probe-j1"
home.mkdir(parents=True)
os.chown(home, -1, gid)
os.chmod(home, 0o2770)

log = Path("/tmp/probe-step.log")
env = {"HOME": str(home), "PATH": os.environ["PATH"], "PROBE_MARKERS": os.environ["PROBE_MARKERS"],
       "PROBE_TREE": str(tree), "PROBE_HOME": str(home)}
code = actions.run_step(["python3", "/probe/step.py"], log, tree, env, base={}, stop=threading.Event(),
                        user=(uid, gid))[0]
lines = log.read_text().splitlines()
report["step_exit"] = code
report["step"] = json.loads(next((l for l in reversed(lines) if l.startswith("{")), "{}"))

# Workbench, as its own uid, still reads git in the tree the step wrote, and the step could not change .git
report["git_status_after"] = subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True).stdout

# Workbench stops a step that runs on: the stop event kills it, its whole group
stop = threading.Event()
started = time.monotonic()
threading.Timer(1.5, stop.set).start()
killed = actions.run_step(["sh", "-c", "sleep 120 & sleep 120"], Path("/tmp/probe-sleep.log"), tree, env, base={},
                          stop=stop, user=(uid, gid))[0]
report["stop_seconds"] = round(time.monotonic() - started, 1)
report["stop_exit"] = killed
time.sleep(0.5)
left = subprocess.run(["pgrep", "-u", str(uid), "sleep"], capture_output=True, text=True).stdout.split()
# a killed process not yet reaped is a zombie: it no longer runs
report["sleeps_left"] = [pid for pid in left if status_of(pid) != "Z"]
print(json.dumps(report))
