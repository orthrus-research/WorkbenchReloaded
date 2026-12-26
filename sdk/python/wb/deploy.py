"""``wb deploy``: brings a Workbench commit into service on this machine, daemon and host runner together.

    wb deploy                       gate, release, image if its inputs changed, drain, restart both, check, record
    wb deploy --commit <sha>        the same for another commit (a clean export: the checkout is never switched);
                                    wb deploy --commit <previous> is the undo
    wb deploy --wait 20m            wait longer for running jobs to end (default 10m)
    wb deploy --now                 cancel what still runs after the wait, listing it first
    wb deploy --override "<why>"    skip the gate (a broken Workbench must be able to ship its own fix)
    wb restart [--wait 10m]         drain, then restart the release in service and the host runner: no gate, no build,
                                    no new release (``restart``); one line in the deploy record
    wb restart --now                no drain: restart at once, naming the running jobs it cuts

The gate has two parts, both recorded in the release's RELEASE.json. The container pass: CI's records must show the
commit's tree passed the checks its project.toml requires (``wb check`` at that commit runs them). The host suite:
tests/run_all.py on this machine, once per tree; a pass is kept in the machine's deploy record, so a tree that
already passed runs nothing. A part of the suite that is one of the project's host checks (``on = "host"``) and that
CI's records show passed on this tree with ``ci.host-run`` (``wb check core modules``, from a clean clone on this
machine) is not run again: only the parts without such a pass run here.

The container imports Workbench from a copy of the release in its state volume (image/code.sh), so the image is
built only when its own inputs changed (``compose.image_inputs``, compared with the digest the image is labelled
with); a Python-only deploy is a restart. While draining, no new root job starts; queued jobs stay queued and run
after the restart, and nothing running is cancelled unless --now says so.

``wb restart`` is the drain and the restart alone, for a change a reload cannot apply (``wb config reload`` names
it): the release in service stays in service, the hooks keep pointing at it, and the deploy record gains a line under
``restarts``.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import compose
from . import config as wbconfig
from .client import Client, WbError

IMAGE = "wb-core:dev"


def _say(text: str, verb: str = "deploy"):
    print(f"wb {verb}: {text}", file=sys.stderr, flush=True)


def _duration(text: str) -> float:
    units = {"s": 1, "m": 60, "h": 3600}
    return float(text[:-1]) * units[text[-1]] if text and text[-1] in units else float(text)


def _record_file(config) -> Path:
    folder = wbconfig.run_folder(config)
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "deploys.json"


def _records(config) -> dict:
    path = _record_file(config)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"tested": {}, "releases": []}


def _save(config, records: dict):
    from wb_core import filelock
    filelock.write_json(_record_file(config), records)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


# -- what is deployed -----------------------------------------------------------------------------------------------
def target(root: Path, commit: str | None) -> dict:
    """The commit to deploy: ``commit`` resolved in the checkout's repository, else the checkout's HEAD (``-dirty``
    when tracked files differ from it). {commit, sha, tree, head}: head is True for the checkout's own HEAD."""
    if commit:
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "-q", f"{commit}^{{commit}}"],
                              capture_output=True, text=True)
        if done.returncode != 0 or not done.stdout.strip():
            raise ValueError(f"{commit} is not a commit in {root}'s repository (fetch it first)")
        sha = done.stdout.strip()
        return {"commit": sha, "sha": sha, "tree": _git(root, "rev-parse", f"{sha}^{{tree}}"), "head": False}
    from wb_core.identity import source_commit
    found = source_commit(root) or ""
    sha = found.split("-")[0]
    if not sha:
        raise ValueError(f"{root} has no commit")
    return {"commit": found, "sha": sha, "tree": _git(root, "rev-parse", f"{sha}^{{tree}}"), "head": True}


# -- the gate -------------------------------------------------------------------------------------------------------
def container_pass(config, root: Path, sha: str) -> dict:
    """What CI's records say about ``sha``'s tree, read on the host with no daemon: {passed, project, required,
    host, runs, reason}. ``passed`` is the whole gate list's, the host checks it lists included (``host`` names
    them); ``runs`` names the recorded runs of that tree that passed every required container check."""
    from .workspace import Workspace, WorkspaceError
    answer = {"passed": False, "project": None, "required": [], "host": [], "runs": [], "reason": None}
    try:
        workspace = Workspace(config)
        project = workspace.find(root)
        if project is None:
            answer["reason"] = (f"{root} is not a registered project, so CI keeps no record of its trees; register "
                                "its repository under [modules.ci.projects]")
            return answer
        answer["project"] = project.name
        actions = workspace.engine()
        with tempfile.TemporaryDirectory(prefix="wb-deploy-") as scratch:
            jobs = workspace.config_at(project, sha, Path(scratch))
            if jobs is None:
                answer["reason"] = f"{sha[:12]} has no {workspace.jobs_name(project)}, so it names no checks"
                return answer
            answer["required"] = list(jobs.required())
            answer["host"] = [name for name in answer["required"] if actions.on_host(jobs.jobs.get(name) or {})]
            refused = actions.gate_check(jobs, jobs.names[0], [f"refs/heads/deploy {sha} refs/heads/deploy {'0' * 40}"])
            runs, names = jobs.runs, tuple(jobs.names)
    except (WorkspaceError, OSError, subprocess.SubprocessError) as error:
        answer["reason"] = f"CI's records could not be read: {error}"
        return answer
    except Exception as error:  # the engine's own errors (actions.ToolError): a bad jobs file
        answer["reason"] = f"the jobs file could not be read: {error}"
        return answer
    if refused:
        answer["reason"] = refused[0]["reason"]
        return answer
    answer["passed"] = True
    tree = _git(root, "rev-parse", f"{sha}^{{tree}}")
    answer["runs"] = [run for run, passed in _passing_runs(Path(runs), tree, names)
                      if set(answer["required"]) - set(answer["host"]) <= passed]
    return answer


def _passing_runs(runs: Path, tree: str, names) -> list[tuple[str, set[str]]]:
    """Each recorded run that vouches for ``tree``, oldest first, with the checks it passed. A run vouches as the
    engine's passed_jobs says: it recorded every tree its jobs file names (``names``, the project's first), and none
    of them changed while it ran."""
    found = []
    for summary in sorted(runs.glob("*/summary.json")):
        try:
            data = json.loads(summary.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        tested = data.get("trees") or {}
        if data.get("treesChanged", True) or not names or not all(tested.get(n) for n in names) \
                or tested.get(names[0]) != tree:
            continue
        found.append((summary.parent.name, {n for n, r in (data.get("jobs") or {}).items()
                                            if isinstance(r, dict) and r.get("status") == "passed"}))
    return found


def host_passes(config, root: Path, sha: str) -> dict:
    """The project's host checks (``on = "host"``) at ``sha`` that CI's records show passed on its tree: {checks:
    [the host checks], passed: [those with a pass], runs: [the runs that passed them]}. Empty when the records or the
    jobs file cannot be read: the suite then runs whole."""
    from .workspace import Workspace
    answer = {"checks": [], "passed": [], "runs": []}
    try:
        workspace = Workspace(config)
        project = workspace.find(root)
        if project is None:
            return answer
        actions = workspace.engine()
        with tempfile.TemporaryDirectory(prefix="wb-deploy-") as scratch:
            jobs = workspace.config_at(project, sha, Path(scratch))
            if jobs is None:
                return answer
            answer["checks"] = [name for name, check in jobs.jobs.items() if actions.on_host(check)]
            runs, names = Path(jobs.runs), tuple(jobs.names)
        tree = _git(root, "rev-parse", f"{sha}^{{tree}}")
        for run, passed in _passing_runs(runs, tree, names):
            new = [name for name in answer["checks"] if name in passed and name not in answer["passed"]]
            if new:
                answer["passed"] += new
                answer["runs"].append(run)
    except Exception:  # noqa: BLE001 - what cannot be read is no pass: the whole suite runs
        return {"checks": [], "passed": [], "runs": []}
    return answer


def _remove(folder: Path):
    def writable(function, path, _):
        os.chmod(path, stat.S_IWRITE)
        function(path)
    shutil.rmtree(folder, onerror=writable)


def suite_parts(root: Path, sha: str) -> tuple[str, ...] | None:
    """The parts the tree's own tests/run_all.py runs (its PARTS); None when they cannot be read, and the whole
    suite runs."""
    import ast
    import re
    done = subprocess.run(["git", "-C", str(root), "show", f"{sha}:tests/run_all.py"], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    found = re.search(r"^PARTS\s*=\s*(\([^)]*\))", done.stdout, re.MULTILINE) if done.returncode == 0 else None
    try:
        parts = ast.literal_eval(found.group(1)) if found else None
    except (ValueError, SyntaxError):
        return None
    return tuple(parts) if isinstance(parts, tuple) and all(isinstance(p, str) for p in parts) and parts else None


def suite_environment(environ, root: Path, clone: Path) -> dict:
    """The environment a clone's suite runs in: the clone's own code first on PYTHONPATH, and nothing of the checkout's.
    bin/wb puts the checkout's sdk, core and host there, so a suite that inherited it would test the checkout (on
    whatever branch it stands) against the clone's daemon, and its client would refuse the version it finds."""
    def inside(entry: str) -> bool:
        try:
            Path(entry).resolve().relative_to(root.resolve())
            return True
        except (OSError, ValueError):
            return False
    kept = [e for e in str(environ.get("PYTHONPATH") or "").split(os.pathsep) if e and not inside(e)]
    from .platform import code_roots
    own = code_roots(clone)
    return {**environ, "PYTHONPATH": os.pathsep.join(own + kept)}


def host_suite(root: Path, sha: str, head: bool, parts: list[str] | None = None) -> dict:
    """Runs tests/run_all.py on this machine (only ``parts``, when given): in the checkout for its own HEAD, else in
    a shared clone at ``sha`` (its own folder, removed after), so the checkout's branch and files never change."""
    started = time.time()
    chosen = [arg for part in (parts or []) for arg in ("--part", part)]
    if head:
        done = subprocess.run([sys.executable, "-u", str(root / "tests" / "run_all.py"), *chosen], cwd=root)
    else:
        scratch = Path(tempfile.mkdtemp(prefix="wb-deploy-suite-"))
        try:
            clone = scratch / "workbench"
            subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(root), str(clone)], check=True)
            subprocess.run(["git", "-C", str(clone), "-c", "core.autocrlf=false", "checkout", "-q", "--detach", sha],
                           check=True)
            done = subprocess.run([sys.executable, "-u", str(clone / "tests" / "run_all.py"), *chosen], cwd=clone,
                                  env=suite_environment(os.environ, root, clone))
        finally:
            _remove(scratch)
    return {"passed": done.returncode == 0, "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "seconds": round(time.time() - started), **({"parts": list(parts)} if parts else {})}


def gate(config, root: Path, deployed: dict, records: dict, override: str | None) -> tuple[bool, dict]:
    """Both parts of the gate for ``deployed``: (deployable, {ci, tests}). With an override, nothing runs."""
    tree = deployed["tree"]
    ci = container_pass(config, root, deployed["sha"])
    if override:
        _say(f"the gate is skipped: {override}")
        return True, {"ci": ci, "tests": records["tested"].get(tree)}
    if not ci["passed"]:
        lacking = "the gate list has no pass" if ci.get("host") else "the container pass is missing"
        _say(f"{lacking} for tree {tree[:12]}: {ci['reason']}; run `wb check` in a worktree at "
             f"{deployed['sha'][:12]}, then deploy again (or deploy with --override)")
        return False, {"ci": ci, "tests": records["tested"].get(tree)}
    on_host = ci.get("host") or []
    contained = [name for name in ci["required"] if name not in on_host]
    _say(f"tree {tree[:12]} passed {', '.join(contained) or 'its checks'} in the container"
         + (f" (run {ci['runs'][-1]})" if ci["runs"] else "")
         + (f", and {', '.join(on_host)} of its gate list on this host" if on_host else ""))
    tested = records["tested"].get(tree)
    if tested and tested.get("passed"):
        _say(f"tree {tree[:12]} passed the host suite at {tested['at']}")
        return True, {"ci": ci, "tests": tested}
    host = host_passes(config, root, deployed["sha"])
    every = suite_parts(root, deployed["sha"]) if host["passed"] else None
    recorded = [part for part in every or () if part in host["passed"]]
    if recorded:
        parts = [part for part in every if part not in recorded]
        _say(f"tree {tree[:12]} passed {', '.join(recorded)} on this host (run {', '.join(host['runs'])}), so the "
             f"host suite runs only {', '.join(parts) or 'nothing'}")
        tested = host_suite(root, deployed["sha"], deployed["head"], parts) if parts else \
            {"passed": True, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "seconds": 0, "parts": []}
        tested["host_runs"] = host["runs"]
    else:
        _say(f"running the host suite on tree {tree[:12]} (about 15 minutes; `wb check {' '.join(host['checks'])}` "
             "records the host checks' passes first, so a deploy runs only the rest; --override skips it)"
             if host["checks"] else f"running the host suite on tree {tree[:12]} (about 15 minutes; --override "
                                    "skips it)")
        tested = host_suite(root, deployed["sha"], deployed["head"])
    records["tested"][tree] = tested
    _save(config, records)
    if not tested["passed"]:
        _say("the host suite failed, so nothing was deployed; fix it, or deploy with --override")
        return False, {"ci": ci, "tests": tested}
    return True, {"ci": ci, "tests": tested}


# -- the image ------------------------------------------------------------------------------------------------------
def image_step(release: Path, tools: list[str], tag: str = IMAGE) -> dict:
    """Builds the image from the release only when its inputs changed: {digest, built, reason, ok}."""
    digest = compose.inputs_digest(release, tools)
    reason = compose.build_reason(tag, digest, compose.image_label(tag))
    if reason is None:
        _say(f"the image's inputs are unchanged ({digest[:12]}): no image build")
        return {"digest": digest, "built": False, "reason": None, "ok": True}
    _say(f"building the image: {reason}")
    ok = compose.build(tag, tools, root=release) == 0
    return {"digest": digest, "built": True, "reason": reason, "ok": ok}


# -- the processes --------------------------------------------------------------------------------------------------
def _server(config):
    """The server deployment the config describes, or None on a workstation (whose units are the user's)."""
    from . import deployment
    found = deployment.describe(config)
    return found if found.server else None


def _restart_host_runner(config=None) -> str:
    from wb_host import startup
    return startup.restart(_server(config) if config is not None else None)


def _host_runner_start(config=None) -> str | None:
    """What the host runner's installed unit starts, or None when none is installed."""
    from wb_host import startup
    return startup.exec_start(deployment=_server(config) if config is not None else None)


def _point_hooks(wanted: str):
    if subprocess.run(["git", "config", "--global", "--get", "wb.cli"], capture_output=True,
                      text=True).stdout.strip() != wanted:
        subprocess.run(["git", "config", "--global", "wb.cli", wanted], check=True)
        _say(f"the hooks now run the release in service: git config --global wb.cli = {wanted}")


def _refresh_stubs(cli: str):
    """``wb setup --stubs`` with the new release's CLI, so every hook stub Workbench wrote is that release's (a stub
    another tool wrote is never touched), and its one line said: ``hooks: 3 stubs refreshed in <repo>, ...``. A
    stub that could not be rewritten does not undo the deploy; ``wb doctor`` goes on naming it."""
    try:
        done = subprocess.run([cli, "setup", "--stubs"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as error:
        _say(f"hooks: the stubs were not refreshed ({error}); `wb doctor` names a stale one")
        return
    said = [line for line in done.stdout.splitlines() if line.startswith("hooks:")]
    for line in said:
        _say(line)
    if done.returncode != 0:
        why = (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1]
        _say(f"hooks: wb setup --stubs did not finish ({why}); `wb doctor` names a stale stub")


def _running(client: Client) -> list:
    return [j for j in client.jobs(state="running", limit=200)]


def _named(jobs: list) -> str:
    return ", ".join(f"{j['job']} {j['command']}" for j in jobs)


def drain(client: Client, wait: str, now: bool, verb: str = "deploy") -> bool:
    """Holds new root jobs and waits for running ones; False (and the drain lifted) when some still run without
    --now. ``verb`` is the one draining (deploy or restart), for what it says."""
    def say(text: str):
        _say(text, verb)
    try:
        client.request("POST", "/v1/drain", {"on": True})
    except WbError as error:
        if error.status == 404:  # a daemon from before drains: it cannot hold new jobs, but it can list them
            say("the running daemon has no drain; it is restarted only when nothing runs (or with --now)")
        else:
            say(f"the daemon does not answer ({error}); starting it fresh")
            return True
    deadline = time.time() + _duration(wait)
    running = _running(client)
    if running:
        say(f"waiting up to {wait} for {len(running)} running job(s): {_named(running)}")
    while running and time.time() < deadline:
        time.sleep(3)
        running = _running(client)
    if running:
        if not now:
            client.request("POST", "/v1/drain", {"on": False})
            done = "deployed" if verb == "deploy" else "restarted"
            say(f"still running, so nothing was {done}: {_named(running)}; {verb} later, wait longer with --wait, or "
                + ("cancel them with --now" if verb == "deploy" else "cut them with --now"))
            return False
        for job in running:
            say(f"cancelling {job['job']} {job['command']}")
            client.job(job["job"]).cancel()
        end = time.time() + 180
        while _running(client) and time.time() < end:
            time.sleep(2)
    return True


def _host_runner_step(config, sha: str | None, health: dict, current: Path | None,
                      verb: str = "deploy") -> tuple[dict, list[str]]:
    """Restarts the host runner, then waits up to 30 s for it to run ``sha`` beside the daemon: (the daemon's last
    health, the problems: which of the two runs another commit). ``current`` is the release link the runner's unit
    should start from (None: no release is in service, so nothing is said of the unit); a ``sha`` of None takes the
    daemon's commit as the one to run."""
    from wb_core.identity import short
    started = _host_runner_start(config)
    if current is not None and started is not None and not started.startswith(str(current)):
        _say(f"the host runner's unit still starts {started}; point it at the release once with "
             f"`{current / 'bin' / 'wb'} host install --yes`", verb)
    _say(f"the host runner: {_restart_host_runner(config)}", verb)
    sha = sha or health.get("commit")
    host = None
    for _ in range(30):
        time.sleep(1)
        try:
            health = Client().health()
            host = health.get("host") or {}
            if host.get("commit") == sha or started is None:
                break
        except WbError:
            continue
    problems = []
    if health.get("commit") != sha:
        problems.append(f"the daemon runs {short(health.get('commit'))}")
    if started is not None and (host or {}).get("commit") != sha:
        problems.append(f"the host runner runs {short((host or {}).get('commit'))}")
    return health, problems


def restart(args) -> int:
    """``wb restart``: the drain and the restart of a deploy, on the release already in service (else, on a machine
    with no release yet, the checkout ``wb up`` reads): no gate, no build, no new release, and the hooks are left as
    they point. ``--now`` skips the drain and names the running jobs the restart cuts. Once the daemon is stopped, one
    line under ``restarts`` in the deploy record, whatever comes of the restart; a drain that gives up records
    nothing, since nothing was restarted."""
    from . import releases
    from wb_core.identity import short
    wait, now = getattr(args, "wait", None) or "10m", bool(getattr(args, "now", False))
    try:
        _duration(wait)
    except (ValueError, IndexError):
        _say(f"--wait takes a duration such as 10m, 90s or 1h, not {wait!r}", "restart")
        return 2
    config = wbconfig.load()
    release = releases.serving(config)
    expected = releases.info(release).get("commit") if release is not None else None
    client = Client()
    cut: list = []
    if now:
        try:
            cut = _running(client)
            _say(f"--now: no drain; the restart cuts {len(cut)} running job(s): {_named(cut)}" if cut else
                 "--now: no drain, and nothing runs", "restart")
        except WbError as error:
            _say(f"the daemon does not answer ({error}); starting it fresh", "restart")
    elif not drain(client, wait, False, verb="restart"):
        return 1
    where = f"release {release.name}" if release is not None else "this checkout (no release is in service)"
    _say(f"restarting the daemon and the host runner on {where}", "restart")
    records = _records(config)

    def record(problems: list[str], commit: str | None):
        records.setdefault("restarts", []).append({
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "release": release.name if release is not None else None,
            "commit": commit, "now": now, "cut": [j["job"] for j in cut], "problems": problems})
        records["restarts"] = records["restarts"][-100:]
        _save(config, records)

    compose.down(config)
    try:
        health = compose.up(config, release=release)  # None: the checkout, as wb up starts
    except (compose.ComposeError, wbconfig.ConfigError, subprocess.CalledProcessError) as error:
        _say(f"the daemon did not come back: {error}", "restart")
        record([f"the daemon did not come back: {error}"], expected)
        return 3
    health, problems = _host_runner_step(config, expected, health,
                                         releases.current(config) if release is not None else None, "restart")
    commit = expected or health.get("commit")
    record(problems, commit)
    if problems:
        _say("restarted with problems: " + "; ".join(problems), "restart")
        return 3
    _say(f"{short(commit)} is in service again: daemon and host runner", "restart")
    return 0


def main(args) -> int:
    root = compose.repo_root()
    if root is None:
        _say("needs a Workbench checkout")
        return 3
    if not (root / ".git").exists():
        _say(f"{root} is a release, not a checkout; run wb deploy from the Workbench checkout to deploy its commit")
        return 2
    config = wbconfig.load()
    from wb_core.identity import short
    try:
        deployed = target(root, getattr(args, "commit", None))
    except (ValueError, subprocess.CalledProcessError) as error:
        _say(str(error))
        return 2
    commit, tree = deployed["commit"], deployed["tree"]
    records = _records(config)
    _say(f"deploying {short(commit)} from {root}" + ("" if deployed["head"] else " (an export; the checkout is not "
                                                                                  "switched)"))

    # 1. The gate.
    override = args.override
    if commit.endswith("-dirty") and not override:
        _say("the checkout has uncommitted changes to tracked files; commit them, deploy a commit with --commit, or "
             "deploy with --override")
        return 2
    deployable, results = gate(config, root, deployed, records, override)
    if not deployable:
        return 1

    # 2. The release: an immutable copy of the commit, which the hooks, the CLI, the host runner and (copied into
    # its state volume) the daemon run.
    from . import releases
    tools = [str(t) for t in (config.get("core.image.tools", []) or [])]
    sha = deployed["sha"]
    release = releases.make(config, root, sha, {"tree": tree, "override": override, "tests": results["tests"],
                                                "ci": results["ci"]})
    _say(f"release {release}")

    # 3. The image, only when its inputs changed.
    image = image_step(release, tools)
    if not image["ok"]:
        _say("the image did not build; nothing was deployed")
        return 3

    # 4. The drain.
    client = Client()
    if not drain(client, args.wait, args.now):
        return 1

    # 5. Both processes, together.
    _say("restarting the daemon on the release")
    server = _server(config)
    # A server's unit runs the release in service (current), so current names the release before the unit starts.
    before = releases.point(config, release) if server else None
    compose.down(config)
    try:
        health = compose.up(config, release=release)
    except (compose.ComposeError, wbconfig.ConfigError, subprocess.CalledProcessError) as error:
        _say(f"the daemon did not come back: {error}")
        return 3
    if not server:
        before = releases.point(config, release)
    _point_hooks(releases.cli_command(config))
    _refresh_stubs(releases.cli_command(config))
    _say(f"current release: {release.name}" + (f" (was {before.name})" if before and before != release else ""))
    health, problems = _host_runner_step(config, sha, health, releases.current(config))

    # 6. Check and record: a release is the clean commit, whatever the checkout held.
    previous = (records["releases"] or [{}])[-1].get("commit")
    records["releases"].append({"commit": commit, "tree": tree, "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "override": override, "previous": previous, "tests": results["tests"],
                                "ci": {k: results["ci"].get(k) for k in ("passed", "runs", "reason")},
                                "image": {k: image[k] for k in ("digest", "built", "reason")},
                                "problems": problems})
    records["releases"] = records["releases"][-100:]
    _save(config, records)  # releases past this one and the one before it are wb gc's (class releases)
    if problems:
        _say("deployed with problems: " + "; ".join(problems))
        return 3
    _say(f"{short(commit)} is in service: daemon and host runner"
         + (f" (was {short(previous)})" if previous and previous != commit else ""))
    return 0
