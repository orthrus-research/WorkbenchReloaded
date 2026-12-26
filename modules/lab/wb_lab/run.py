"""lab.run: one session of an instance lab.build made, started from its receipt (instance.json) and nothing else.

Kinds:

- ``open``: a person plays. The server starts, the client joins, and lines appended to the session's
  ``commands.txt`` are sent to the server's console until the client is closed (or the limit); a line that starts
  with ``client `` is a request to the client's fixture instead (the client channel, below), and the line
  ``session close`` closes the game for whoever cannot (a hidden desktop has nobody at it): once the client's
  requests are answered, the client's windows are asked to close, or its processes to end, and the session ends as
  it does when a person closes the game.
- ``tour``: the views of a tour file, each captured by the game, then filed as ``tour/NN-<label>.png``. How the game
  is driven through them is the launch's ``tour`` rules (from its ``[launch.<name>.tour]``): the server commands
  that set the world up, the client's JVM properties that turn its capture on, and the client console line that says
  a view was captured. Between views the player is teleported, in steps when the height changes a lot.
  A view with a ``route`` (a wb/route/v1 file from drive.path, its path absolute or beside the tour) is flown after
  its capture: the client's drive agent (mods/drive-agent, a member with -Dwb.driver=true) applies the route's poses
  tick by tick, logs ``WB ROUTE done``, and the view's end is captured once the game settles there, filed as
  ``NN-<label>-end.png``. A route that the server would refuse (a cut, a step over the server's movement limit, a
  start away from its view) is refused before the session starts; its SHA-256 goes into session.json.
- ``measure``: a tour that is evidence: quiet (nothing else runs on the machine), on a fresh copy of the instance's
  template (or, with ``copy=false``, the named instance itself), and only when the instance was built from the
  launch file the request names.
- ``driver``: the launch's declared driver (``drivers.<name>`` in the launch file), a trusted project's program
  that starts its own JVMs from the instance; it gets the turn token, the lease, the instance.json path, the session
  folder and the launch file in Workbench's own variables and the names ``[lab] env`` adds, and the runtime cache the
  receipt's ``{cache}`` paths are under by the name ``[lab] env`` gives ``cache``. Its command line may name
  ``{python}``, ``{root}`` (the project's tree it runs from: ``driver_root``, which wb play sets to the worktree the
  launch was resolved from), ``{instance}``, ``{instance_json}``, ``{session}`` (the folder), ``{session_id}`` and
  ``{launch}``, and ``{channel}``. The play's own arguments for the driver (``driver_args``, ``wb play --driver NAME --
  ARG...``) go where its command line has the word ``{args}``, else after its last word, each one word as given: no
  shell reads them, and no placeholder in them is filled. They go into session.json (``inputs.driver_args``) and never
  into the template. A driver whose game is meant to refuse to start declares ``expect = "refused"``
  and ``refusal`` (the pattern of the line it prints once the game refused); a driver that starts only a dedicated
  server and passes by its own result line declares ``expect = "server"`` and ``pass`` (the pattern of that line).
  Either runs only with ``desktop=hidden``, and no window of the client there plus that line settle ``ok``, while a
  window, or no such line, is a finding. session.json records the verdict's parts under ``refusal`` or
  ``server_only``. A session cancelled while its driver runs (a cancel, or Ctrl+C) is recorded ``cancelled``, and
  nothing is concluded from the windows it did not get to draw.

Every session has a client channel, ``<session>/channel`` (``wb_lab.channel``): a launch's JVM arguments name it as
``{channel}`` (and the session's folder as ``{session}``), filled in when the session starts the game, so a product's
test-only fixture mod reads requests there and writes its answers beside them. An open session writes the requests of
its ``client`` lines one at a time and records each answer in session.json; lab.send sends one from anywhere.

``desktop=hidden`` starts the client on a hidden desktop of its own (``wb_lab.desktop``, a headless sway on Linux): the
game runs and draws there but never takes the input, focus, keyboard or mouse; session.json records the desktop, the
window classes the client opened on it and that it never had the input. A desktop that cannot be made refuses the
session. A driver session makes the desktop for the client its driver starts: the driver gets its name in ``WB_DESKTOP``
(``{desktop}`` in its command line) and the launcher that starts a command there in ``WB_DESKTOP_LAUNCHER``
(``{desktop_launcher}``: ``python -I <launcher> --desktop <name> -- <command>``, or ``wb_lab.desktop.start_on``).

Before anything starts the session checks the instance against its receipt: every file under ``{cache}`` and
``{jdk:N}`` and every placed member by SHA-256. The JDK is found by the build the receipt names (the Store's, or the
one ``jdk`` names): a JDK of another build is refused, the same build at another path is accepted.

What a session chooses is its own and goes into ``session.json``, never into the template: the port (``{port}``),
JVM options (``jvm``), the window, view distances (``view``, the base's view keys), file edits (``edits``) and the
tour. Edited files are put back when the session ends. ``debug`` opens JDWP on loopback for the client, the server
or both, writes an attach configuration (``attach/launch.json``, for VS Code) and marks the session as not evidence.

The world is chosen by ``wb_lab.worlds``: by default the instance's own when its world key (seed, layout scale,
definitions) and writer build are the session's, else the settled world kept for that key and writer, else a
fresh one; ``keep_world`` plays on a world set aside or written by another build, ``fresh_world`` on a fresh one
(every world part removed link-first). An open session matches by the key alone (the launch's ``world = "writer"``
makes it match the writer too, and a tour's ``world = "key"`` makes it match the key alone; a measure always matches
both): it plays the world of its key whatever build wrote it, says ``world: reusing the one written by <sha> (this
build is <sha>)``, and session.json's ``world`` records ``writer_mismatch``. An open or tour session whose server
stopped by itself keeps its world as the kept world of its key and writer; session.json's ``world`` says which world
was played and what was kept.

session.json names its holder (``holder``: the pid of the process that runs the session, when it started and on which
host), so a session whose holder is gone reads as lost, not running (``wb session``); a tour's ``progress`` says how
many of its views are captured as it goes.

A stop sends the server ``stop`` and waits at least 180 s for its own exit before the tree is killed. On a failure
the session names the decisive line (the launch's ``failures`` patterns first, then Workbench's), the crash report
and the next command.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from wb_core import process as owned_processes
from wb_core.module import Cancelled, Context, EnvironmentProblem, ParamError, sha256_file

from . import channel as channels
from . import desktop as desktops
from . import idle as idles
from . import instance as instances
from . import machine as machines
from . import process as processes
from . import worlds
from .store import MARKER, Store

SCHEMA = "wb.lab.session/1"
SESSION = "session.json"
KEPT = "kept.json"
KINDS = ("open", "tour", "measure", "driver")
SIDES = ("server", "client")
READY = re.compile(r"Done \(")
READY_TIMEOUT = 600.0
JOIN_TIMEOUT = 120.0
STOP_GRACE = 180.0  # the least a server is given to stop by itself before its tree is killed
TOUCHED = "touched"  # in a session's folder: its time says when a verb last used the session
CLOSE_GRACE = 30.0  # what a client asked to close (session close) is given, each way it is asked, to end by itself
TOUR_LIMIT = 90 * 60.0
DEBUG_PORTS = {"client": 5005, "server": 5006}
SESSION_VALUE = re.compile(r"\{(port|channel|session)\}")  # what a session fills in a receipt's command lines
ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
# Tried after the launch's own failure patterns, most telling first.
FAILURES = (r"^Description: ", r"EXCEPTION_ACCESS_VIOLATION|# A fatal error has been detected",
            r"^Exception in thread ", r"^Caused by: ", r"\b[A-Za-z.]+(Exception|Error): ")
BARE_VIEW_KEYS = ("horizontal", "client_render")  # what a tour's bare viewDistance sets
ROUTE_FORMAT = "wb/route/v1"
# The most a route may move the player in one game tick: the server refuses a move over 10 blocks in one packet
# ("moved too quickly"), spectators included, so a route keeps a margin under it.
ROUTE_STEP = 8.0
ROUTE_START = 1.0  # how far a route's first pose may be from its view's position, in blocks
TICKS = 20.0  # game ticks a second: the drive agent applies one pose a tick
AGENT_TIMEOUT = 30.0  # how long a session waits for the drive agent to take a route
ROUTE_DONE = re.compile(r"WB ROUTE done (?P<name>\S+) poses=(?P<poses>\d+) frames=(?P<frames>\d+) "
                        r"planned=(?P<planned>[\d.]+)s actual=(?P<actual>[\d.]+)s ticks=(?P<ticks>\d+)")
TOUR_DEFAULTS = {"setup": [], "spawn": "setworldspawn {x} {y} {z}", "joined": "joined the game", "spectator": True,
                 "client_jvm": [], "captured": "", "capture_timeout": 900, "step": 32, "pause": 5.0,
                 "leave": ["kick {player} Tour finished"], "leave_seconds": 12, "screenshots": "screenshots"}
ENV = {"token": "WB_TURN_TOKEN", "lane": "WB_TURN_LANE", "lease": "WB_LEASE_FILE",
       "coordination": "WB_COORDINATION_DIR", "instance": "WB_INSTANCE", "session": "WB_SESSION",
       "launch": "WB_LAUNCH", "channel": "WB_CHANNEL", "cache": "WB_RUNTIME_CACHE"}
DESKTOPS = ("", "hidden")
# What a driver may declare of its session instead of the window the game draws: the key of its line's pattern, where
# session.json records the verdict, and how a finding says what the driver expects.
EXPECTS = {"refused": {"pattern": "refusal", "record": "refusal", "what": "expects the game to refuse"},
           "server": {"pattern": "pass", "record": "server_only", "what": "starts only a server"}}
OBSERVE = 5.0  # how often a session notes which desktop has the input
ARGS = "{args}"  # the word of a driver's command line that the play's arguments for it replace
WORLD_MATCHES = worlds.MATCHES


def functional(launch: dict, driver: str | None) -> bool:
    """Whether the launch declares the driver functional: it passes or fails with no timing, so its play claims no
    quiet machine. Only the declaration says so; without it a driver is a measurement."""
    entry = (launch.get("drivers") or {}).get(driver or "")
    return isinstance(entry, dict) and entry.get("functional") is True


class Failed(Exception):
    """The session failed: a process exited, a wait ran out. ``where`` names the side to look at."""

    def __init__(self, message: str, where: str | None = None):
        super().__init__(message)
        self.where = where


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def first_line(patterns: list[str], texts: list[str]) -> str | None:
    """Why a session failed, by failure patterns: tried in order, most telling first, each over every text; the
    first line one finds, shortened."""
    for pattern in patterns:
        regex = re.compile(pattern)
        for text in texts:
            for line in text.splitlines():
                if regex.search(line):
                    line = line.strip()
                    return line if len(line) <= 240 else line[:237] + "..."
    return None


def sessions_root(ctx: Context) -> Path:
    """Where lab.run keeps its sessions: ``[modules.lab] sessions``, else ``<lab home>/sessions``. Another module's
    command (drive.send) reads the lab's setting from the machine config."""
    configured = str((ctx.config if ctx.module == "lab" else _lab_config()).get("sessions") or "")
    return instances.Machine().path(configured) if configured else machines.home(ctx) / "sessions"


def _lab_config() -> dict:
    try:
        from wb import config as wbconfig
        return {"sessions": wbconfig.load().get("modules.lab.sessions") or ""}
    except Exception:  # noqa: BLE001 - no machine config (a test, a bare checkout): the default
        return {}


def write_json(path: Path, value):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=1, default=str) + "\n", encoding="utf-8")
    os.replace(temporary, path)


# --- the receipt, checked ---------------------------------------------------------------------------------------------


def _release(home: Path) -> dict[str, str]:
    info = {}
    release = home / "release"
    if release.is_file():
        for line in release.read_text(encoding="utf-8", errors="replace").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                info[key.strip()] = value.strip().strip('"')
    return info


def find_jdk(receipt: dict, launch: dict, given: str | None) -> tuple[str, Path, str]:
    """The receipt's JDK root (``jdk:N``), its home and its build: ``given`` (a JDK home) or the Store's by the build
    the receipt names. A JDK of another build is refused here; its bytes are checked with the other files."""
    (major, entry), = receipt["jdk"].items()
    build = str(entry["build"])
    if given:
        home = Path(given)
        if not (home / "bin").is_dir():
            raise ParamError(f"jdk: {given} is no JDK home (no bin folder)")
    else:
        home = instances.jdk_home(Path(launch["store"]), build, receipt["system"])
    found = _release(home).get("JAVA_RUNTIME_VERSION", "")
    if found != build:
        raise ParamError(f"the JDK at {home} is build {found or 'unknown'}, and instance {receipt.get('name')} was built "
                         f"and recorded on {build}: refused before start (give jdk=<a home of {build}>, or build an "
                         "instance on the other JDK)")
    return f"jdk:{major}", home, build


def _hash(path: Path) -> str | None:
    try:
        return sha256_file(path)
    except OSError:
        return None


def verify(receipt: dict, roots: dict[str, Path]) -> list[str]:
    """Every file of the receipt under ``{cache}`` and ``{jdk:N}``, and every placed member, hashed again: the
    differences, each named."""
    wanted = {}
    for key, entry in receipt["files"].items():
        root = key[1:key.index("}")]
        if root != "instance":
            wanted[key] = entry["sha256"]
    for member in receipt.get("members") or []:
        for placed in member["placed"]:
            wanted[placed] = member["sha256"]
    paths = {key: Path(instances.expand([key], {n: str(r) for n, r in roots.items()})[0]) for key in wanted}
    with ThreadPoolExecutor(max_workers=8) as pool:
        actual = dict(zip(paths, pool.map(_hash, paths.values())))
    problems = []
    for key, digest in wanted.items():
        if actual[key] is None:
            problems.append(f"{key} is missing ({paths[key]})")
        elif actual[key] != digest:
            problems.append(f"{key} is {actual[key][:12]}, not the receipt's {digest[:12]}")
    return sorted(problems)


# --- the machine ---------------------------------------------------------------------------------------------------


def gpu() -> dict:
    """The GPU's name and driver version: nvidia-smi where it is on PATH, else unknown."""
    if shutil.which("nvidia-smi"):
        try:
            done = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                                  capture_output=True, text=True, timeout=15)
            if done.returncode == 0 and done.stdout.strip():
                name, driver = [p.strip() for p in done.stdout.strip().splitlines()[0].split(",")[:2]]
                return {"name": name, "driver": driver, "source": "nvidia-smi"}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return {"name": "unknown", "driver": "unknown", "source": None}


def free_port(preferred: int | None = None) -> int:
    if preferred:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# --- session inputs ------------------------------------------------------------------------------------------------


def parse_jvm(items: list) -> dict[str, list[str]]:
    """``jvm`` items: ``-X`` for both sides, ``client:-X`` or ``server:-X`` for one."""
    out = {"server": [], "client": []}
    for item in items or []:
        side, sep, value = str(item).partition(":")
        if sep and side in SIDES and value.startswith("-"):
            out[side].append(value)
        elif str(item).startswith("-"):
            for name in SIDES:
                out[name].append(str(item))
        else:
            raise ParamError(f"jvm: {item!r} is not a JVM option (-X, client:-X or server:-X)")
    return out


EDIT = re.compile(r"^(server|client)/([^:]+):([^=]+)=(.*)$")


def parse_edit(text: str) -> tuple[str, str, str, str]:
    match = EDIT.match(str(text))
    if not match or ".." in match.group(2).replace("\\", "/").split("/"):
        raise ParamError(f"edits: {text!r} is not <server|client>/<file in the instance>:<key>=<value>")
    return match.groups()


def view_edits(base: dict, view: dict) -> list[str]:
    """``view`` keys (the base's ``views``) as edits."""
    known = base.get("views") or {}
    out = []
    for key, value in (view or {}).items():
        if key not in known:
            raise ParamError(f"view: {key!r} is no view key of the base (known: {', '.join(sorted(known)) or 'none'})")
        if not str(value).lstrip("-").isdigit():
            raise ParamError(f"view: {key}={value!r} is not a whole number")
        out += [f"{target}={value}" for target in known[key]]
    return out


def tour_distances(base: dict, declared, name: str) -> dict:
    """A tour's ``viewDistance`` as ``view`` keys of the base: a table of named distances (clientRender is
    client_render), or a bare number of chunks (0: none), the horizontal distance and the client's render distance (those of
    the two the base has; the vertical distance stays as the instance has it)."""
    def chunks(value) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if declared is None or declared == 0 and chunks(declared):  # 0 declares none, as the tour format reads it
        return {}
    if chunks(declared):
        known = base.get("views") or {}
        keys = [key for key in BARE_VIEW_KEYS if key in known]
        if not keys:
            raise ParamError(f"tour: {name} gives a bare viewDistance, and the base has neither of "
                             f"{', '.join(BARE_VIEW_KEYS)}; name its view keys in a table")
        return {key: declared for key in keys}
    if isinstance(declared, dict) and all(chunks(value) for value in declared.values()):
        names = {"clientRender": "client_render"}
        return {names.get(str(key), str(key)): value for key, value in declared.items()}
    raise ParamError(f"tour: {name} has viewDistance {declared!r}: chunks, or a table of named chunks")


def set_key(text: str, key: str, value: str, name: str) -> str:
    """Sets ``key`` in a properties (``key=value``), options (``key:value``) or Forge config (``X:key=value``) text,
    keeping its separator and indentation; a missing key is added in the file's own form, except in a Forge config."""
    pattern = re.compile(r"^(\s*" + re.escape(key) + r"\s*)([=:])(.*)$", re.MULTILINE)
    if pattern.search(text):
        return pattern.sub(lambda m: m.group(1) + m.group(2) + value, text, count=1)
    if name.endswith(".cfg"):
        raise ParamError(f"edits: {name} has no {key}")
    separator = ":" if name == "options.txt" else "="
    return text + ("" if text.endswith("\n") or not text else "\n") + f"{key}{separator}{value}\n"


# --- processes -----------------------------------------------------------------------------------------------------


def start(argv: list[str], cwd: Path, env: dict) -> subprocess.Popen:
    """A game process with its console on a pipe and its stdin for commands, and no console window of its own,
    started by the core so it dies with whatever owns this process's tree (a worker, or wb play)."""
    try:
        return owned_processes.start(argv, cwd=str(cwd), env=env, stdin=True, owned=True)
    except owned_processes.StartError as error:
        raise EnvironmentProblem(str(error)) from None


class Side:
    def __init__(self, name: str, process: subprocess.Popen, console: processes.Console, started: float):
        self.name, self.process, self.console, self.started = name, process, console, started
        self.position = 0

    def alive(self) -> bool:
        return self.process.poll() is None


class Session:
    def __init__(self, ctx: Context, p: dict):
        self.ctx, self.p = ctx, p
        self.t0 = time.monotonic()
        self.timings: dict[str, float] = {}
        self.sides: dict[str, Side] = {}
        self.restore: dict[Path, bytes | None] = {}
        self.record: dict = {}
        self.failure: Failed | None = None
        self.cancelled = False  # set when the session was cancelled (a cancel, or Ctrl+C): nothing is concluded then
        self.stopped = None
        self.desktop: desktops.HiddenDesktop | None = None
        self.relay: channels.Relay | None = None

    def mark(self, name: str):
        self.timings[name] = round(time.monotonic() - self.t0, 3)

    # -- setting up ----------------------------------------------------------------------------------------------
    def open(self):
        ctx, p = self.ctx, self.p
        kind = p["kind"]
        if kind not in KINDS:
            raise ParamError(f"kind: {kind!r} is none of {', '.join(KINDS)}")
        if not os.environ.get("WB_TURN_TOKEN"):
            raise EnvironmentProblem("lab.run must run under the GPU lease: wb-host takes it for this routine, and "
                                     "wb gpu run -- <command> gives any command a turn")
        machine = instances.Machine()
        root = instances._lab_root(ctx, machine)
        folder = root / p["instance"]
        receipt_path = folder / instances.RECEIPT
        if not receipt_path.is_file():
            raise ParamError(f"instance {p['instance']}: {folder} has no {instances.RECEIPT} (lab.build makes one)")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if receipt.get("schema") != instances.SCHEMA:
            raise ParamError(f"instance {p['instance']}: its receipt is not {instances.SCHEMA}")
        launch_path = folder / instances.LAUNCH_COPY
        if not launch_path.is_file() or sha256_file(launch_path) != receipt["launch"]["sha256"]:
            raise ParamError(f"instance {p['instance']}: its launch.json is not the one its receipt names")
        launch = json.loads(launch_path.read_text(encoding="utf-8"))
        self.not_evidence = []
        if p.get("debug"):
            self.not_evidence.append(f"debug={p['debug']}: JDWP is open")
        if p.get("no_rebuild"):
            self.not_evidence.append("no_rebuild: members compiled against other bytes were not rebuilt")
        if kind == "measure":
            if self.not_evidence:
                raise ParamError("measure refuses a session that is not evidence: " + "; ".join(self.not_evidence))
            if not p.get("launch"):
                raise ParamError("measure names the launch file it measures (launch=<launch.json>)")
            wanted = sha256_file(Path(p["launch"]))
            if wanted != receipt["launch"]["sha256"]:
                raise ParamError(f"instance {p['instance']} was built from launch {receipt['launch']['sha256'][:12]}, "
                                 f"not the {wanted[:12]} measure names; build one from it (lab.build)")
        if kind in ("tour", "measure") and not p.get("tour"):
            raise ParamError(f"a {kind} session names its tour (tour=<file>)")
        if kind == "driver":
            drivers = launch.get("drivers") or {}
            if not p.get("driver") or p["driver"] not in drivers:
                raise ParamError(f"driver: name one the launch declares ({', '.join(sorted(drivers)) or 'none'})")
            machines.require_trusted(ctx, str(launch.get("project") or ""), f"driver {p['driver']}")
            expect = EXPECTS.get((drivers[p["driver"]] or {}).get("expect"))
            if expect is not None and p.get("desktop") != "hidden":
                raise ParamError(f"driver {p['driver']} {expect['what']}, which only a hidden desktop shows "
                                 "(no window of the client is seen there): give desktop=hidden")
        if p.get("driver_args") and kind != "driver":
            raise ParamError(f"driver_args: a {kind} session runs no driver to take them (kind=driver)")
        if launch.get("world") is not None and launch["world"] not in WORLD_MATCHES:
            raise ParamError(f"the launch's world is {launch['world']!r}, none of {', '.join(WORLD_MATCHES)}")
        if p.get("fresh_world") and p.get("keep_world"):
            raise ParamError("fresh_world and keep_world ask for two worlds: give one")
        if p.get("desktop") not in (None, *DESKTOPS):
            raise ParamError(f"desktop: {p['desktop']!r} is none of hidden or empty (the person's own desktop)")
        if p.get("desktop") == "hidden" and desktops.unavailable():
            raise EnvironmentProblem(f"desktop=hidden: {desktops.unavailable()}; nothing falls back to the person's "
                                     "desktop")
        self.id = p.get("session") or new_id()
        if not ID.match(self.id):
            raise ParamError(f"session: {self.id!r} is not an id like 20261124-101500-a1b2c3")
        self.folder = sessions_root(ctx) / self.id
        self.folder.mkdir(parents=True, exist_ok=False)
        self.channel = self.folder / channels.FOLDER
        (self.channel / channels.RESPONSES).mkdir(parents=True)
        if kind == "measure" and p.get("copy", True):
            folder = self._fresh_copy(root, folder, receipt)
            receipt = json.loads((folder / instances.RECEIPT).read_text(encoding="utf-8"))
        self.instance, self.receipt, self.launch = folder, receipt, launch
        self.worlds, self.world_id, self.world = worlds.store_of(root), worlds.identity(receipt, launch), None
        # The base's view keys and ready line as the receipt carries them (a receipt from before it did has none).
        self.base = receipt.get("session") or {}
        ctx.progress("session", msg=f"session {self.id}: {kind} on {folder.name}")
        ctx.log.info(f"session {self.id}  kind {kind}")
        ctx.log.info(f"launch    {launch.get('project')}:{launch.get('launch')} at {str(launch.get('commit'))[:12]} "
                     f"({launch_path})")
        ctx.log.info(f"instance  {folder}")
        ctx.log.info(f"folder    {self.folder}")
        (self.folder / "launch.json").write_bytes(launch_path.read_bytes())

        # the receipt, checked: the JDK by its build, then every cache, JDK and member file by SHA-256
        jdk_root, jdk_home, build = find_jdk(receipt, launch, p.get("jdk"))
        cache = instances._runtime_cache(ctx, machine)
        self.roots = {"instance": folder, "cache": cache, jdk_root: jdk_home}
        problems = verify(receipt, self.roots)
        self.mark("verified")
        if problems:
            raise ParamError(f"instance {folder.name} differs from its receipt in {len(problems)} file(s): "
                             + "; ".join(problems[:3]) + (" ..." if len(problems) > 3 else "")
                             + " (lab.build fresh=true makes it again)")
        self.jdk = {"major": jdk_root.split(":")[1], "build": build, "home": str(jdk_home),
                    "release": _release(jdk_home).get("JAVA_RUNTIME_VERSION")}

        # session inputs
        self.port = free_port(int(p.get("port") or 0) or None)
        self.jvm = parse_jvm(p.get("jvm") or [])
        edits = view_edits(self.base, p.get("view") or {}) + [str(e) for e in p.get("edits") or []]
        self.edits = [parse_edit(e) for e in edits]
        self.window = p.get("window") or ""
        if self.window and not re.match(r"^[0-9]+x[0-9]+$", self.window):
            raise ParamError(f"window: {self.window!r} is not WIDTHxHEIGHT")
        self.tour = self._tour() if kind in ("tour", "measure") else None
        self.debug = self._debug(p.get("debug") or "")
        self.record = self._record(kind)
        write_json(self.folder / SESSION, self.record)

    def _fresh_copy(self, root: Path, folder: Path, receipt: dict) -> Path:
        store = Store(root / ".store", instances.LAYOUT)
        if store.template(receipt["key"]) is None:
            raise ParamError(f"the template {receipt['key']} of instance {folder.name} is gone, so no fresh copy can "
                             "be made (lab.build makes it again)")
        copy = root / f"{folder.name}--{self.id}"
        self.ctx.progress("copy", msg=f"a fresh copy of template {receipt['key']}")
        store.materialize(receipt["key"], copy)
        made = json.loads((copy / instances.RECEIPT).read_text(encoding="utf-8"))
        made["name"] = copy.name
        write_json(copy / instances.RECEIPT, made)
        return copy

    def _tour(self) -> dict:
        path = Path(self.p["tour"])
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ParamError(f"tour: {path} cannot be read: {error}") from None
        views, distances = (doc, {}) if isinstance(doc, list) else (doc.get("views"), doc.get("viewDistance"))
        if not isinstance(views, list) or not views:
            raise ParamError(f"tour: {path.name} has no views")
        for view in views:
            if not re.match(r"^[A-Za-z0-9_-]+$", str(view.get("label", ""))):
                raise ParamError(f"tour: a view's label is letters, digits, - and _: {view!r}")
            for key in ("x", "y", "z", "yaw", "pitch"):
                float(view[key])
        rules = {**TOUR_DEFAULTS, **(self.launch.get("tour") or {})}
        if not rules["captured"]:
            raise ParamError("the launch has no tour rules (tour.captured: the client's line for a captured view); "
                             "its [launch.<name>.tour] names them")
        distances = tour_distances(self.base, distances, path.name)
        if distances:
            extra = view_edits(self.base, distances)
            self.edits += [parse_edit(e) for e in extra if parse_edit(e) not in self.edits]
        routes = {}
        for index, view in enumerate(views):
            if "route" in view:
                if not rules["spectator"]:
                    raise ParamError(f"tour: view {view['label']} flies a route, which needs the tour's spectator rule "
                                     "(a player who is not a spectator collides with what the route passes through)")
                routes[index] = read_route(view, path)
        return {"file": str(path), "sha256": sha256_file(path), "views": views, "rules": rules, "routes": routes}

    def _debug(self, which: str) -> dict:
        if not which:
            return {}
        if which not in ("client", "server", "both"):
            raise ParamError(f"debug: {which!r} is none of client, server, both")
        sides = list(SIDES) if which == "both" else [which]
        ports = {side: free_port(DEBUG_PORTS[side]) for side in sides}
        attach = self.folder / "attach"
        attach.mkdir()
        configuration = {"version": "0.2.0", "configurations": [
            {"type": "java", "name": f"Attach to the {side} ({self.id})", "request": "attach", "hostName": "127.0.0.1",
             "port": port} for side, port in ports.items()]}
        write_json(attach / "launch.json", configuration)
        (attach / "jdb.txt").write_text("".join(f"jdb -connect com.sun.jdi.SocketAttach:hostname=127.0.0.1,"
                                                f"port={port}    # the {side}\n" for side, port in ports.items()),
                                        encoding="utf-8")
        return {"ports": ports, "attach": str(attach / "launch.json")}

    def _record(self, kind: str) -> dict:
        receipt, launch = self.receipt, self.launch
        # A measure or driver session runs on a quiet machine: the scheduler gave it one (a daemon job, j_...), or wb
        # play claimed one before the lease (p_...), which fills in how long it waited and what overlapped it. A play
        # claims none for a driver declared functional.
        by = "scheduler" if str(self.ctx.job).startswith("j_") else "play"
        held = kind == "measure" or kind == "driver" and (by == "scheduler"
                                                          or not functional(launch, self.p.get("driver")))
        by = by if held else None
        return {
            "schema": SCHEMA, "id": self.id, "kind": kind, "state": "running", "started": now(), "ended": None,
            "job": self.ctx.job, "holder": holder(), "evidence": not self.not_evidence,
            "not_evidence": self.not_evidence,
            "quiet": {"held": held, "by": by, "waited_s": None, "overlapped": []},
            "instance": {"name": self.instance.name, "path": str(self.instance), "template": receipt.get("key"),
                         "receipt_sha256": sha256_file(self.instance / instances.RECEIPT)},
            "launch": {"sha256": receipt["launch"]["sha256"], "file": "launch.json",
                       **{k: launch.get(k) for k in ("project", "launch", "commit", "tree", "set")},
                       **({"stand_ins": launch["stand_ins"]} if launch.get("stand_ins") else {})},
            "members": dict(receipt["launch"].get("members") or {}),
            "jdk": self.jdk, "gpu": gpu(),
            "window": self.window or self._receipt_window(),
            "inputs": {"port": self.port, "jvm": self.jvm, "view": dict(self.p.get("view") or {}),
                       "edits": [f"{side}/{file}:{key}={value}" for side, file, key, value in self.edits],
                       "window": self.window or None, "debug": self.p.get("debug") or None,
                       "fresh_world": bool(self.p.get("fresh_world")), "keep_world": bool(self.p.get("keep_world")),
                       "limit": self.p.get("limit"),
                       "tour": {**{k: self.tour[k] for k in ("file", "sha256")},
                                **({"routes": [{k: r[k] for k in ("view", "file", "sha256")}
                                               for r in self.tour["routes"].values()]}
                                   if self.tour["routes"] else {})} if self.tour else None,
                       "driver": self.p.get("driver") or None,
                       "driver_args": [str(a) for a in self.p.get("driver_args") or []],
                       "desktop": self.p.get("desktop") or None},
            "debug": self.debug or None, "desktop": None, "world": None,
            "channel": {"folder": str(self.channel), "requests": []},
            "commands": {}, "timings": self.timings, "exit": {}, "failure": None, "tour": None, "kept": None,
        }

    def _receipt_window(self) -> str:
        command = self.receipt["client"]["command"]
        try:
            return f"{command[command.index('--width') + 1]}x{command[command.index('--height') + 1]}"
        except (ValueError, IndexError):
            return "unknown"

    # -- the instance's own files, for this session only ----------------------------------------------------------
    def _edit(self, path: Path, change):
        if path not in self.restore:
            if path.exists() and path.stat().st_nlink > 1:
                raise ParamError(f"edits: {path.name} is shared with the template by a hard link; it is never edited")
            self.restore[path] = path.read_bytes() if path.exists() else None
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(change(text), encoding="utf-8", newline="")

    def apply_inputs(self):
        folder = self.instance
        props = folder / "server" / "server.properties"
        self._edit(props, lambda text: set_key(text, "server-port", str(self.port), props.name))
        for side, file, key, value in self.edits:
            path = folder / side / file
            self._edit(path, lambda text, k=key, v=value, n=path.name: set_key(text, k, v, n))
        self.choose_world()
        for side in SIDES:
            (folder / side / "java-tmp").mkdir(parents=True, exist_ok=True)

    # -- the world ----------------------------------------------------------------------------------------------------
    def choose_world(self):
        """The world this session plays, by its choice (wb_lab.worlds): the instance's own, the store's settled world
        of its key and writer, or a fresh one (removed link-first)."""
        choice = "fresh" if self.p.get("fresh_world") else "keep" if self.p.get("keep_world") else ""
        self.world = worlds.choose(self.worlds, self.instance, self.world_id, choice, self.receipt.get("world"),
                                   match=self.world_match())
        key = self.world["key"]
        writer = self.world["writer"]
        self.ctx.log.info(f"world     {self.world['from']}" + (f" {self.world['label']}" if self.world["label"] else "")
                          + f" (seed {key['seed']}, scale {key['scale']}, definitions {key['definitions'][:12]}; "
                          f"written by {writer['member'] or 'the members'} {writer['sha256'][:12]})")
        if self.world["writer_mismatch"]:
            self.ctx.log.info(f"world: reusing the one written by {str(self.world['written_by'])[:12]} (this build is "
                              f"{writer['sha256'][:12]})")
        if self.world["hint"]:
            self.ctx.log.warning(f"world: {self.world['hint']}")
        self.record["world"] = self.world
        write_json(self.folder / SESSION, self.record)

    def world_match(self) -> str:
        """What the session's world must share with it: an open session's the key alone, a tour's and a driver's the
        key and the writer, as the launch's ``world`` names them otherwise; a measure's always both."""
        if self.p["kind"] == "measure":
            return "writer"
        return self.launch.get("world") or ("key" if self.p["kind"] == "open" else "writer")

    def settle_world(self, outcome: str):
        """After the stop: what the instance's world now is, kept in the store by an open or tour session whose server
        stopped by itself."""
        if self.world is None:
            return
        settled = outcome == "ended" and (self.record.get("stop") or {}).get("how") == "stop"
        try:
            self.world = worlds.after(self.worlds, self.instance, self.world_id, self.world, session=self.id,
                                      settled=settled, keeps=self.p["kind"] in ("open", "tour"))
        except OSError as error:
            self.ctx.finding(f"the world of {self.instance.name} could not be kept: {error}")
            return
        if self.world.get("kept"):
            self.ctx.log.info(f"world     kept as {self.world['kept']} for its key and writer")
        self.record["world"] = self.world

    def put_back(self):
        for path, data in self.restore.items():
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(data)
            except OSError as error:
                self.ctx.log.warning(f"could not put {path} back: {error}")

    # -- command lines ---------------------------------------------------------------------------------------------
    def argv(self, side: str) -> list[str]:
        roots = {name: str(path) for name, path in self.roots.items()}
        command = instances.expand(self.receipt[side]["command"], roots)
        values = {"port": str(self.port), "channel": str(self.channel), "session": str(self.folder)}
        command = [SESSION_VALUE.sub(lambda m: values[m.group(1)], token) for token in command]
        at = self.receipt[side].get("jvm_at")
        if at is None:  # a receipt from before jvm_at: after the launch's own options when they lead
            launch_jvm = list((self.launch.get("jvm") or {}).get(side) or [])
            at = 1 + len(launch_jvm) if command[1:1 + len(launch_jvm)] == launch_jvm else 1
        extra = list(self.jvm[side])
        if side == "client" and self.tour:
            extra = list(self.tour["rules"]["client_jvm"]) + extra
        if side in (self.debug.get("ports") or {}):
            extra.append(f"-agentlib:jdwp=transport=dt_socket,server=y,suspend=n,"
                         f"address=127.0.0.1:{self.debug['ports'][side]}")
        command[at:at] = extra
        if side == "client" and self.window:
            width, height = self.window.split("x")
            for flag, value in (("--width", width), ("--height", height)):
                if flag in command:
                    command[command.index(flag) + 1] = value
        return command

    def env(self) -> dict:
        env = dict(os.environ)
        home = Path(self.jdk["home"])
        env["JAVA_HOME"] = str(home)
        env["PATH"] = str(home / "bin") + os.pathsep + env.get("PATH", "")
        return env

    def launch_side(self, side: str) -> Side:
        argv = self.argv(side)
        cwd = Path(instances.expand([self.receipt[side]["cwd"]], {n: str(r) for n, r in self.roots.items()})[0])
        self.record["commands"][side] = argv
        if side == "client" and self.p.get("desktop") == "hidden":
            try:
                if self.desktop is None:
                    self.desktop = desktops.HiddenDesktop(size=self._screen()).__enter__()
                process = self.desktop.start(argv, cwd=cwd, env=self.env())
            except OSError as error:
                raise EnvironmentProblem(f"the client could not be started on a hidden desktop: {error}; nothing "
                                         "falls back to the person's desktop") from None
            self.record["desktop"] = self.desktop.record()
        else:
            process = start(argv, cwd, self.env())
        started = time.monotonic()
        self.mark(f"{side}_jvm")
        console = processes.Console(process, self.folder / f"{side}-console.log")
        self.sides[side] = Side(side, process, console, started)
        self.ctx.log.info(f"{side} started (pid {process.pid}); console {self.folder / (side + '-console.log')}")
        write_json(self.folder / SESSION, self.record)
        return self.sides[side]

    def send(self, command: str):
        server = self.sides.get("server")
        if server is None or server.console.send(command) is None:
            raise Failed(f"the server is gone; could not send {command!r}", "server")
        self.ctx.log.debug(f"> {command}")

    def wait(self, side: str, pattern, timeout: float, what: str):
        """The next line of ``side`` that matches, from where the last wait on it stopped; a failure when either
        process exits first or the timeout passes."""
        regex = pattern if isinstance(pattern, re.Pattern) else re.compile(re.escape(pattern))
        target = self.sides[side]
        deadline = time.monotonic() + timeout
        while True:
            step = min(deadline, time.monotonic() + 0.5)
            for line in target.console.scan(target.position, step, self.ctx.cancelled):
                target.position = line.index + 1
                if regex.search(line.text):
                    return line
            for other in self.sides.values():
                if not other.alive():
                    raise Failed(f"the {other.name} exited {other.process.returncode} before {what}", other.name)
            if time.monotonic() >= deadline:
                raise Failed(f"no {what} within {processes.span(timeout)}", side)

    # -- kinds ----------------------------------------------------------------------------------------------------
    def play(self):
        kind = self.p["kind"]
        if kind == "driver":
            return self.drive()
        ready = re.compile(self.base.get("ready") or READY.pattern)
        self.launch_side("server")
        self.wait("server", ready, READY_TIMEOUT, "server ready line")
        self.mark("server_ready")
        if self.tour:
            first = self.tour["views"][0]
            for command in self.tour["rules"]["setup"]:
                self.send(command)
            if self.tour["rules"]["spawn"]:
                self.send(self.tour["rules"]["spawn"].format(**{k: first[k] for k in ("x", "y", "z")}))
        self.launch_side("client")
        if self.tour:
            return self.tour_views()
        return self.open_session()

    def open_session(self):
        commands = self.folder / "commands.txt"
        commands.write_text("", encoding="utf-8")
        self.ctx.log.info(f"open session: close the game to end it, or append the line 'session close'; console "
                          f"commands go in {commands}, and lines 'client <action> [<JSON>]' to the client's fixture "
                          f"through {self.channel}")
        self.relay = channels.Relay(self.channel, log=self.ctx.log.info)
        idle = self.idle_rule(commands)
        limit = float(self.p.get("limit") or 4 * 3600)
        deadline = time.monotonic() + limit
        observed = time.monotonic()
        pending = ""  # a line still being written: the file's end, with no newline yet
        closing = False  # session close was read: the game is closed once the client's requests are answered
        with commands.open(encoding="utf-8") as stream:
            while all(side.alive() for side in self.sides.values()):
                self.ctx.check_cancel()
                for chunk in stream:
                    if not chunk.endswith("\n"):
                        pending += chunk  # read while it was written: the rest comes on a later pass
                        continue
                    line, pending = (pending + chunk).strip(), ""
                    if line == "session close":
                        closing = True
                    elif line in ("session hold", "session unhold"):
                        idle.held = line == "session hold"
                        self.record["idle"]["held"] = idle.held
                        write_json(self.folder / SESSION, self.record)
                        self.ctx.log.info(f"{line}: the session " + (
                            "keeps the card until 'session unhold', used or not" if idle.held else
                            "gives up the card again when nobody uses it and somebody waits"))
                    elif line == "session" or line.startswith("session "):
                        self.ctx.log.warning(f"{line!r} is no line of the session's ('session close' ends it, "
                                             "'session hold' and 'session unhold' keep the card or not); it was not "
                                             "sent to the server")
                    elif line == "client" or line.startswith("client "):
                        self.relay.add(line[len("client"):])
                    elif line:
                        self.send(line)
                if self.relay.pump():
                    self.record["channel"]["requests"] = list(self.relay.records)
                    write_json(self.folder / SESSION, self.record)
                if self.desktop is not None and time.monotonic() - observed >= OBSERVE:
                    self.desktop.observe()
                    self.record["desktop"] = self.desktop.record()
                    observed = time.monotonic()
                if closing and self.relay.current is None and not self.relay.queue:
                    self.close_client()
                    break
                if not closing and self.give_up(idle):
                    break
                if time.monotonic() > deadline:
                    self.ctx.finding(f"the open session reached its limit ({processes.span(limit)}); stopped")
                    break
                time.sleep(0.5)
        # The client may answer its last requests and exit within one pass of the loop (a fixture quits on "quit"):
        # collect what came after the last pass, or the record would lose those answers.
        self.relay.pump(post_next=False)
        self.record["channel"]["requests"] = list(self.relay.records)
        write_json(self.folder / SESSION, self.record)
        server = self.sides["server"]
        if not server.alive():
            raise Failed(f"the server exited {server.process.returncode} while the game was open", "server")
        self.mark("closed")

    def idle_rule(self, commands: Path) -> idles.Idle:
        """The rule by which this session gives up the card when nobody uses it (``wb_lab.idle``), and in
        ``session.json`` whether it can."""
        waiting, world = self.p.get("waiting"), self.world or {}
        why = ("only a play on the hidden desktop with no terminal gives up the card" if waiting is None
               or self.desktop is None else
               "it is played with --debug, and a debugger leaves no trace" if self.p.get("debug") else
               "its world cannot be kept" if not world or world.get("unrecorded") else None)
        inbox = self.instance / "client" / "wb-inbox"
        self.record["idle"] = {"gives_up": why is None, **({"why": why} if why else {}), "held": False}
        write_json(self.folder / SESSION, self.record)
        return idles.Idle(waiting, [commands, self.folder / TOUCHED, self.channel, self.channel / channels.RESPONSES,
                                    inbox], self.receipt["player"]["name"], why)

    def give_up(self, idle: idles.Idle) -> bool:
        """Closes the game when nobody uses the session and another taker waits for the card; whether it did."""
        server, known = self.sides["server"], idle.why
        for line in server.console.scan(server.position, time.monotonic(), self.ctx.cancelled):
            server.position = line.index + 1
            idle.console(line.text)
        if idle.why != known:
            self.record["idle"].update(gives_up=False, why=idle.why)
            write_json(self.folder / SESSION, self.record)
        last = idle.touched()
        what, waiting = idle.look(busy=self.relay.current is not None or bool(self.relay.queue))
        if what == "warn":
            self.record["idle"]["warned"] = {"at": now(), "for": waiting}
            write_json(self.folder / SESSION, self.record)
            self.ctx.log.warning(f"nobody has used this session for {idles.NOTICE:.0f} s and {', '.join(waiting)} "
                                 f"waits for the graphics card: the game is closed, its world kept, in "
                                 f"{idles.NOTICE:.0f} s unless it is used (wb session hold {self.id} keeps it)")
        elif what == "keep":
            self.record["idle"].pop("warned", None)
            write_json(self.folder / SESSION, self.record)
            self.ctx.log.info("the session keeps the graphics card: it was used, or nobody waits any more")
        if what != "give":
            return False
        # Said first, then looked at once more: a verb that touches the session after this reads that it is closing.
        self.record["released"] = {"at": now(), "idle_s": round(time.time() - last, 1), "for": waiting}
        write_json(self.folder / SESSION, self.record)
        ended = False
        if idle.touched() == last:
            self.ctx.log.warning(f"nobody has used this session for {self.record['released']['idle_s']:.0f} s: it "
                                 f"gives up the graphics card to {', '.join(waiting)}")
            ended = self.close_client(kill=False)
            if not ended:
                idle.why = "its client did not end when it was asked to"
                self.record["idle"].update(gives_up=False, why=idle.why)
                self.ctx.log.warning(f"{idle.why}: the session goes on, and wb session close {self.id} ends it")
        if not ended:
            del self.record["released"]
            self.record["idle"].pop("warned", None)
            write_json(self.folder / SESSION, self.record)
        return ended

    def close_client(self, kill: bool = True) -> bool:
        """Closes the game for a ``session close``. On a hidden desktop its windows are asked to close, which is what
        a person closing the game does; anywhere else, or when that does not end it, its processes are asked to end.
        Each way gets CLOSE_GRACE; a client that outlives both is killed, or with ``kill`` false left running.
        ``session.json`` keeps how it ended. Whether it did."""
        client = self.sides["client"]
        began = time.monotonic()

        def signalled():
            try:
                os.killpg(client.process.pid, signal.SIGTERM)  # the client's own session: a launch script's JVM too
            except OSError:
                client.process.terminate()
            return True

        ways = [("signal", signalled)]
        if self.desktop is not None:
            ways.insert(0, ("window", self.desktop.close_windows))
        how = None
        for name, ask in ways:
            if not client.alive():
                break
            if not ask():  # no window to ask, or a compositor that does not answer: the next way
                continue
            how = name
            self.ctx.log.info("session close: " + ("asked the client's windows to close" if name == "window"
                                                   else "asked the client's processes to end"))
            until = time.monotonic() + CLOSE_GRACE
            while client.alive() and time.monotonic() < until:
                self.ctx.check_cancel()
                time.sleep(0.2)
        if client.alive() and not kill:
            return False
        if client.alive():
            self.ctx.log.warning(f"session close: the client did not end within {processes.span(CLOSE_GRACE)} of "
                                 "being asked; killed")
            processes.kill_tree(client.process)
            how = "killed"
        self.record["close"] = {"how": how or "ended", "seconds": round(time.monotonic() - began, 3)}
        return True

    def tour_views(self):
        rules, views = self.tour["rules"], self.tour["views"]
        player = self.receipt["player"]["name"]
        shots = self.instance / "client" / rules["screenshots"]
        shots.mkdir(parents=True, exist_ok=True)
        before = {p.name for p in shots.iterdir()}
        self.wait("server", rules["joined"], JOIN_TIMEOUT, "join of the player")
        self.mark("joined")
        if rules["spectator"]:
            self.send(f"gamemode spectator {player}")
        self.send(f"tp {player} " + _position(views[0]))
        labels, flown = [], []
        for index, view in enumerate(views):
            for command in view.get("commands") or []:
                self.send(str(command).replace("{player}", player))
            if index:
                self._descend(player, views[index - 1], view, rules)
                self.send(f"tp {player} " + _position(view))
            self.wait("client", rules["captured"], float(rules["capture_timeout"]),
                      f"capture of view {index + 1} ({view['label']})")
            labels.append(view["label"])
            route = self.tour["routes"].get(index)
            if route:
                flown.append(self.fly(route, index, view))
                self.wait("client", rules["captured"], float(rules["capture_timeout"]),
                          f"capture at the end of view {index + 1}'s route ({view['label']})")
                labels.append(f"{view['label']}-end")
            self.ctx.progress("tour", (index + 1) / len(views), f"captured view {index + 1}/{len(views)}: "
                                                                   f"{view['label']}")
            self.record["progress"] = {"views": len(views), "captured": index + 1, "last": view["label"]}
            write_json(self.folder / SESSION, self.record)
            self.ctx.log.info(f"Captured view {index + 1}/{len(views)}: {view['label']}")
        self.mark("captured")
        for command in rules["leave"]:
            self.send(command.replace("{player}", player))
        time.sleep(float(rules["leave_seconds"]))
        taken = sorted((p for p in shots.iterdir() if p.name not in before), key=lambda p: p.name)
        out = self.folder / "tour"
        out.mkdir()
        filed = []
        for index, (label, shot) in enumerate(zip(labels, taken)):
            target = out / f"{index + 1:02d}-{label}.png"
            shutil.move(str(shot), str(target))
            filed.append({"view": label, "file": target.name, "sha256": sha256_file(target)})
        write_json(out / "views.json", views)
        for record in flown:  # the agent's trace of each route, beside the captures
            trace = self.instance / "client" / "wb-route" / f"{record['name']}.csv"
            if trace.is_file():
                shutil.copyfile(trace, out / trace.name)
                record["trace"] = trace.name
        self.record["tour"] = {"views": len(views), "captured": len(filed), "folder": str(out), "files": filed,
                               **({"routes": flown} if flown else {})}
        if len(filed) != len(labels):
            raise Failed(f"{len(labels)} captures were made but {len(filed)} new screenshot(s) were found in "
                         f"{shots}", "client")
        self.ctx.log.info(f"Tour captures: {out}")

    def fly(self, route: dict, index: int, view: dict) -> dict:
        """Hands the drive agent a view's route and waits until it has flown it: its request in the agent's inbox,
        the agent's answer, then its done line, which says how long the route took against how long it was planned."""
        client = self.instance / "client"
        inbox, outbox = client / "wb-inbox", client / "wb-outbox"
        inbox.mkdir(exist_ok=True)
        name = f"{index + 1:02d}-{view['label']}"
        request_id = f"route-{name}-{secrets.token_hex(4)}"
        part = inbox / f"{request_id}.part"
        part.write_text(json.dumps({"action": "route", "file": route["file"], "name": name}), encoding="utf-8")
        os.replace(part, inbox / f"{request_id}.json")
        answer_path, deadline = outbox / f"{request_id}.json", time.monotonic() + AGENT_TIMEOUT
        while not answer_path.is_file():
            self.ctx.check_cancel()
            for side in self.sides.values():
                if not side.alive():
                    raise Failed(f"the {side.name} exited {side.process.returncode} before view {index + 1}'s route",
                                 side.name)
            if time.monotonic() > deadline:
                raise Failed(f"the drive agent did not take view {index + 1}'s route within {AGENT_TIMEOUT:g} s: a "
                             "route view needs the agent as a member of the launch (wbdrive@client) and "
                             "-Dwb.driver=true on the client", "client")
            time.sleep(0.2)
        answer = json.loads(answer_path.read_text(encoding="utf-8"))
        if not answer.get("ok"):
            raise Failed(f"the drive agent refused view {index + 1}'s route: {answer.get('error')}", "client")
        line = self.wait("client", ROUTE_DONE, route["seconds"] * 3 + 120.0, f"end of view {index + 1}'s route")
        done = ROUTE_DONE.search(line.text)
        flown = {"view": view["label"], "name": name, "file": route["file"], "sha256": route["sha256"],
                 "frames": int(done["frames"]), "poses": int(done["poses"]), "ticks": int(done["ticks"]),
                 "planned_s": float(done["planned"]), "actual_s": float(done["actual"])}
        self.ctx.log.info(f"Flew view {index + 1}'s route: {flown['poses']} poses in {flown['actual_s']:g} s "
                          f"(planned {flown['planned_s']:g} s)")
        return flown

    @staticmethod
    def _descend_steps(previous: dict, view: dict, step: float) -> list[float]:
        dy = float(view["y"]) - float(previous["y"])
        if abs(dy) <= 2 * step:
            return []
        y, out = float(previous["y"]), []
        while abs(float(view["y"]) - y) > step:
            y += step if dy > 0 else -step
            out.append(y)
        return out

    def _descend(self, player: str, previous: dict, view: dict, rules: dict):
        for y in self._descend_steps(previous, view, float(rules["step"])):
            self.send(f"tp {player} {view['x']} {y:g} {view['z']} {view['yaw']} {view['pitch']}")
            time.sleep(float(rules["pause"]))

    def drive(self):
        driver = self.launch["drivers"][self.p["driver"]]
        command = driver.get("command") if isinstance(driver, dict) else None
        if not isinstance(command, list) or not command:
            raise ParamError(f"driver {self.p['driver']}: the launch gives it no command (a list)")
        values = {"python": sys.executable, "instance": str(self.instance), "session": str(self.folder),
                  "session_id": self.id,
                  "launch": str(self.folder / "launch.json"), "instance_json": str(self.instance / instances.RECEIPT),
                  "root": str(self.p.get("driver_root") or self.instance), "channel": str(self.channel)}
        if self.p.get("desktop") == "hidden":
            values.update(self.driver_desktop())
        argv = driver_argv(command, values, self.p.get("driver_args") or [], self.p["driver"])
        env = {**self.env(), **self.driver_env()}
        cwd = Path(instances._fill_known(str(driver.get("cwd") or "{root}"), values))
        self.record["commands"]["driver"] = argv
        self.ctx.progress("driver", msg=" ".join(argv[:3]))
        limit = float(self.p.get("limit") or 4 * 3600)
        self.mark("driver_start")
        watching = threading.Event()
        watcher = threading.Thread(target=self._watch_desktop, args=(watching,), name="desktop", daemon=True)
        if self.desktop is not None:  # which desktop has the input, while the driver runs its client on this one
            watcher.start()
        try:
            done = processes.run(self.ctx, argv, cwd=cwd, timeout=limit, env=env)
        finally:
            watching.set()
            if watcher.is_alive():
                watcher.join(10)
        (self.folder / "driver.log").write_text(done.output, encoding="utf-8")
        self.record["exit"]["driver"] = done.code
        expect = EXPECTS.get(driver.get("expect"))
        if expect is not None:
            pattern = re.compile(driver[expect["pattern"]])
            line = next((text for text in done.output.splitlines() if pattern.search(text)), None)
            self.record[expect["record"]] = {"driver": self.p["driver"], "pattern": driver[expect["pattern"]],
                                             "line": line, "window": None}
        if done.code is None:
            raise Failed(f"the driver did not end within {processes.span(limit)}; stopped", "driver")
        if done.code != 0:
            raise Failed(f"the driver exited {done.code}", "driver")

    def driver_desktop(self) -> dict[str, str]:
        """The hidden desktop a driver starts its client on: made for the session, named to the driver (``{desktop}``,
        ``WB_DESKTOP``) with the launcher that starts a command there (``{desktop_launcher}``,
        ``WB_DESKTOP_LAUNCHER``: ``python -I <it> --desktop <name> -- <command>``, wb_lab.desktop)."""
        try:
            self.desktop = desktops.HiddenDesktop(size=self._screen()).__enter__()
        except OSError as error:
            raise EnvironmentProblem(f"the driver's hidden desktop could not be made: {error}; nothing falls back to "
                                     "the person's desktop") from None
        self.record["desktop"] = self.desktop.record()
        write_json(self.folder / SESSION, self.record)
        self.ctx.log.info(f"desktop   {self.desktop.name} (hidden): the driver starts its client there")
        return {"desktop": self.desktop.name, "desktop_launcher": str(Path(desktops.__file__).resolve())}

    def _screen(self) -> tuple[int, int] | None:
        """The hidden desktop's screen: the size of the session's window, so the window fills it; the desktop's own
        default when the launch names none."""
        found = re.match(r"^([0-9]+)x([0-9]+)$", self.window or self._receipt_window())
        return (int(found[1]), int(found[2])) if found else None

    def _watch_desktop(self, stop: threading.Event):
        while not stop.wait(OBSERVE):
            try:
                self.desktop.observe()
            except OSError:
                pass

    def driver_env(self) -> dict[str, str]:
        values = {"token": os.environ.get("WB_TURN_TOKEN", ""), "lane": os.environ.get("WB_TURN_LANE", ""),
                  "lease": os.environ.get("WB_LEASE_FILE", ""), "coordination": os.environ.get("WB_COORDINATION_DIR", ""),
                  "instance": str(self.instance / instances.RECEIPT), "session": str(self.folder),
                  "launch": str(self.folder / "launch.json"), "cache": str(self.roots["cache"]),
                  "channel": str(self.channel)}
        out = {name: values[key] for key, name in ENV.items()}
        if self.desktop is not None:  # a driver session on a hidden desktop: where its client goes
            out.update(WB_DESKTOP=self.desktop.name, WB_DESKTOP_LAUNCHER=str(Path(desktops.__file__).resolve()))
        for name, key in (machines.lab(self.ctx)["env"] or {}).items():
            out[name] = values[key]
        return out

    # -- ending ---------------------------------------------------------------------------------------------------
    def stop(self):
        server, client = self.sides.get("server"), self.sides.get("client")
        record = {"how": None, "seconds": None}
        if server is not None:
            began = time.monotonic()
            if server.alive():
                server.console.send("stop")
                grace = max(STOP_GRACE, float(self.p.get("grace") or 0))
                try:
                    server.process.wait(timeout=grace)
                    record["how"] = "stop"
                except subprocess.TimeoutExpired:
                    record["how"] = "killed"
                    self.ctx.finding(f"the server did not stop within {processes.span(grace)} of stop; killed")
            else:
                record["how"] = "exited"
            processes.kill_tree(server.process)
            record["seconds"] = round(time.monotonic() - began, 3)
            self.record["exit"]["server"] = server.process.returncode
        if client is not None:
            if client.alive():
                processes.kill_tree(client.process)  # a tour's client, or one left after the server went
                self.record["exit"]["client_stopped"] = True
            self.record["exit"]["client"] = client.process.returncode
        for side in self.sides.values():
            side.console.close()
        if self.desktop is not None:
            self.desktop.__exit__(None, None, None)
            self.record["desktop"] = self.desktop.record()
            if self.record["desktop"]["input_seen"]:
                self.ctx.finding(f"the hidden desktop {self.desktop.name} had an input device during the session "
                                 f"({', '.join(self.record['desktop']['input_seen'])})")
            elif not self.record["desktop"]["never_input"]:
                self.ctx.finding(f"the hidden desktop {self.desktop.name} could not be asked for its input devices, "
                                 "so the session cannot say it never had the input")
            drawn = self.desktop.windows(client.process.pid) if client is not None else self.desktop.windows()
            declared = next(((how, self.record[how["record"]]) for how in EXPECTS.values()
                             if self.record.get(how["record"]) is not None), None)
            if self.cancelled:
                pass  # a cancelled session is no evidence either way: its game may not have got to draw
            elif declared is not None:
                how, verdict = declared
                verdict["window"] = bool(drawn)
                if self.failure is None:
                    for problem in refusal_findings(verdict, self.desktop.name, how["what"]):
                        self.ctx.finding(problem)
            elif not drawn and self.failure is None:
                self.ctx.finding(f"no window of the client was seen on the hidden desktop {self.desktop.name}, so "
                                 "the session cannot say the game drew there")
        self.record["stop"] = record
        self.mark("stopped")

    def explain(self, failure: Failed) -> dict:
        since = datetime.fromisoformat(self.record["started"]).timestamp() - 2
        reports = []
        for side in SIDES:
            home = self.instance / side
            for pattern in ("crash-reports/crash-*.txt", "hs_err_pid*.log"):
                reports += [p for p in home.glob(pattern) if p.stat().st_mtime >= since]
        reports.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        kept = []
        if reports:
            crashes = self.folder / "crash-reports"
            crashes.mkdir(exist_ok=True)
            for path in reports:
                shutil.copy2(path, crashes / path.name)
                kept.append(crashes / path.name)
        texts = [p.read_text(encoding="utf-8", errors="replace") for p in kept]
        order = [failure.where] + [s for s in SIDES if s != failure.where]
        for side in order:
            log = self.folder / f"{side}-console.log"
            if log.is_file():
                texts.append(log.read_text(encoding="utf-8", errors="replace"))
        if (self.folder / "driver.log").is_file():
            texts.append((self.folder / "driver.log").read_text(encoding="utf-8", errors="replace"))
        line = first_line(list(self.launch.get("failures") or []) + list(FAILURES), texts)
        target = self.p.get("instance")
        return {"summary": str(failure), "where": failure.where, "line": line,
                "crash_report": str(kept[0]) if kept else None,
                "next": (f"open {kept[0]}" if kept else f"read {self.folder / ((failure.where or 'server') + '-console.log')}")
                        + f"; then wb play --from {self.folder / 'launch.json'} --name {target} --debug=client"}

    def close(self, outcome: str):
        self.settle_world(outcome)
        self.record.update(state=outcome, ended=now(), timings=self.timings)
        if self.relay is not None:
            self.relay.pump(post_next=False)  # an answer the fixture wrote as the game ended (a quit's)
            unanswered = ([self.relay.current["request"]] if self.relay.current else []) + self.relay.queue
            self.record["channel"]["requests"] = list(self.relay.records) + [
                {"id": r["id"], "action": r["action"], "state": "unanswered", "request": r} for r in unanswered]
        if self.failure is not None:
            self.record["failure"] = self.explain(self.failure)
        write_json(self.folder / SESSION, self.record)
        shutil.copy2(self.folder / SESSION, self.ctx.out / SESSION)
        self.ctx.output("session", self.ctx.out / SESSION)


def driver_argv(command: list, values: dict, args: list, name: str = "") -> list[str]:
    """A driver's command line with its placeholders filled and the play's arguments for it (``args``) in place of the
    word ``{args}``, else after its last word. Each argument stays one word as given: no shell reads the line, and
    nothing in an argument is filled."""
    out, placed = [], False
    for item in command:
        item = str(item)
        if item == ARGS:
            out += [str(a) for a in args]
            placed = True
        elif ARGS in item:
            raise ParamError(f"driver {name}: {item!r} has {ARGS} inside a word; it is a word of its own, where the "
                             "play's arguments go")
        else:
            out.append(instances._fill_known(item, values))
    return out if placed else out + [str(a) for a in args]


def holder() -> dict:
    """The process that holds a session (runs it), so a reader can tell a session that runs from one whose holder is
    gone: its pid, when it started (the kernel's ticks since boot, where the system says) and its host."""
    try:
        from wb.verbs import started_at
        started = started_at(os.getpid())
    except Exception:  # noqa: BLE001 - a lab without the client's code: the pid alone
        started = None
    return {"pid": os.getpid(), "started": started, "host": socket.gethostname()}


def refusal_findings(verdict: dict, desktop: str, what: str = EXPECTS["refused"]["what"]) -> list[str]:
    """What is wrong with a session whose driver declares what it expects instead of a window (``expect``): a window
    of the client seen on the hidden desktop (a game client started), or no line of the driver's output matching its
    pattern (``refusal`` for a refusal, ``pass`` for a server-only driver). ``what`` says what the driver expects."""
    out = []
    if verdict["window"]:
        out.append(f"driver {verdict['driver']} {what}, and a window of the client was seen on the hidden desktop "
                   f"{desktop}")
    if verdict["line"] is None:
        out.append(f"driver {verdict['driver']} {what}, and its output has no line matching {verdict['pattern']!r}")
    return out


def read_route(view: dict, tour: Path) -> dict:
    """A view's route, checked: wb/route/v1 from drive.path, no cut, no tick that moves the player further than the
    server accepts, starting where the view stands. Its path is absolute or beside the tour."""
    given = Path(str(view["route"]))
    path = given if given.is_absolute() else tour.parent / given
    where = f"tour: view {view['label']}'s route {given}"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ParamError(f"{where} cannot be read: {error}") from None
    if not isinstance(doc, dict) or doc.get("format") != ROUTE_FORMAT:
        raise ParamError(f"{where} is not {ROUTE_FORMAT} (drive.path writes routes)")
    poses, fps = doc.get("poses"), doc.get("fps")
    if not isinstance(poses, list) or not poses or not isinstance(fps, (int, float)) or fps <= 0:
        raise ParamError(f"{where} has no poses, or no frame rate")
    try:
        points = [(float(p["x"]), float(p["y"]), float(p["z"]), float(p["yaw"]), float(p["pitch"])) for p in poses]
    except (KeyError, TypeError, ValueError):
        raise ParamError(f"{where} has a pose without x, y, z, yaw and pitch") from None
    cuts = [p.get("frame", i) for i, p in enumerate(poses) if p.get("phase") == "cut"]
    if cuts:
        raise ParamError(f"{where} cuts at frame {cuts[0]}: a cut is a teleport, which a flight cannot make")
    # The agent applies the pose of frame floor(tick * fps / 20) each tick (Route.java does the same): the step
    # between two ticks' poses is what the server sees.
    ticks = math.ceil((len(points) - 1) * TICKS / fps - 1e-9)
    applied = [points[min(len(points) - 1, math.floor(t * fps / TICKS + 1e-9))] for t in range(ticks + 1)]
    steps = [math.dist(a[:3], b[:3]) for a, b in zip(applied, applied[1:])]
    fastest = max(steps, default=0.0)
    if fastest > ROUTE_STEP:
        raise ParamError(f"{where} moves {fastest:.2f} blocks in one tick; the server refuses moves over 10 and a "
                         f"route keeps under {ROUTE_STEP:g} (slow it down: drive.path speed)")
    start = math.dist(points[0][:3], (float(view["x"]), float(view["y"]), float(view["z"])))
    if start > ROUTE_START:
        raise ParamError(f"{where} starts {start:.1f} blocks from the view; it starts where the view stands")
    return {"view": view["label"], "file": str(path.resolve()), "sha256": sha256_file(path), "frames": len(points),
            "fps": float(fps), "seconds": (len(points) - 1) / float(fps), "max_step": round(fastest, 4)}


def _position(view: dict) -> str:
    return " ".join(str(view[k]) for k in ("x", "y", "z", "yaw", "pitch"))


def run(ctx: Context, instance: str, kind: str = "open", tour: str | None = None, launch: str | None = None,
        copy: bool = True, driver: str = "", driver_root: str | None = None, port: int = 0, jvm: list | None = None,
        view: dict | None = None, edits: list | None = None, window: str = "", debug: str = "",
        fresh_world: bool = False, keep_world: bool = False, limit: float = 4 * 3600, jdk: str | None = None,
        session: str = "", no_rebuild: bool = False, desktop: str = "", driver_args: list | None = None,
        waiting=None):
    """``waiting`` is no parameter of the command: wb play passes it for an open session no person is at, which may
    then give up the card when nobody uses it (``wb_lab.idle``). It answers what the takers waiting for the lease run."""
    params = {k: v for k, v in locals().items() if k != "ctx"}
    root = instances._lab_root(ctx, instances.Machine())
    if not instances.NAME.match(instance or ""):
        raise ParamError(f"instance: {instance!r} is not a lowercase instance name (letters, digits, . _ -)")
    with instances.hold(root, instance, f"job {ctx.job} (lab.run)"):
        return _run(ctx, params)


def _run(ctx: Context, params: dict):
    kind, tour = params["kind"], params["tour"]
    session_ = Session(ctx, params)
    session_.open()
    outcome = "ended"
    try:
        session_.apply_inputs()
        session_.play()
    except Failed as failure:
        session_.failure, outcome = failure, "failed"
    except (Cancelled, KeyboardInterrupt):  # a cancel through the daemon, or wb play's Ctrl+C (a verb's cancel)
        session_.cancelled, outcome = True, "cancelled"
        raise
    except BaseException:
        outcome = "failed"
        raise
    finally:
        try:
            session_.stop()
        finally:
            session_.put_back()
            session_.close(outcome)
    record = session_.record
    if session_.failure is not None:
        failure = record["failure"]
        ctx.finding(f"session {session_.id} failed: {failure['summary']}"
                    + (f": {failure['line']}" if failure["line"] else ""))
        ctx.reason("session", "failure", failure["line"] or failure["summary"], failure["next"])
    elif kind in ("tour", "measure"):
        ctx.summary(f"session {session_.id}: tour {Path(tour).name} on {session_.instance.name}, "
                    f"{record['tour']['captured']} of {record['tour']['views']} views captured")
    elif record.get("refusal") and not ctx.findings:
        ctx.summary(f"session {session_.id}: driver {record['refusal']['driver']} on {session_.instance.name}: the "
                    f"game refused as expected, with no window: {record['refusal']['line'].strip()}")
    elif record.get("server_only") and not ctx.findings:
        ctx.summary(f"session {session_.id}: driver {record['server_only']['driver']} on {session_.instance.name}: "
                    f"the server-only driver passed, with no window: {record['server_only']['line'].strip()}")
    else:
        ctx.summary(f"session {session_.id}: {kind} on {session_.instance.name} ended")
    ctx.measure("jvm_start_s", record["timings"].get("server_jvm") or record["timings"].get("driver_start"), unit="s")
    return {"session": session_.id, "folder": str(session_.folder), "instance": str(session_.instance),
            "evidence": record["evidence"], "state": record["state"], "clean_exit": clean_exit(record)}


def clean_exit(record: dict) -> bool:
    """Whether everything a session started ended by itself or on being asked, by its record: the next game on this
    machine then waits the short cooldown (``wb_host.lease``). A tour's client is stopped, so a tour's end is not
    clean; neither is one the record does not say."""
    ends, stopped = record.get("exit") or {}, (record.get("stop") or {}).get("how")
    closed = (record.get("close") or {}).get("how")
    if record.get("state") != "ended" or ends.get("client_stopped") or closed == "killed":
        return False
    if closed != "signal" and ends.get("client") not in (None, 0):
        return False
    return stopped == "stop" or (stopped is None and ends.get("driver") == 0)


# --- kept sessions ---------------------------------------------------------------------------------------------------


def find(ctx: Context, session: str) -> tuple[Path, dict]:
    """A session's folder and its session.json, by its id; refused for an id of no session here."""
    if not ID.match(str(session)):
        raise ParamError(f"session: {session!r} is not a session id")
    root = sessions_root(ctx)
    path = root / session / SESSION
    try:
        return path.parent, json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ParamError(f"no session {session} in {root}") from None
    except (OSError, ValueError) as error:
        raise EnvironmentProblem(f"session {session}: {path} cannot be read: {error}") from None


def touch(folder: Path, seconds: float = 0.0, ends: int | None = None) -> int | None:
    """Notes that somebody uses a session, now and for the ``seconds`` a request may take: its folder's TOUCHED file
    carries the time. It never lowers a time that is there, so a verb leaves a request that still runs its whole time.

    A request's note answers the time it wrote, and the request gives that back as ``ends`` when it is over: the time
    is set back to now, but only if it is still that one. A request that begins while another runs answers None and
    writes a time of its own, so neither sets the time back: when the other ends is not known here, and the session
    then counts as used until the later of their timeouts. A session that ended, or a folder that cannot be written,
    needs no note."""
    path, now = folder / TOUCHED, time.time_ns()
    at = now + int(max(seconds, 0.0) * 1e9)
    try:
        there = path.stat().st_mtime_ns if path.exists() else 0
        if ends is not None and there == ends:
            there = 1  # the request's own time, which now replaces
        if seconds > 0:
            at = max(at, there + 1_000_000)  # later than what is there, which is then no longer the other's own
        if at <= there:
            return None
        if not there:
            path.touch()
        os.utime(path, ns=(at, at))
        return at if seconds > 0 and there <= now else None
    except OSError:
        return None


@contextlib.contextmanager
def in_use(folder: Path, seconds: float):
    """A session is in use while a request to it runs, for ``seconds`` at most."""
    mine = touch(folder, seconds)
    try:
        yield
    finally:
        touch(folder, ends=mine)


def keep(ctx: Context, session: str, reason: str):
    """Keeps a session: its folder, its instance, its template and its launch file are never removed by retention."""
    if not ID.match(session):
        raise ParamError(f"session: {session!r} is not a session id")
    if not reason.strip():
        raise ParamError("reason: say why the session is kept")
    folder, record = find(ctx, session)
    path = folder / SESSION
    record["kept"] = {"reason": reason.strip(), "at": now(), "job": ctx.job}
    write_json(path, record)
    # kept.json is what marks a kept session for retention: the session and what it names
    write_json(path.parent / KEPT, {**record["kept"], "session": session, "instance": record["instance"]["name"],
                                    "template": record["instance"]["template"],
                                    "launch": record["launch"]["sha256"]})
    ctx.summary(f"session {session} kept: {reason.strip()}")
    return {"session": session, "kept": record["kept"], "roots": kept_roots(folder.parent)}


def kept_roots(root: Path) -> dict[str, list[str]]:
    """What kept sessions name, which retention never removes: sessions, instances, templates and launch files."""
    out = {"sessions": [], "instances": [], "templates": [], "launches": []}
    for path in sorted(root.glob(f"*/{KEPT}")) if root.is_dir() else []:
        try:
            kept = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out["sessions"].append(kept["session"])
        out["instances"].append(kept["instance"])
        out["templates"].append(kept["template"])
        out["launches"].append(kept["launch"])
    # an imported session names no template, and may name no launch file
    return {key: sorted({value for value in values if value}) for key, values in out.items()}


# --- the client channel, from outside the session --------------------------------------------------------------------


def reads_requests(ctx: Context, session: str) -> Path:
    """The folder of a session whose client reads requests; refused for one that ended or gave up the card."""
    folder, record = find(ctx, session)
    state = record.get("state")
    if state != "running" or record.get("released"):
        raise ParamError(f"session {session} " + (idles.released_text(record) or f"is {state}, not running")
                         + ": its client reads no requests")
    return folder


def send(ctx: Context, session: str, action: str, values: dict | None = None, timeout: float = 45.0):
    """One request to a running session's client fixture through the session's channel, and its answer. Requests from
    several senders at once take turns: each waits until the channel is free (up to ``timeout``)."""
    folder = reads_requests(ctx, session)
    with in_use(folder, float(timeout)):
        reads_requests(ctx, session)  # looked at again: it may have given up the card just before the touch
        try:
            done = channels.send(folder / channels.FOLDER, action, values or {}, timeout=float(timeout),
                                 cancelled=ctx.cancelled)
        except channels.ChannelError as error:
            raise EnvironmentProblem(str(error)) from None
    answer = done["answer"]
    ok = bool(answer.get("ok"))
    if ok:
        ctx.summary(f"session {session}: {action} answered ({done['request']['id']})")
    else:
        ctx.finding(f"session {session}: {action} answered not ok: {answer.get('error')}")
    return {"session": session, "id": done["request"]["id"], "ok": ok, "answer": answer, "file": done["file"]}
