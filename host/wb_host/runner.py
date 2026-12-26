"""wb-host (spec 12): runs declared host routines natively on the host for the container, one worker process
per run, holding the GPU lease for routines that need the GPU.

A host routine is a command whose ``runs_on`` includes ``host``. The container sends it with the host's paths;
the runner never runs anything a manifest does not declare.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from wb_core import types
from wb_core.manifest import Command, Module
from wb_core.requirements import find_jdks
from wb_core.service import REPO_ROOT, new_id

from . import lease as leases


@dataclass
class Run:
    id: str
    command: Command
    module: Module
    body: dict
    events: list = field(default_factory=list)
    finished: bool = False
    cancelled: threading.Event = field(default_factory=threading.Event)
    process: subprocess.Popen | None = None
    started: float = field(default_factory=time.time)
    followed: float = field(default_factory=time.monotonic)  # when the daemon last asked for its events


ABANDON_CHECK_S = 30  # how often the runner looks for runs nobody follows


def _quiet(run: Run) -> bool:
    """Whether the run is a measurement, by its command's ``quiet`` and ``quiet_if``, as the scheduler reads them
    (wb_core.scheduler): its turn of the lease then comes after the whole cooldown."""
    resources, params = run.command.resources, run.body.get("params") or {}

    def when(entry: str) -> bool:
        name, sep, value = entry.partition("=")
        return str(params.get(name)) == value if sep else params.get(name) not in (None, "", False)
    return bool(resources.get("quiet")) or any(when(entry) for entry in resources.get("quiet_if", []))


def _ended_clean(run: Run) -> bool:
    """Whether the run's worker ended with an ok result and was not cancelled. A result that says how its session
    ended (lab.run's ``clean_exit``) must say it ended in order too."""
    done = next((event for event in reversed(run.events) if event.get("kind") == "done"), {})
    return (done.get("outcome") == "ok" and not run.cancelled.is_set()
            and (done.get("data") or {}).get("clean_exit", True) is True)


class Runner:
    def __init__(self, settings, modules: list[Module], *, log=None, reload=None, stamp=None):
        self.settings = settings
        # How to read the machine's config again, and a stamp of its files: a person's edit (a project added to
        # [lab] trusted, a secret, a JDK) reaches the next run without restarting the runner.
        self._reload, self._stamp_of = reload, stamp
        self._stamp = stamp() if stamp else None
        self.modules = {m.name: m for m in modules}
        # By every name a routine has: a daemon a release behind may still send an older one.
        self.routines = {name: (m, c) for m in modules for c in m.commands if "host" in c.runs_on
                         for name in (c.full, *c.recorded)}
        self.runs: dict[str, Run] = {}
        self.cond = threading.Condition()
        self.log = log or (lambda text: print(text, flush=True))
        runner = settings.runner
        base = REPO_ROOT
        self.lab = dict(getattr(settings, "lab", None) or {})
        lab = Path(os.path.expanduser(self.lab.get("home") or runner["lab_home"]))
        self.lab_home = lab if lab.is_absolute() else (base / lab).resolve()
        self.lease_file = Path(runner.get("lease_file") or self.lab_home / "lease" / "gpu.lock")
        coordination = runner.get("coordination_dir")
        self.coordination = Path(coordination) if coordination else self.lab_home / "coordination"
        self.lane = runner.get("lane") or "workbench"
        self.token_env = [leases.TOKEN_ENV, *runner.get("token_env", [])]
        self.lane_env = [leases.LANE_ENV, *runner.get("lane_env", [])]
        self.jdks = self._find_jdks()
        self.java_home = str(runner.get("java_home") or "")
        from wb_core.identity import source_commit
        self.commit = source_commit(REPO_ROOT)  # the code this runner loaded at start; health reports it
        self.abandon_after = float(runner.get("abandon_after") or 600)
        self._gpu: tuple[float, dict | None] | None = None  # (when, what nvidia-smi said): the card does not change
        self._gpu_asking = threading.Lock()
        self._ask_gpu()  # at start, so health has the card before the daemon first asks
        self._watching = threading.Event()

    # -- runs ------------------------------------------------------------------------------------
    def deployment_env(self) -> dict:
        """The deployment a routine runs under, as the variables wb.deployment reads: the instance (the sandbox finds
        the daemon's image by its compose project), the kind, and the engine the config names (none for auto)."""
        from wb.deployment import named
        table = (getattr(self.settings, "core", None) or {}).get("deployment") or {}
        found = named(table.get("kind", "workstation"), table.get("instance", "wb"))
        env = {"WB_INSTANCE": found.instance, "WB_KIND": found.kind}
        engine = os.environ.get("WB_ENGINE") or table.get("engine") or "auto"
        if engine != "auto":
            env["WB_ENGINE"] = engine
        return env

    def start(self, name: str, body: dict) -> str:
        if name not in self.routines:
            raise KeyError(f"{name} is not a declared host routine")
        module, command = self.routines[name]
        self.refresh()  # the config as it is now: parking it or unparking it needs no restart of the runner
        if module.name in self.settings.parked:
            raise KeyError(f"{name}: module {module.name} is parked on this machine ([core.modules] park)")
        types.validate(command.params, body.get("params") or {})
        run = Run(new_id("r"), command, module, body)
        with self.cond:
            self.runs[run.id] = run
        threading.Thread(target=self._run, args=(run,), name=f"run-{run.id}", daemon=True).start()
        if not self._watching.is_set():
            self._watching.set()
            threading.Thread(target=self._watch, name="abandoned runs", daemon=True).start()
        return run.id

    def abandoned(self, now: float | None = None) -> list[str]:
        """Cancels every run still going that the daemon has not asked about for ``abandon_after``: the daemon that
        started it stopped or restarted (and marked its job interrupted), so the run would hold the GPU lease and
        the machine for a result nobody receives. Returns the runs it cancelled."""
        now = time.monotonic() if now is None else now
        with self.cond:
            gone = [run for run in self.runs.values() if not run.finished and not run.cancelled.is_set()
                    and now - run.followed > self.abandon_after]
        for run in gone:
            self.log(f"{run.id} {run.command.full} (job {run.body.get('job')}): nobody asked about it for "
                     f"{now - run.followed:.0f} s, so its daemon is gone; cancelling it")
            self.cancel(run.id)
        return [run.id for run in gone]

    def _watch(self):
        while True:
            time.sleep(ABANDON_CHECK_S)
            try:
                self.abandoned()
            except Exception as error:  # noqa: BLE001 - the watch must outlive one bad pass
                self.log(f"abandoned runs: {type(error).__name__}: {error}")

    def _emit(self, run: Run, event: dict):
        with self.cond:
            event = dict(event, seq=len(run.events) + 1)
            run.events.append(event)
            self.cond.notify_all()

    def _run(self, run: Run):
        token = None
        held = None
        clean = False
        try:
            if run.command.resources.get("gpu"):
                self._emit(run, {"kind": "progress", "ts": time.time(), "phase": "lease",
                                 "msg": "waiting for the GPU lease"})
                lease, lane, token = leases.acquire(
                    self.lease_file, self.coordination, note=f"workbench {run.command.full}", job=run.body.get("job", ""),
                    cancelled=run.cancelled, lane_name=self.lane, quiet=_quiet(run),
                    report=lambda why: self._emit(run, {"kind": "log", "ts": time.time(), "level": "INFO",
                                                        "msg": f"lease: {why}"}))
                held = (lease, lane)
                self._emit(run, {"kind": "log", "ts": time.time(), "level": "INFO", "msg": "GPU lease taken"})
            self._spawn(run, token)
            clean = _ended_clean(run)
        except InterruptedError:
            self._emit(run, {"kind": "done", "ts": time.time(), "outcome": "cancelled", "summary": "cancelled", "data": {}})
        except Exception as error:  # noqa: BLE001
            self._emit(run, {"kind": "done", "ts": time.time(), "outcome": "environment",
                             "summary": f"host runner: {type(error).__name__}: {error}", "data": {}})
        finally:
            if held:
                leases.release(held[0], held[1], self.coordination, clean)
            with self.cond:
                run.finished = True
                self.cond.notify_all()

    def refresh(self) -> bool:
        """Reads the config again when its files changed since the runner last read them; True when it did."""
        if not (self._reload and self._stamp_of):
            return False
        stamp = self._stamp_of()
        if stamp == self._stamp:
            return False
        settings = self._reload()
        self.settings, self._stamp = settings, stamp
        self.lab = dict(getattr(settings, "lab", None) or {})
        runner = settings.runner
        self.jdks = self._find_jdks()
        self.java_home = str(runner.get("java_home") or "")
        self.log("config changed: read again ([lab], secrets, JDKs)")
        return True

    def _find_jdks(self) -> dict[str, str]:
        """The host's JDKs as its folders hold them now, then those [runner] jdks names."""
        named = self.settings.runner.get("jdks") or {}
        return {**find_jdks(self.settings), **{str(k): str(v) for k, v in named.items()}}

    def _spawn(self, run: Run, token: str | None):
        self.refresh()
        self.jdks = self._find_jdks()  # a JDK installed since the runner started changes no config file
        work = self.lab_home / "runs" / run.id
        work.mkdir(parents=True, exist_ok=True)
        (work / "cancel").unlink(missing_ok=True)
        out = run.body.get("out") or str(work / "out")
        sys_path = list(dict.fromkeys(str(m.directory.parent) for m in self.modules.values()))
        from wb.platform import code_roots
        sys_path += code_roots(REPO_ROOT)
        secrets = {name: os.path.expanduser(entry["host"]) for name, entry in self.settings.secrets.items()}
        spec = {"job": run.body.get("job") or run.id, "command": run.command.full, "module": run.module.name,
                "handler": run.command.handler, "mode": "run",
                "params": types.validate(run.command.params, run.body.get("params") or {}),
                "work": str(work / "work"), "out": out, "module_config": run.body.get("module_config") or {},
                "secrets": secrets, "jdks": self.jdks, "quote": run.body.get("quote"), "machine": "host",
                "path_style": "posix", "roots": [], "sys_path": sys_path, "lab": self.lab,
                "env": {"WB_LAB_HOME": str(self.lab_home), "WB_HOST_RUN": run.id,
                        "WB_LEASE_FILE": str(self.lease_file), "WB_COORDINATION_DIR": str(self.coordination),
                        **self.deployment_env()}}
        env = dict(os.environ, PYTHONUNBUFFERED="1",
                   PYTHONPATH=os.pathsep.join(sys_path + [os.environ.get("PYTHONPATH", "")]).strip(os.pathsep))
        env.update({f"JAVA_HOME_{key}_X64": home for key, home in self.jdks.items() if key.isdigit()})
        if self.java_home in self.jdks:
            env["JAVA_HOME"] = self.jdks[self.java_home]
        if token:
            env.update({name: token for name in self.token_env})
            env.update({name: self.lane for name in self.lane_env})
        # The worker reads its job from the spec; the command line names it for lease.lanes_of, which finds the lanes
        # that commands inside this job take.
        if run.cancelled.is_set():
            raise InterruptedError("cancelled before its worker started")
        process = subprocess.Popen([sys.executable, "-m", "wb_core.worker", str(spec["job"])], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                   errors="replace", env=env, cwd=str(work))
        run.process = process
        if run.cancelled.is_set():  # it came while the worker started, when cancel() had no process to tell
            process.kill()  # it waits for its job, so it has nothing to clean up
            process.communicate()
            raise InterruptedError("cancelled as its worker started")
        process.stdin.write(json.dumps(spec) + "\n")
        process.stdin.flush()
        process.stdin.close()  # cancelling uses the cancel file (see wb_core.worker)

        def pump_stderr():
            for line in process.stderr:
                if line.strip():
                    self._emit(run, {"kind": "log", "ts": time.time(), "level": "DEBUG", "msg": line.rstrip()})
        threading.Thread(target=pump_stderr, daemon=True).start()
        got_done = False
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            got_done = got_done or event.get("kind") in ("done", "requote")
            self._emit(run, event)
        process.wait()
        if not got_done and run.cancelled.is_set():  # stopped before its handler began, or killed by the cancel
            raise InterruptedError("cancelled")
        if not got_done:
            self._emit(run, {"kind": "done", "ts": time.time(), "outcome": "environment",
                             "summary": f"host worker exited {process.returncode} without a result", "data": {}})

    def cancel(self, run_id: str):
        run = self.runs[run_id]
        run.cancelled.set()
        if run.process and run.process.poll() is None:
            self._tell(run)

    def _tell(self, run: Run):
        """Tells a run's worker that it is cancelled (see wb_core.worker)."""
        (self.lab_home / "runs" / run.id / "cancel").write_text("cancel", encoding="ascii")

    def events(self, run_id: str, after: int, wait: float) -> dict:
        run = self.runs[run_id]
        run.followed = time.monotonic()
        deadline = time.monotonic() + wait
        with self.cond:
            while len(run.events) <= after and not run.finished:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(min(remaining, 1.0))
            batch = run.events[after:]
        return {"events": batch, "finished": run.finished and len(run.events) <= after + len(batch),
                "heartbeat": time.time()}

    def gpu(self) -> dict | None:
        """The card's name, driver and memory as nvidia-smi last said them. Asking is slow, and hangs while a game
        holds the card, so health never waits for it: a stale answer is refreshed in the background, by one asker at
        a time, and the last answer stands meanwhile."""
        if not self._gpu or time.monotonic() - self._gpu[0] >= 300:
            self._ask_gpu()
        return self._gpu[1] if self._gpu else None

    def _ask_gpu(self):
        if not self._gpu_asking.acquire(blocking=False):
            return  # an ask is under way
        threading.Thread(target=self._asked_gpu, name="nvidia-smi", daemon=True).start()

    def _asked_gpu(self):
        known = self._gpu[1] if self._gpu else None
        try:
            if not shutil.which("nvidia-smi"):
                self._gpu = (time.monotonic(), None)
                return
            try:
                done = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total,"
                                       "pcie.link.gen.current,pcie.link.width.current", "--format=csv,noheader"],
                                      capture_output=True, text=True, timeout=10)
            except (subprocess.TimeoutExpired, OSError):
                self._gpu = (time.monotonic() - 240, known)  # ask again in a minute
                return
            if done.returncode == 0 and done.stdout.strip():
                fields = [p.strip() for p in done.stdout.strip().splitlines()[0].split(",")] + ["", "", "", ""]
                known = {"name": fields[0], "driver": fields[1], "memory": fields[2]}
                if fields[3] and fields[4]:  # the link it runs at now, as nvidia-smi says it (wb status shows it)
                    known["pcie"] = f"gen{fields[3]} x{fields[4]}"
            self._gpu = (time.monotonic(), known)
        finally:
            self._gpu_asking.release()

    def health(self) -> dict:
        gpu = self.gpu()
        holder = leases.owner(self.lease_file) if leases.occupied(self.lease_file) else None
        return {"ok": True, "commit": self.commit, "gpu": gpu, "lab_home": str(self.lab_home),
                "lease_file": str(self.lease_file),
                "lease": {"held": holder is not None, "by": (holder or {}).get("lane") or (holder or {}).get("name")},
                "routines": sorted({c.full for _, c in self.routines.values()}),
                "running": sum(1 for r in self.runs.values() if not r.finished)}


class _Handler(BaseHTTPRequestHandler):
    server: "HostServer"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body):
        raw = json.dumps(body, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        if host not in self.server.allowed:
            self._send(421, {"error": f"Host {host!r} is not served here"})
            return False
        expected = "Bearer " + self.server.token
        if not hmac.compare_digest((self.headers.get("Authorization") or "").encode(), expected.encode()):
            self._send(401, {"error": "missing or wrong token"})
            return False
        return True

    def do_GET(self):
        if not self._check():
            return
        parsed = urllib.parse.urlsplit(self.path)
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        runner = self.server.runner
        if parsed.path == "/v1/health":
            return self._send(200, runner.health())
        match = re.match(r"^/v1/runs/(r_\w+)/events$", parsed.path)
        if match and match.group(1) in runner.runs:
            return self._send(200, runner.events(match.group(1), int(query.get("after", 0)),
                                                 min(float(query.get("wait", 0)), 30)))
        self._send(404, {"error": "no such route or run"})

    def do_POST(self):
        if not self._check():
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except ValueError:
            return self._send(400, {"error": "body is not JSON"})
        runner = self.server.runner
        match = re.match(r"^/v1/routines/([\w.\-]+)$", self.path)
        if match:
            try:
                return self._send(202, {"run": runner.start(match.group(1), body)})
            except KeyError as error:
                return self._send(404, {"error": str(error)})
            except types.ValueError_ as error:
                return self._send(400, {"error": str(error)})
        match = re.match(r"^/v1/runs/(r_\w+)/cancel$", self.path)
        if match and match.group(1) in runner.runs:
            runner.cancel(match.group(1))
            return self._send(200, {"cancelled": True})
        self._send(404, {"error": "no such route or run"})


class HostServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not issubclass(sys.exc_info()[0] or Exception, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            super().handle_error(request, client_address)

    def __init__(self, runner: Runner, token: str, port: int):
        self.runner, self.token = runner, token
        super().__init__(("127.0.0.1", port), _Handler)
        port = self.server_address[1]
        # The names the core calls this loopback by, per engine (wb.deployment): the host's own network, Docker
        # Desktop's host name, and rootless Docker's way to the host (RootlessKit forwards it to this loopback).
        from wb.deployment import ROOTLESS_HOST
        self.allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"host.docker.internal:{port}",
                        f"{ROOTLESS_HOST}:{port}"}
