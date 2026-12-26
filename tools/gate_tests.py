"""The gate's own checks (gate/, the Cloudflare Worker that posts wb/gate): a clean install from its lock file, the
type check and its tests in the Workers runtime. Workbench's project.toml runs this as the `worker` host check, since the
container has no Node.

    python tools/gate_tests.py

npm is found the way a shell would find it (npm.cmd on Windows), which a check's step, started without a shell,
cannot do by itself."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / "gate"


def main() -> int:
    npm = shutil.which("npm")
    if npm is None:
        print("npm is not on PATH; the gate's checks need Node (the version gate/package.json names)", file=sys.stderr)
        return 2
    # The binding types (.cloudflare/types) are generated, not committed: a clean clone makes them before it type checks.
    for step in (["ci", "--no-audit", "--no-fund"], ["exec", "--", "cf", "workers", "types"],
                 ["exec", "--", "tsc", "--noEmit", "-p", "."], ["test"]):
        print(f"$ npm {' '.join(step)}", flush=True)
        done = subprocess.run([npm, *step], cwd=GATE)
        if done.returncode != 0:
            return done.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
