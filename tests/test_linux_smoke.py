"""The real container path on this Linux machine, end to end: a Workbench instance of its own (wb up on this
checkout's code, the image already built), a host runner beside it, one self-test in the container and one on the
host under the GPU lease, and the lease free again after each.

It needs Docker (as root: the one engine that has run end to end), the image [core.image] names and two free ports,
so it runs only when asked: WB_SMOKE=1 python tests/test_linux_smoke.py, or wb check smoke (a host check). It never touches the instance in service:
its instance, volume, ports, config and lab home are its own and removed afterwards."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

REPO = harness.REPO
INSTANCE = "wbsmoke"
WANTED = os.environ.get("WB_SMOKE") == "1" or "--smoke" in sys.argv  # project.toml's smoke check passes --smoke
if "--smoke" in sys.argv:
    sys.argv.remove("--smoke")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def until(predicate, timeout=120.0, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            value = predicate()
        except Exception:  # noqa: BLE001 - not up yet
            value = None
        if value:
            return value
        time.sleep(step)
    return predicate()


@unittest.skipUnless(WANTED, "the Linux smoke test runs only with WB_SMOKE=1 (it starts a container)")
@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("docker"), "needs Linux and Docker")
class ContainerPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="wb-smoke-"))
        config, out, lab = cls.base / "config", cls.base / "out", cls.base / "lab"
        for folder in (config, out, lab):
            folder.mkdir(parents=True)
        cls.api, cls.runner_port = free_port(), free_port()
        (config / "workbench.toml").write_text(textwrap.dedent(f"""
            [core.api]
            port = {cls.api}
            [core.deployment]
            kind = "workstation"
            instance = "{INSTANCE}"
            engine = "docker"
            [core.host]
            url = "http://127.0.0.1:{cls.runner_port}"
            [runner]
            port = {cls.runner_port}
            lab_home = '{lab}'
            [lab]
            home = '{lab}'
        """), encoding="utf-8")
        (config / "paths.toml").write_text(f"out = '{out}'\n", encoding="utf-8")
        cls.env = {**os.environ, "WB_CONFIG": str(config), "WB_INSTANCE": INSTANCE, "WB_ENGINE": "docker"}
        cls.config_dir = config
        os.environ.update({k: cls.env[k] for k in ("WB_CONFIG", "WB_INSTANCE", "WB_ENGINE")})
        from wb import compose
        from wb import config as wbconfig
        from wb import deployment
        cls.config = wbconfig.load(config, required=True)
        found = deployment.of(cls.config)
        if found.engine.rootless:
            raise unittest.SkipTest("Docker here runs rootless, which has not run end to end")
        image = cls.config.values.get("core", {}).get("image", {}).get("name") or "wb-core:dev"
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode != 0:
            raise unittest.SkipTest(f"the image {image} is not built here (wb build)")
        cls.compose = compose
        compose.up(cls.config, wait=180, release=REPO)
        cls.runner = subprocess.Popen([str(REPO / "bin" / "wb"), "host", "serve"], env=cls.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        from wb.client import Client
        cls.client = Client()
        until(lambda: "error" not in str(cls.client.health().get("host", "error")).lower()
              and cls.client.health(), 60)

    @classmethod
    def tearDownClass(cls):
        runner = getattr(cls, "runner", None)
        if runner is not None:
            runner.terminate()
            try:
                runner.wait(20)
            except subprocess.TimeoutExpired:
                runner.kill()
        if getattr(cls, "compose", None) is not None:
            try:
                cls.compose.down(cls.config)
            finally:
                subprocess.run(["docker", "volume", "rm", "-f", f"{INSTANCE}_{INSTANCE}-state"],
                               capture_output=True)
        for key in ("WB_CONFIG", "WB_INSTANCE", "WB_ENGINE"):
            os.environ.pop(key, None)
        shutil.rmtree(cls.base, ignore_errors=True)

    def gpu(self) -> dict:
        done = subprocess.run([str(REPO / "bin" / "wb"), "gpu", "--json"], env=self.env, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_container_runs_this_checkouts_code(self):
        done = subprocess.run(["docker", "inspect", f"{INSTANCE}-wb-1", "--format", "{{json .Mounts}}"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        sources = {Path(m["Source"]).resolve() for m in json.loads(done.stdout)}
        self.assertIn(REPO.resolve(), sources)
        self.assertTrue(self.client.health().get("version"))

    def test_a_selftest_runs_in_the_container(self):
        result = self.client.submit("selftest.echo", {"text": "smoke"}).result(timeout=120)
        self.assertEqual((result.outcome, result.data.text), ("ok", "smoke"), result.summary)

    def test_a_selftest_runs_on_the_host_under_the_lease_and_frees_it(self):
        result = self.client.submit("selftest.host-echo", {"text": "smoke"}).result(timeout=180)
        self.assertEqual(result.outcome, "ok", result.summary)
        self.assertEqual(result.data.machine, "host")
        self.assertTrue(result.data.lease_token, "the host routine ran without the GPU lease's token")
        self.assertFalse(until(lambda: not self.gpu().get("holder") and {"free": True}, 30) is None)
        self.assertIsNone(self.gpu().get("holder"))

    def test_a_turn_takes_the_lease_and_gives_it_back(self):
        done = subprocess.run([str(REPO / "bin" / "wb"), "gpu", "run", "--note", "smoke", "--quiet", "--",
                               sys.executable, "-c", "import os; print(bool(os.environ.get('WB_TURN_TOKEN')))"],
                              env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("True", done.stdout)
        self.assertIsNone(self.gpu().get("holder"))


if __name__ == "__main__":
    unittest.main()
