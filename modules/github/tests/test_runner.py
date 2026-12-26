"""The runner's side of the gate: requests signed as the gate checks them, a lease read strictly, a verdict built
from the run in the same process and signed whole, a lease renewed while the run is out and a superseded run
stopped, a key kept out of every folder the container mounts, and the runner's own key pair (OpenSSL reads it)."""

import base64
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
for folder in ("modules/github", "core", "sdk/python"):
    sys.path.insert(0, str(REPO / folder))
sys.path.insert(0, str(HERE))

from wb_core.module import EnvironmentProblem, ParamError  # noqa: E402
from wb_github import app, commands, runner  # noqa: E402

from test_app import generated_pem, verifies  # noqa: E402

HEAD = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
BASE = "b" * 40
TREE = "1" * 40
OPENSSL = shutil.which("openssl")


def lease(**change):
    return {"run": "run-1", "nonce": "n0nce", "repo": "org/demo", "pull": 7, "head": HEAD, "base": BASE,
            "base_ref": "main", "project": "demo", "fetch": "refs/pull/7/head",
            "url": "https://github.com/org/demo.git", "expires": 0, **change}


class FakeGate:
    """The gate's runner API: checks every request's signature as the Worker does, records what it was sent."""

    def __init__(self, key: app.RsaKey):
        self.key, self.requests, self.lease, self.renew_status, self.verdict_status = key, [], lease(), 200, 200

    def answer(self, path, headers, body):
        header = headers.get("Authorization", "")
        found = __import__("re").match(r"^WB-Runner runner=(\S+), time=(\d+), signature=(\S+)$", header)
        if not found or found.group(1) != "r1" or abs(time.time() - int(found.group(2))) > 300:
            return 401, b"no"
        message = f"POST\n{path}\n{found.group(2)}\n{hashlib.sha256(body).hexdigest()}".encode()
        signature = base64.urlsafe_b64decode(found.group(3) + "=" * (-len(found.group(3)) % 4))
        if not verifies(self.key, message, signature):
            return 401, b"bad signature"
        self.requests.append((path, body))
        if path == "/runner/lease":
            return (200, json.dumps(self.lease).encode()) if self.lease else (204, b"")
        if path == "/runner/renew":
            return self.renew_status, b"{}"
        if path == "/runner/verdict":
            return self.verdict_status, b'{"conclusion": "success"}'
        return 404, b""


def serve(gate: FakeGate):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, payload = gate.answer(self.path, dict(self.headers), body)
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Ctx:
    def __init__(self):
        self.summary_text, self.log = "", mock.Mock()

    def summary(self, text):
        self.summary_text = text


class Runs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = app.read_key(generated_pem())

    def setUp(self):
        self.fake = FakeGate(self.key)
        self.server = serve(self.fake)
        self.addCleanup(self.server.shutdown)
        self.gate = runner.Gate(f"http://127.0.0.1:{self.server.server_port}", "r1", self.key)

    def test_a_request_is_signed_as_the_gate_checks_it_and_another_key_is_refused(self):
        self.assertEqual(self.gate.post("/runner/lease", {})[0], 200)
        stranger = runner.Gate(self.gate.url, "r1", app.read_key(generated_pem()))
        self.assertEqual(stranger.post("/runner/lease", {})[0], 401)

    def test_a_passing_run_sends_the_signed_verdict_of_exactly_that_lease(self):
        result = {"commit": HEAD, "tree": TREE, "base": BASE, "checks": {"build": "passed"}, "required": ["build"],
                  "covers_gate": True, "failed": [], "timed_out": False}
        seen = []
        done = runner.run_lease(Ctx(), self.gate, lease(), lambda params: seen.append(params) or result, lambda: None)
        self.assertEqual(seen, [{"project": "demo", "commit": HEAD, "base": BASE, "fetch": "refs/pull/7/head",
                                 "url": "https://github.com/org/demo.git"}])
        self.assertEqual(done["conclusion"], "success")
        path, body = self.fake.requests[-1]
        self.assertEqual(path, "/runner/verdict")
        sent = json.loads(body)
        self.assertEqual({k: sent[k] for k in ("run", "nonce", "head", "tree", "base", "outcome", "covers_gate")},
                         {"run": "run-1", "nonce": "n0nce", "head": HEAD, "tree": TREE, "base": BASE, "outcome": "ok",
                          "covers_gate": True})

    def test_a_round_with_no_run_settles_idle_for_the_jobs_list_to_leave_out(self):
        self.fake.lease = None
        ctx = Ctx()
        ctx.config = {"gate": self.gate.url, "runner": "r1"}
        with tempfile.TemporaryDirectory() as folder:
            pem = Path(folder) / "runner.pem"
            pem.write_text(generated_pem(), encoding="ascii")
            with mock.patch.object(commands, "_key_path", return_value=pem):
                self.fake.key = app.read_key(pem.read_text(encoding="ascii"))
                answer = commands.runner_round(ctx)
        self.assertEqual(answer, {"leased": None, "idle": True})
        self.assertEqual(ctx.summary_text, "the gate has no run for this runner")

    def test_a_failing_or_unrunnable_run_says_so_in_its_verdict(self):
        failing = {"commit": HEAD, "tree": TREE, "base": BASE, "checks": {"build": "failed"}, "required": ["build"],
                   "covers_gate": True, "failed": ["build"]}
        runner.run_lease(Ctx(), self.gate, lease(), lambda p: failing, lambda: None)
        self.assertEqual(json.loads(self.fake.requests[-1][1])["outcome"], "finding")

        def broken(params):
            raise EnvironmentProblem("docker is not on this machine's PATH")
        runner.run_lease(Ctx(), self.gate, lease(), broken, lambda: None)
        sent = json.loads(self.fake.requests[-1][1])
        self.assertEqual((sent["outcome"], sent["summary"]), ("environment", "docker is not on this machine's PATH"))

    def test_a_run_that_reports_another_commit_or_base_is_never_signed_as_the_leases(self):
        for change in ({"commit": "c" * 40}, {"base": "d" * 40}):
            result = {"commit": HEAD, "tree": TREE, "base": BASE, "checks": {"build": "passed"},
                      "required": ["build"], "covers_gate": True, "failed": [], **change}
            runner.run_lease(Ctx(), self.gate, lease(), lambda p: result, lambda: None)
            sent = json.loads(self.fake.requests[-1][1])
            self.assertEqual((sent["outcome"], sent["head"], sent["base"], sent["checks"]),
                             ("environment", HEAD, BASE, {}), change)

    def test_a_run_the_gate_superseded_is_stopped_and_sends_no_verdict(self):
        self.fake.renew_status = 410
        stopped = threading.Event()

        def slow(params):
            stopped.wait(10)  # the run, until its container is stopped
            raise EnvironmentProblem("the container was killed")
        done = runner.run_lease(Ctx(), self.gate, lease(), slow, stopped.set, renew_every=0.2)
        self.assertTrue(stopped.is_set())
        self.assertEqual(done, {"conclusion": "superseded", "sent": False})
        self.assertNotIn("/runner/verdict", [p for p, _ in self.fake.requests])

    def test_a_verdict_the_gate_no_longer_wants_is_refused_by_status_for_the_round_to_read(self):
        self.fake.verdict_status = 409  # superseded or expired after the last renewal
        result = {"commit": HEAD, "tree": TREE, "base": BASE, "checks": {"build": "passed"}, "required": ["build"],
                  "covers_gate": True, "failed": []}
        with self.assertRaises(runner.GateRefused) as caught:
            runner.run_lease(Ctx(), self.gate, lease(), lambda p: result, lambda: None)
        self.assertEqual(caught.exception.status, 409)

    def test_a_lease_is_read_strictly(self):
        self.assertEqual(runner.read_lease(json.dumps(lease()).encode())["head"], HEAD)
        for change in ({"head": HEAD[:12]}, {"base": "main"}, {"fetch": "refs/heads/main"}, {"nonce": ""},
                       {"pull": "7"}):
            with self.assertRaises(EnvironmentProblem, msg=str(change)):
                runner.read_lease(json.dumps(lease(**change)).encode())
        with self.assertRaises(EnvironmentProblem):
            runner.read_lease(b"not json")

    def test_the_gate_is_reached_only_over_https_or_this_machine(self):
        with self.assertRaises(ParamError):
            runner.Gate("http://gate.example.org", "r1", self.key)
        runner.Gate("https://gate.example.org", "r1", self.key)


class Keys(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="wb-runner-key-"))
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_a_key_inside_a_folder_the_container_mounts_is_refused(self):
        mounted = [self.folder / "projects", self.folder / "config"]
        self.assertIsNotNone(runner.key_outside_mounts(self.folder / "projects" / "deep" / "k.pem", mounted))
        self.assertIsNotNone(runner.key_outside_mounts(self.folder / "config" / "k.pem", mounted))
        self.assertIsNone(runner.key_outside_mounts(self.folder / "private" / "k.pem", mounted))

    def test_runner_key_makes_a_key_once_that_signs_what_its_public_half_verifies(self):
        ctx = Ctx()
        ctx.config = {"key": str(self.folder / "private" / "runner.pem")}
        with mock.patch.object(runner, "mounted_folders", return_value=[self.folder / "projects"]):
            made = commands.runner_key(ctx, bits=2048)
            with self.assertRaises(ParamError):
                commands.runner_key(ctx, bits=2048)
        key = app.read_key(Path(made["key"]).read_text(encoding="ascii"))
        self.assertIn("BEGIN PUBLIC KEY", made["public_key"])
        self.assertTrue(verifies(key, b"m", app.sign(key, b"m")))

    def test_a_key_from_the_home_folder_is_made_there_and_read_from_there(self):
        ctx = Ctx()
        ctx.config = {"key": "~/private/runner.pem"}
        with mock.patch.dict("os.environ", {"HOME": str(self.folder)}), \
                mock.patch.object(runner, "mounted_folders", return_value=[self.folder / "projects"]):
            made = commands.runner_key(ctx, bits=2048)
            self.assertEqual(commands._key_path(ctx), self.folder / "private" / "runner.pem")
        self.assertEqual(Path(made["key"]), self.folder / "private" / "runner.pem")
        self.assertTrue((self.folder / "private" / "runner.pem").is_file())

    def test_a_relative_key_path_is_refused(self):
        ctx = Ctx()
        ctx.config = {"key": "private/runner.pem"}
        with mock.patch.object(runner, "mounted_folders", return_value=[self.folder / "projects"]):
            with self.assertRaises(EnvironmentProblem):
                commands.runner_key(ctx, bits=2048)

    @unittest.skipIf(OPENSSL is None, "OpenSSL is not on PATH")
    def test_openssl_reads_both_halves_and_verifies_a_signature_with_the_public_one(self):
        key = app.generate_key(2048)
        (self.folder / "private.pem").write_text(app.private_pem(key), encoding="ascii")
        (self.folder / "public.pem").write_text(app.public_pem(key), encoding="ascii")
        (self.folder / "message").write_bytes(b"a verdict")
        (self.folder / "message.sig").write_bytes(app.sign(key, b"a verdict"))
        said = subprocess.run([OPENSSL, "dgst", "-sha256", "-verify", str(self.folder / "public.pem"), "-signature",
                               str(self.folder / "message.sig"), str(self.folder / "message")],
                              capture_output=True, text=True)
        self.assertIn("Verified OK", said.stdout)
        check = subprocess.run([OPENSSL, "rsa", "-check", "-noout", "-in", str(self.folder / "private.pem")],
                               capture_output=True, text=True)
        self.assertIn("RSA key ok", check.stdout + check.stderr)


if __name__ == "__main__":
    unittest.main()
