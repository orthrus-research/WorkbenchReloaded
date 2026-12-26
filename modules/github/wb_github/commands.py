"""The runner's commands: github.runner (one round: lease, run, sign, send) and github.runner-key (this machine's
key pair). See runner.py and the gate's README (gate/README.md)."""

from __future__ import annotations

import os
from pathlib import Path

from wb_core.module import Context, EnvironmentProblem, ParamError

from . import app, runner


class _SandboxJob:
    """ci.sandbox-run as this round's child job, with ci's own configuration (its projects, hosts, image and root),
    waited for here; ``stop`` cancels it when the gate says the run was superseded."""

    def __init__(self, ctx: Context):
        from wb.client import Client
        self.ctx, self.job = ctx, None
        # A host job's process is not given WB_JOB; without it the run would be a job of its own, which neither
        # goes ahead of the queue for this round nor ends with it.
        os.environ["WB_JOB"] = ctx.job
        self.client = Client(os.environ.get("WB_URL"), os.environ.get("WB_TOKEN"))
        self.client.path_style = "posix"
        self.stopped = False

    def run(self, params: dict) -> dict:
        self.job = self.client.submit("ci.sandbox-run", params)
        self.ctx.log.info(f"ci.sandbox-run is {self.job.id}")
        while True:
            envelope = self.job.wait(timeout=30)
            if envelope.get("state") in ("settled", "cancelled", "interrupted"):
                break
            if self.ctx.cancelled.is_set():
                self.job.cancel()
                raise EnvironmentProblem("this round was cancelled")
        if envelope.get("state") != "settled":
            raise EnvironmentProblem(f"ci.sandbox-run {self.job.id} was {envelope.get('state')}")
        outcome = envelope.get("outcome")
        if outcome == "usage":
            raise ParamError(envelope.get("summary") or "ci.sandbox-run refused the run")
        if outcome == "environment":
            raise EnvironmentProblem(envelope.get("summary") or "ci.sandbox-run could not run")
        self.ctx.summary(envelope.get("summary") or "")
        return dict(envelope.get("data") or {})

    def stop(self):
        self.stopped = True
        if self.job is not None:
            self.ctx.log.warning(f"the run was superseded; cancelling {self.job.id}")
            self.job.cancel()


def _key_path(ctx: Context) -> Path:
    configured = str(ctx.config.get("key") or "")
    if not configured:
        raise EnvironmentProblem("[modules.github] key names no file; set it to where github.runner-key keeps this "
                                 "machine's key, outside every folder the container mounts")
    # A host job runs in a run folder of its own, so a path that is not absolute after ~ would land in that folder.
    path = Path(os.path.expanduser(configured))
    if not path.is_absolute():
        raise EnvironmentProblem(f"[modules.github] key is {configured}, which is not absolute; give the whole path, "
                                 "or one from ~")
    why = runner.key_outside_mounts(path, runner.mounted_folders())
    if why:
        raise EnvironmentProblem(why + "; keep the key elsewhere (under your user profile on a drive no root names)")
    return path


def runner_key(ctx: Context, bits: int = 3072):
    """Makes this machine's runner key pair, once: the private key in [modules.github] key, the public key in the
    result, to be added to the gate's runners table."""
    path = _key_path(ctx)
    if path.exists():
        raise ParamError(f"{path} exists; this machine has a key. Remove it only to replace the key, and then replace "
                         "the public key in the gate's runners table too")
    if bits < 2048:
        raise ParamError("a runner key has at least 2048 bits")
    key = app.generate_key(bits)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Written new, never over another file: the folder is the user's own, under their profile.
    with open(path, "x", encoding="ascii") as handle:
        handle.write(app.private_pem(key))
    os.chmod(path, 0o600)
    public = app.public_pem(key)
    ctx.summary(f"made a {bits}-bit runner key at {path}; add the public key to the gate's runners table")
    return {"key": str(path), "public_key": public}


def runner_round(ctx: Context):
    """One round: lease a run from the gate, run it in the sandbox here, sign the verdict and send it."""
    gate_url, runner_id = str(ctx.config.get("gate") or ""), str(ctx.config.get("runner") or "")
    if not gate_url or not runner_id:
        raise EnvironmentProblem("[modules.github] gate and runner name the gate's URL and this runner's id")
    path = _key_path(ctx)
    try:
        key = app.read_key(path.read_text(encoding="ascii"))
    except FileNotFoundError:
        raise EnvironmentProblem(f"{path} holds no key; make one with github.runner-key") from None
    except app.KeyProblem as error:
        raise EnvironmentProblem(f"{path}: {error}") from None
    gate = runner.Gate(gate_url, runner_id, key)
    status, answer = gate.post("/runner/lease", {})
    if status == 204:
        ctx.summary("the gate has no run for this runner")
        return {"leased": None, "idle": True}  # a round with nothing to do: the jobs list leaves it out
    if status != 200:
        raise EnvironmentProblem(f"the gate refused a lease (HTTP {status}): {answer[:300].decode('utf-8', 'replace')}")
    lease = runner.read_lease(answer)
    ctx.log.info(f"leased run {lease['run']}: {lease['repo']} #{lease['pull']} {lease['head'][:12]} by "
                 f"{lease['base_ref']} at {lease['base'][:12]}")
    sandbox = _SandboxJob(ctx)
    try:
        done = runner.run_lease(ctx, gate, lease, sandbox.run, sandbox.stop)
    except runner.GateRefused as error:
        if error.status not in (409, 410):
            raise EnvironmentProblem(str(error)) from None
        # superseded or expired after the last renewal: the gate completed the check itself
        done = {"conclusion": "superseded", "sent": False}
    text = (f"{lease['repo']} #{lease['pull']} {lease['head'][:12]}: "
            + (f"the gate concluded {done['conclusion']}" if done["sent"] else "superseded while it ran"))
    if done["sent"] and done["conclusion"] != "success":
        ctx.finding(text)  # the round did its work, and what it examined did not pass: a finding, not ok
    else:
        ctx.summary(text)
    return {"leased": lease["run"], "conclusion": done["conclusion"]}
