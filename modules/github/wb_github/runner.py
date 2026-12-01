"""A runner's side of the gate (gate/README.md): lease a run, run it in the sandbox, sign the verdict, send it.

The round runs on the host, which reads the runner's private key from a file outside every folder Workbench's
container mounts (a key inside one is refused), so no check's code can read it. The run itself is ci.sandbox-run, a
child job with ci's own configuration; its result is signed only if it names the leased commit and base, which the
gate checks again. While the run is out the lease is renewed every five minutes; when the gate says the run was
superseded, the job is cancelled.

What a signature vouches for: that this install ran the leased commit's checks and reported this result. Host jobs
take their configuration from the daemon, which runs in the container beside ci.run's steps, so a check's code that
could change the daemon could change what the sandbox runs. Until those steps run without that reach, a runner is as
trustworthy as the projects whose checks its Workbench runs."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from wb_core.module import Context, EnvironmentProblem, ParamError

from . import app

COMMIT = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
RENEW_SECONDS = 300
ANSWER_LIMIT = 64 * 1024


class GateRefused(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def request_signature(key: app.RsaKey, method: str, path: str, when: int, body: bytes) -> str:
    """The runner's signature of a request: the four lines the gate checks (gate/README.md, Requests)."""
    message = f"{method}\n{path}\n{when}\n{hashlib.sha256(body).hexdigest()}".encode("utf-8")
    return app._b64url(app.sign(key, message))


class Gate:
    """The gate's runner API, every request signed with the runner's key."""

    def __init__(self, url: str, runner: str, key: app.RsaKey, timeout: float = 60, clock=time.time):
        parsed = urllib.parse.urlsplit(url)
        local = parsed.hostname in ("127.0.0.1", "localhost")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
            raise ParamError(f"the gate's URL must be https, not {url!r}")
        self.url, self.runner, self.key, self.timeout, self.clock = url.rstrip("/"), runner, key, timeout, clock

    def post(self, path: str, payload: dict | bytes) -> tuple[int, bytes]:
        body = payload if isinstance(payload, bytes) else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        when = int(self.clock())
        signature = request_signature(self.key, "POST", path, when, body)
        request = urllib.request.Request(self.url + path, data=body, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": "workbench-runner",
            "Authorization": f"WB-Runner runner={self.runner}, time={when}, signature={signature}"})
        opener = urllib.request.build_opener(_NoRedirects())
        try:
            with opener.open(request, timeout=self.timeout) as answer:
                return answer.status, answer.read(ANSWER_LIMIT)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read(ANSWER_LIMIT)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            raise EnvironmentProblem(f"the gate at {self.url} did not answer: {getattr(error, 'reason', error)}") from None


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a signed request goes only to the URL it was signed for


def read_lease(raw: bytes) -> dict:
    """The lease the gate gave, read strictly: a run the runner can start only if every field is what it should be."""
    try:
        lease = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise EnvironmentProblem("the gate's lease is not JSON") from None
    if not isinstance(lease, dict):
        raise EnvironmentProblem("the gate's lease is not an object")
    for key in ("run", "nonce", "repo", "project", "base_ref", "fetch", "url"):
        if not isinstance(lease.get(key), str) or not lease[key]:
            raise EnvironmentProblem(f"the gate's lease has no {key}")
    for key in ("head", "base"):
        if not COMMIT.match(str(lease.get(key) or "")):
            raise EnvironmentProblem(f"the gate's lease has no full commit id for {key}")
    if not isinstance(lease.get("pull"), int) or lease["fetch"] != f"refs/pull/{lease['pull']}/head":
        raise EnvironmentProblem("the gate's lease names no pull request ref")
    return lease


def build_verdict(lease: dict, outcome: str, result: dict | None, summary: str) -> dict:
    """The verdict for ``lease``, from what ci.sandbox-run returned (``result``) in this process."""
    result = result or {}
    return {"run": lease["run"], "nonce": lease["nonce"], "repo": lease["repo"], "pull": lease["pull"],
            "head": str(result.get("commit") or lease["head"]), "tree": str(result.get("tree") or "0" * 40),
            "base": str(result.get("base") or lease["base"]), "base_ref": lease["base_ref"], "outcome": outcome,
            "checks": {str(k): str(v) for k, v in (result.get("checks") or {}).items()},
            "required": [str(r) for r in result.get("required") or []],
            "covers_gate": bool(result.get("covers_gate")), "summary": str(summary)[:2000]}


def key_outside_mounts(path: Path, mounted: list[Path]) -> str | None:
    """Why ``path`` may not hold the runner's key (it lies in a folder the container mounts), or None."""
    resolved = path.resolve()
    for folder in mounted:
        try:
            resolved.relative_to(folder.resolve())
        except ValueError:
            continue
        return f"{path} is inside {folder}, which Workbench's container mounts, so a check's code could read it"
    return None


def mounted_folders() -> list[Path]:
    """The host folders Workbench's container mounts: the machine's roots and its config folder."""
    from wb import config as wbconfig
    config = wbconfig.load()
    folders = [Path(str(root["host"])) for root in wbconfig.roots(config).values() if root.get("host")]
    return [*folders, wbconfig.default_folder()]


class Renewal:
    """Renews the lease every five minutes while the run is out; ``superseded`` is set when the gate refuses."""

    def __init__(self, gate: Gate, lease: dict, on_superseded, every: float = RENEW_SECONDS):
        self.gate, self.lease, self.on_superseded, self.every = gate, lease, on_superseded, every
        self.superseded = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="lease renewal", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(10)

    def _loop(self):
        while not self._stop.wait(self.every):
            try:
                status, _ = self.gate.post("/runner/renew", {"run": self.lease["run"], "nonce": self.lease["nonce"]})
            except EnvironmentProblem:
                continue  # the gate did not answer: the lease may still stand; try again next time
            if status == 410:
                self.superseded.set()
                self.on_superseded()
                return


def run_lease(ctx: Context, gate: Gate, lease: dict, run_sandbox, stop_sandbox, renew_every: float = RENEW_SECONDS) -> dict:
    """Runs one lease to its signed verdict and returns what the gate concluded. ``run_sandbox(params)`` runs
    ci.sandbox-run in this process and returns its result; ``stop_sandbox()`` stops its container."""
    params = {"project": lease["project"], "commit": lease["head"], "base": lease["base"], "fetch": lease["fetch"],
              "url": lease["url"]}
    result, outcome, summary = None, "ok", ""
    with Renewal(gate, lease, stop_sandbox, every=renew_every) as renewal:
        try:
            result = run_sandbox(params)
        except ParamError as error:
            outcome, summary = "usage", str(error)
        except EnvironmentProblem as error:
            outcome, summary = "environment", str(error)
    if renewal.superseded.is_set():
        return {"conclusion": "superseded", "sent": False}
    if result is not None and (result.get("commit") != lease["head"] or result.get("base") != lease["base"]):
        # never sign a run of anything but what was leased, whatever reported it
        outcome, summary = "environment", (f"the run reported commit {str(result.get('commit'))[:12]} by base "
                                           f"{str(result.get('base'))[:12]}, not the lease's")
        result = None
    if result is not None:
        passed = (not result.get("timed_out") and not result.get("failed") and result.get("covers_gate")
                  and all(s == "passed" for s in (result.get("checks") or {}).values()))
        outcome = "ok" if passed else "finding"
        summary = ctx.summary_text or ("passed" if passed else "did not pass")
    verdict = build_verdict(lease, outcome, result, summary)
    body = json.dumps(verdict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    status, answer = gate.post("/runner/verdict", body)
    if status != 200:
        raise GateRefused(f"the gate refused the verdict (HTTP {status}): {answer[:300].decode('utf-8', 'replace')}",
                          status)
    try:
        conclusion = json.loads(answer.decode("utf-8")).get("conclusion")
    except (UnicodeDecodeError, ValueError, AttributeError):
        conclusion = None
    return {"conclusion": conclusion or "unknown", "sent": True, "verdict": verdict}
