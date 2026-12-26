"""Every Workbench test suite: python tests/run_all.py [--quick] [--part PART] [--jobs N]. Exit 0 only if all pass.

Suites run side by side (--jobs, by default 8, or the machine's cores if fewer), the slowest ones started first;
each one's output is kept and printed whole, in the order of SUITES. --jobs 1 runs them one after another, in that
order.

The suites fall in four parts, which Workbench's own project.toml runs as four checks: ``generated`` (lock files,
schema types and command tables that must match their sources, and help text that keeps to docs/vocabulary.md),
``core`` (tests/), ``modules`` (each module's tests) and ``engine`` (the vendored actions engine and tools). With no --part, every part runs, as wb deploy does."""

import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SUITES = [
    ["image/pins.py", "check"],
    ["schema/generate.py", "--check"],
    ["tests/test_command_tables.py"],
    ["tests/test_vocabulary.py"],
    ["tests/test_shipped_defaults.py"],
    ["tests/test_config_example.py"],
    ["tests/test_core.py"],
    ["tests/test_scheduler.py"],
    ["tests/test_process.py"],
    ["tests/test_cli.py"],
    ["tests/test_mcp.py"],
    ["tests/test_verbs.py"],
    ["tests/test_workspace.py"],
    ["tests/test_doctor.py"],
    ["tests/test_work.py"],
    ["tests/test_play_stand_ins.py"],
    ["tests/test_releases.py"],
    ["tests/test_gc.py"],
    ["tests/test_jobs_store.py"],
    ["tests/test_cache_identity.py"],
    ["tests/test_packaging.py"],
    ["tests/test_layering.py"],
    ["tests/test_module_dependencies.py"],
    ["tests/test_linux_smoke.py"],
    ["tests/test_artifacts.py"],
    ["tests/test_platform.py"],
    ["tests/test_step_user.py"],
    ["tests/test_steps.py"],
    ["tests/test_checks.py"],
    ["tests/test_runs.py"],
    ["tests/test_ci.py"],
    ["tests/test_sandbox.py"],
    ["tests/test_plan.py"],
    ["tests/test_host.py"],
    ["modules/vast/tests/test_vast.py"],
    ["modules/github/tests/test_app.py"],
    ["modules/github/tests/test_runner.py"],
    ["modules/ledger/tests/test_ledger.py"],
    ["modules/frames/tests/test_qframes.py"],
    ["modules/world/tests/test_world.py"],
    ["modules/render/tests/test_render.py"],
    ["modules/assets/tests/test_assets.py"],
    ["modules/profile/tests/test_profile.py"],
    ["modules/jar/tests/test_jar.py"],
    ["modules/mixin/tests/test_mixin.py"],
    ["modules/probe/tests/test_probe.py"],
    ["modules/lab/tests/test_server.py"],
    ["tests/test_land.py"],
    ["tests/test_landers.py"],
    ["tests/test_setcmd.py"],
    ["tests/test_mirror.py"],
    ["tests/test_forge.py"],
    ["tests/test_platform_fetch.py"],
    ["tests/test_gradlehome.py"],
    ["modules/lab/tests/test_assemble.py"],
    ["modules/lab/tests/test_install.py"],
    ["modules/lab/tests/test_pack.py"],
    ["modules/lab/tests/test_resolve.py"],
    ["modules/lab/tests/test_instance.py"],
    ["modules/lab/tests/test_run.py"],
    ["modules/lab/tests/test_worlds.py"],
    ["modules/lab/tests/test_desktop.py"],
    ["modules/lab/tests/test_compare.py"],
    ["modules/lab/tests/test_play.py"],
    ["modules/lab/tests/test_quiet_play.py"],
    ["modules/content/tests/test_content.py"],
    ["modules/drive/tests/test_drive.py"],
    ["modules/release/tests/test_release.py"],
    ["modules/share/tests/test_share.py"],
    ["modules/build/tests/test_build.py"],
    ["modules/toolchain/tests/test_toolchain.py"],
    ["tests/test_sdks.py"],
]
VENDORED = ["-m", "unittest", "discover", "-s", "tests", "-t", "."]  # run in modules/tools with src on the path
ENGINE = "modules/tools"  # the vendored suite's name, here and in what is printed
# The slowest suites, longest first: a parallel run starts them in this order, so that the longest do not start last.
# Only the time a run takes depends on it; a suite missing here still runs.
SLOWEST = ("tests/test_land.py", "tests/test_host.py", "tests/test_scheduler.py", "modules/lab/tests/test_run.py",
           "tests/test_mirror.py", "modules/release/tests/test_release.py",
           "modules/toolchain/tests/test_toolchain.py", "tests/test_core.py", "tests/test_mcp.py",
           "modules/vast/tests/test_vast.py", "modules/profile/tests/test_profile.py", "tests/test_step_user.py",
           "tests/test_ci.py", "modules/ledger/tests/test_ledger.py", "modules/lab/tests/test_server.py",
           "tests/test_process.py", ENGINE)
PARTS = ("generated", "core", "modules", "engine")
GENERATED = {"image/pins.py", "schema/generate.py", "tests/test_command_tables.py", "tests/test_vocabulary.py"}


def _decisive(output: str, limit: int = 80) -> str:
    """What a failed suite printed that says why: unittest's failure and error blocks (from the first FAIL: or
    ERROR: header up to its 'Ran N tests' line), else the suite's last lines."""
    lines = output.splitlines()
    first = next((i for i, line in enumerate(lines) if line.startswith(("FAIL:", "ERROR:"))), None)
    if first is None:
        shown = lines[-limit // 2:]
    else:
        end = next((i for i in range(first, len(lines)) if lines[i].startswith("Ran ")), len(lines))
        shown = lines[first:end]
    return "\n".join("     " + line for line in shown[:limit])

def part_of(suite: list[str]) -> str:
    if suite[0] in GENERATED:
        return "generated"
    return "modules" if suite[0].startswith("modules/") else "core"


def run(suite: str) -> tuple[subprocess.CompletedProcess, float]:
    """One suite (by its first word, or ENGINE) in its own interpreter, with its output and the seconds it took."""
    started = time.time()
    if suite == ENGINE:
        command, cwd = VENDORED, REPO / "modules" / "tools"
        env = dict(os.environ, PYTHONPATH=str(REPO / "modules" / "tools" / "src"))
    else:
        command, cwd, env = next(words for words in SUITES if words[0] == suite), REPO, None
    done = subprocess.run([sys.executable, "-W", "ignore", *command], cwd=cwd, env=env, capture_output=True, text=True)
    return done, time.time() - started


def report(suite: str, done: subprocess.CompletedProcess, seconds: float) -> None:
    output = done.stdout + done.stderr
    mark = "ok  " if done.returncode == 0 else "FAIL"
    if suite == ENGINE:
        summary = [line for line in output.splitlines() if line.startswith(("Ran ", "OK", "FAILED"))]
        print(f"{mark} {'modules/tools (the actions engine and tools)':<44} {seconds:5.1f}s  {' '.join(summary)}",
              flush=True)
        return
    name = " ".join(next(words for words in SUITES if words[0] == suite))
    tail = output.strip().splitlines()[-1:] or [""]
    print(f"{mark} {name:<44} {seconds:5.1f}s  {tail[0]}", flush=True)
    if done.returncode != 0:
        print(_decisive(output), flush=True)


def default_jobs() -> int:
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    return min(8, cores)


def main() -> int:
    parser = argparse.ArgumentParser(description="Every Workbench test suite.")
    parser.add_argument("--quick", action="store_true", help="skip the slowest suites")
    parser.add_argument("--part", action="append", choices=PARTS, help="only this part (repeatable)")
    parser.add_argument("--jobs", type=int, default=default_jobs(), metavar="N",
                        help="suites run at once (default %(default)s; 1: one after another)")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    quick, parts = args.quick, set(args.part or PARTS)
    os.environ.setdefault("WB_SHIM_COUNT", "0")  # no suite counts an old name into this machine's daemon (wb.shims)
    suites = [words[0] for words in SUITES if part_of(words) in parts
              and not (quick and words[0] in ("tests/test_sdks.py", "tests/test_host.py"))]
    if "engine" in parts:
        suites.append(ENGINE)
    failed = []

    def settle(suite, done, seconds):
        report(suite, done, seconds)
        if done.returncode != 0:
            failed.append(suite)

    if args.jobs == 1:
        for suite in suites:
            settle(suite, *run(suite))
    else:
        pool = ThreadPoolExecutor(args.jobs)
        try:
            longest_first = sorted(suites, key=lambda s: SLOWEST.index(s) if s in SLOWEST else len(SLOWEST))
            running = {suite: pool.submit(run, suite) for suite in longest_first}
            for suite in suites:  # each as soon as it and every suite before it have ended
                settle(suite, *running[suite].result())
        finally:
            pool.shutdown(cancel_futures=True)  # an interrupted run starts no further suite
    print(f"\n{'all suites passed' if not failed else 'failed: ' + ', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
