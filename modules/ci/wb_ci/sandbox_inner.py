"""The inside of a sandboxed check run (ci.sandbox-run): the actions engine on the clone, by the base's jobs file.

It runs in the throwaway container, from Workbench's release mounted read-only, as nobody. Nothing here is trusted
by the controller beyond what it reads back strictly: the document this writes to ``--out`` and the container's exit
code. The steps it runs are the commit's own code, so they can make their own checks pass by changing the build; they
cannot reach anything of Workbench's, which is the controller's half of the bargain.

    python3 sandbox_inner.py --root /work/<project> --config /jobs/<file> --out /out [--target NAME ...]
        [--requirements FILE ...] [--keep-going]

Exit codes follow the engine's contract: 0 every check passed, 1 a check failed, 2 the request was wrong, 3 the
environment lacked something."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

RELEASE = Path(__file__).resolve().parents[3]
TOOLS_SRC = RELEASE / "modules" / "tools" / "src"  # on PYTHONPATH: the sandbox's run sets it (sandbox.py)

# Mounted folders belong to another user; git would refuse them.
GIT_SAFE = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
DOCUMENT = "document.json"


def _write(out: Path, document: dict) -> None:
    (out / DOCUMENT).write_text(json.dumps(document, sort_keys=True), encoding="utf-8")


def _environment_problem(out: Path, text: str) -> int:
    _write(out, {"status": "environment", "summary": text, "result": {"jobs": {}}})
    print(text, file=sys.stderr)
    return 3


def _python(home: Path, root: Path, requirements: list[str]) -> str:
    """{python}: this interpreter, or a fresh environment from the requirements files in the tree (through the egress
    proxy), made in the run's own home."""
    if not requirements:
        return sys.executable
    venv = home / "python"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    python = venv / "bin" / "python"
    for name in requirements:
        subprocess.run([str(python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r",
                        str(root / name)], check=True)
    return str(python)


def _gradle_home():
    """Tells Gradle where the image's JDKs are and never to look for or fetch others, as ci.run's Gradle home does:
    a toolchain is one of the JDKs under /opt/jdk."""
    home = os.environ.get("GRADLE_USER_HOME")
    jdks = sorted(str(p) for p in Path("/opt/jdk").glob("*") if (p / "bin").is_dir()) if Path("/opt/jdk").is_dir() else []
    if not home or not jdks:
        return
    Path(home).mkdir(parents=True, exist_ok=True)
    lines = ["# written by Workbench's sandboxed run", f"org.gradle.java.installations.paths={','.join(jdks)}",
             "org.gradle.java.installations.auto-detect=false", "org.gradle.java.installations.auto-download=false"]
    (Path(home) / "gradle.properties").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="the inside of a sandboxed check run")
    parser.add_argument("--root", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--target", action="append", default=[])
    parser.add_argument("--requirements", action="append", default=[])
    parser.add_argument("--keep-going", action="store_true")
    # the container's memory limit in GB: the engine's budget, so checks never run side by side past it (the
    # machine's memory, which the engine would read otherwise, is not the container's)
    parser.add_argument("--memory", type=float, default=None)
    args = parser.parse_args(argv)
    root, config, out = Path(args.root), Path(args.config), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    home = Path(os.environ.get("HOME") or "/tmp")
    try:
        from orthrus_tools import actions as engine
    except ImportError as error:
        return _environment_problem(out, f"the actions engine is not in the release at {TOOLS_SRC}: {error}")
    try:
        python = _python(home, root, args.requirements)
    except (OSError, subprocess.CalledProcessError) as error:
        return _environment_problem(out, f"{{python}} could not be made from {', '.join(args.requirements)}: {error}")
    _gradle_home()
    environ = {**os.environ, **GIT_SAFE, "PYTHONPATH": str(TOOLS_SRC)}
    document = engine.execute(root, list(args.target), config=config, runs=out / "runs", run_id="sandbox",
                              environ=environ, python=python, if_needed=False, no_cache=True,
                              keep_going=args.keep_going, memory=args.memory)
    _write(out, document)
    status = document.get("status")
    jobs = (document.get("result") or {}).get("jobs") or {}
    if status == "usage":
        return 2
    if status == "environment":
        return 3
    if status != "ok" or any(job.get("status") != "passed" for job in jobs.values()):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
