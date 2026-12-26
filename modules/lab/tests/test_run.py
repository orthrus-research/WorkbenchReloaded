"""lab.run with a fake game: a Python server that listens on the session's port and a client that joins it and
"captures" a view each time the server teleports it. A tour is played view by view and filed by label; the session's
inputs reach the command lines and session.json and never the template; the receipt is checked before start (a JDK
of another build is refused, the same build at another path accepted); a failure names its decisive line and crash
report; a debug session writes its attach configuration; a kept session is a retention root."""

import ctypes.util
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(REPO / "core"), str(REPO / "sdk" / "python"), str(REPO / "modules" / "lab")]

from wb_core.module import Context, EnvironmentProblem, ParamError  # noqa: E402
from wb_lab import channel as channels  # noqa: E402
from wb_lab import desktop as desktops  # noqa: E402
from wb_lab import instance as instances  # noqa: E402
from wb_lab import run as runs  # noqa: E402
from wb_lab import worlds  # noqa: E402
from wb_lab.store import Store  # noqa: E402

BUILD = "26.0.2.1+1"
# A hidden desktop needs its compositor; the stand-in client's window is an X window, opened with libX11.
HIDDEN = bool(desktops.available() and ctypes.util.find_library("X11"))

# A stand-in client: opens a window, says which displays it was given, then exits 3.
WINDOW_CLIENT = (
    "import ctypes, ctypes.util, os, sys, time\n"
    "x = ctypes.CDLL(ctypes.util.find_library('X11'))\n"
    "x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = ctypes.c_void_p, [ctypes.c_char_p]\n"
    "x.XDefaultRootWindow.restype, x.XDefaultRootWindow.argtypes = ctypes.c_ulong, [ctypes.c_void_p]\n"
    "x.XCreateSimpleWindow.restype = ctypes.c_ulong\n"
    "x.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_int] * 2"
    " + [ctypes.c_uint] * 3 + [ctypes.c_ulong] * 2\n"
    "x.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]\n"
    "x.XFlush.argtypes = [ctypes.c_void_p]\n"
    "display = x.XOpenDisplay(None)\n"
    "x.XMapWindow(display, x.XCreateSimpleWindow(display, x.XDefaultRootWindow(display), 0, 0, 320, 200,"
    " 0, 0, 0))\n"
    "x.XFlush(display)\n"
    "print('on', os.environ.get('WAYLAND_DISPLAY'), os.environ.get('DISPLAY'),"
    " os.environ.get('HYPRLAND_INSTANCE_SIGNATURE'), flush=True)\n"
    "time.sleep(1)\n"
    "sys.exit(3)\n"
)

FAKE = r'''
import json, os, socket, sys, threading, time
from pathlib import Path
args = [a for a in sys.argv[1:] if not a.startswith("-D")]  # a JVM's options, as the game would take them
side = args[0]
here = Path.cwd()
(here / "argv.json").write_text(json.dumps(sys.argv))
if side == "server":
    values = dict(l.split("=", 1) for l in Path("server.properties").read_text().splitlines() if "=" in l)
    if os.environ.get("FAKE_WORLD"):  # the level the server loads, or generates: how many starts it has seen
        level = here / "world" / "level.dat"
        level.parent.mkdir(exist_ok=True)
        level.write_text(str(int(level.read_text()) + 1 if level.exists() else 1))
    listener = socket.socket()
    listener.bind(("127.0.0.1", int(values["server-port"])))
    listener.listen(1)
    print("[Server thread/INFO]: Done (0.1s)! For help, type help", flush=True)
    joined = []
    def accept():
        connection, _ = listener.accept()
        joined.append(connection)
        print("[Server thread/INFO]: CubicLab joined the game", flush=True)
    threading.Thread(target=accept, daemon=True).start()
    log = open("commands.log", "a")
    for line in sys.stdin:
        line = line.strip()
        log.write(line + "\n")
        log.flush()
        if line == "stop":
            if os.environ.get("FAKE_IGNORE_STOP"):
                continue
            print("[Server thread/INFO]: Stopping the server", flush=True)
            break
        if line.startswith("tp ") and joined:
            joined[0].sendall(b"tp\n")
    sys.exit(0)
if os.environ.get("FAKE_CRASH"):
    folder = here / "crash-reports"
    folder.mkdir(exist_ok=True)
    (folder / "crash-2026-11-24_10.00.00-client.txt").write_text(
        "---- Minecraft Crash Report ----\nDescription: Rendering screen\n\njava.lang.IllegalStateException: no GL\n")
    print('Exception in thread "main" java.lang.IllegalStateException: no GL', flush=True)
    sys.exit(3)
connection = socket.create_connection(("127.0.0.1", int(args[args.index("--port") + 1])))
if os.environ.get("FAKE_DEAF"):  # a client that does not end when it is asked to
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if os.environ.get("FAKE_WINDOW"):  # a window on the display the client was given, open while the client runs
    import ctypes, ctypes.util
    x = ctypes.CDLL(ctypes.util.find_library("X11"))
    x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = ctypes.c_void_p, [ctypes.c_char_p]
    x.XDefaultRootWindow.restype, x.XDefaultRootWindow.argtypes = ctypes.c_ulong, [ctypes.c_void_p]
    x.XCreateSimpleWindow.restype = ctypes.c_ulong
    x.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_int] * 2 + [ctypes.c_uint] * 3 + \
        [ctypes.c_ulong] * 2
    x.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x.XFlush.argtypes = [ctypes.c_void_p]
    x.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
    display = x.XOpenDisplay(None)
    # X starts with its first client, and the compositor can miss a window mapped before it manages them (it selects
    # SubstructureRedirectMask, 1 << 20, on the root: all_event_masks, the 13th long). A game opens its window later.
    root, until = (ctypes.c_long * 32)(), time.monotonic() + 20
    while time.monotonic() < until:
        x.XGetWindowAttributes(display, x.XDefaultRootWindow(display), root)
        if root[12] & 1 << 20:
            break
        time.sleep(0.02)
    x.XMapWindow(display, x.XCreateSimpleWindow(display, x.XDefaultRootWindow(display), 0, 0, 320, 200, 0, 0, 0))
    x.XFlush(display)
    print("window on", os.environ.get("WAYLAND_DISPLAY"), os.environ.get("DISPLAY"), flush=True)
    if os.environ.get("FAKE_WINDOW") == "closes":  # as a game does: the program ends when its window is closed
        def watch():
            x.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            x.XNextEvent(display, ctypes.create_string_buffer(256))  # Xlib exits the process when the window goes
        threading.Thread(target=watch, daemon=True).start()
if os.environ.get("FAKE_FIXTURE"):  # a fixture mod: answers the requests of the session's client channel
    channel = Path(next(a.split("=", 1)[1] for a in sys.argv if a.startswith("-Dfixture.channel=")))
    (channel / "fixture-ready.json").write_text("{}")
    print("fixture ready", flush=True)
    while True:
        inbox = channel / "request.json"
        if inbox.exists():
            query = json.loads(inbox.read_text())
            os.replace(inbox, channel / "responses" / (query["id"] + "-request.json"))
            answer = channel / "responses" / (query["id"] + ".json")
            failed = query["action"] == "fail"
            answer.with_suffix(".tmp").write_text(json.dumps({"ok": not failed, "result": {"echo": query},
                                                              "error": "asked to fail" if failed else None}))
            os.replace(answer.with_suffix(".tmp"), answer)
            if query["action"] == "quit":
                sys.exit(0)
        time.sleep(0.05)
if os.environ.get("FAKE_OPEN_SECONDS"):
    time.sleep(float(os.environ["FAKE_OPEN_SECONDS"]))
    sys.exit(0)
shots = here / "screenshots"
shots.mkdir(exist_ok=True)
count = [0]
lock = threading.Lock()
def capture():
    with lock:
        count[0] += 1
        (shots / f"2026-11-24_10.00.{count[0]:02d}.png").write_bytes(b"png %d" % count[0])
        print("[Client thread/INFO]: Game view captured", flush=True)
if os.environ.get("FAKE_AGENT"):  # the drive agent: takes a route from its inbox, flies it, then the view settles
    def agent():
        inbox, outbox = here / "wb-inbox", here / "wb-outbox"
        outbox.mkdir(exist_ok=True)
        while True:
            for request in sorted(inbox.glob("*.json")) if inbox.is_dir() else []:
                body = json.loads(request.read_text())
                route = json.loads(Path(body["file"]).read_text())
                (outbox / request.name).write_text(json.dumps({"id": request.stem, "ok": True,
                                                               "result": {"frames": len(route["poses"])}}))
                request.unlink()
                (here / "routes.log").open("a").write(json.dumps(body) + "\n")
                (here / "wb-route").mkdir(exist_ok=True)
                (here / "wb-route" / (body["name"] + ".csv")).write_text("tick,frame\n0,0\n")
                n = len(route["poses"])
                print(f"[Client thread/INFO] [WbDrive]: WB ROUTE done {body['name']} poses={n} frames={n} "
                      f"planned={(n - 1) / route['fps']:.3f}s actual={(n - 1) / route['fps']:.3f}s ticks={n - 1}",
                      flush=True)
                capture()
            time.sleep(0.05)
    threading.Thread(target=agent, daemon=True).start()
for line in connection.makefile():
    if line.strip() == "tp":
        capture()
time.sleep(3600)
'''


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Sessions(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="wb-run-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        os.environ["WB_TURN_TOKEN"] = "a-token"
        self.addCleanup(os.environ.pop, "WB_TURN_TOKEN", None)
        for name in ("FAKE_CRASH", "FAKE_IGNORE_STOP", "FAKE_OPEN_SECONDS", "FAKE_FIXTURE", "FAKE_WORLD", "FAKE_AGENT",
                     "FAKE_WINDOW", "FAKE_DEAF"):
            self.addCleanup(os.environ.pop, name, None)
        self.system = "linux"
        self.store = self.root / "store"
        self.cache = self.root / "cache"
        self.jdk = self.store / "jdks" / BUILD / self.system / f"jdk-{BUILD}"
        self.make_jdk(self.jdk, BUILD)
        (self.cache / "libraries").mkdir(parents=True)
        (self.cache / "libraries" / "lib.jar").write_bytes(b"a library")
        self.mod = b"a mod"
        (self.store / "files" / sha256(self.mod)).mkdir(parents=True)
        (self.store / "files" / sha256(self.mod) / "mod-1.jar").write_bytes(self.mod)
        self.launch_doc = {
            "schema": 1, "project": "game", "launch": "default", "commit": "a" * 40, "tree": "b" * 40, "set": "c" * 40,
            "store": str(self.store), "runtime": {"kind": "cleanroom", "version": "1", "java": 26, "jdk": BUILD},
            "members": [{"member": "game:mod@both", "sha256": sha256(self.mod), "file": "mod-1.jar",
                         "path": f"files/{sha256(self.mod)}/mod-1.jar", "side": "both"}],
            "jvm": {"client": ["-Dgame.mode=own"], "server": []}, "collect": [], "failures": [r"Description: "],
            "params": {}, "tour": {"setup": ["time set 6000"], "client_jvm": ["-Dgame.tour=true"],
                                   "captured": "Game view captured", "leave_seconds": 0},
            "drivers": {"probe": {"command": ["{python}", "{root}/driver.py", "{instance_json}", "{session_id}"]},
                        "hidden": {"command": ["{python}", "{root}/hidden.py", "{desktop}", "{desktop_launcher}"]},
                        "refusal": {"command": ["{python}", "{root}/refusal.py", "{desktop}", "{desktop_launcher}"],
                                    "expect": "refused", "refusal": r"RESULT stage=\S+ PASS"},
                        "server": {"command": ["{python}", "{root}/server.py", "{desktop}", "{desktop_launcher}"],
                                   "expect": "server", "pass": r"^START_LOW_RESULT PASS"}}}
        self.config = {"instances": str(self.root / "instances"), "runtime_cache": str(self.cache),
                       "sessions": str(self.root / "sessions")}
        self.lab = {"trusted": ["game"], "env": {"OLD_TURN": "token"}}
        self.make_instance("game")
        self.tour = self.root / "tour.json"
        self.tour.write_text(json.dumps([{"label": "arrive", "x": 1, "y": 100, "z": 2, "yaw": 0, "pitch": 10,
                                          "commands": ["weather clear"]},
                                         {"label": "look-east", "x": 5, "y": 110, "z": 2, "yaw": 90, "pitch": 0}]),
                             encoding="utf-8")

    def make_jdk(self, home: Path, build: str):
        (home / "bin").mkdir(parents=True)
        (home / "bin" / "java").write_bytes(b"a java")
        (home / "release").write_text(f'JAVA_RUNTIME_VERSION="{build}"\n', encoding="utf-8")

    def make_instance(self, name: str):
        """An instance as lab.build leaves one: a template in the store, hard-linked, with its receipt."""
        staging = self.root / "instances" / ".store" / "staging" / name
        launch = json.dumps(self.launch_doc, indent=1).encode()
        for side in ("server", "client"):
            (staging / side / "mods").mkdir(parents=True)
            (staging / side / "mods" / "mod-1.jar").write_bytes(self.mod)
            (staging / side / "fake.py").write_text(FAKE, encoding="utf-8")
        (staging / "server" / "server.properties").write_text("server-port=25565\nview-distance=12\n", encoding="utf-8")
        (staging / "client" / "options.txt").write_text("renderDistance:12\nmaxFps:120\n", encoding="utf-8")
        (staging / "launch.json").write_bytes(launch)
        java = "{jdk:26}/bin/java"
        files = {"{jdk:26}/release": self.jdk / "release", java: self.jdk / "bin" / Path(java).name,
                 "{cache}/libraries/lib.jar": self.cache / "libraries" / "lib.jar"}
        receipt = {
            "schema": instances.SCHEMA, "key": "k" + name, "base": "cubature:standalone", "system": self.system,
            # what a session reads of the base: its view keys and the server's ready line
            "session": {"placeholders": ["port"], "server_properties": "{instance}/server/server.properties",
                        "default_port": 25565, "ready": "",
                        "views": {"horizontal": ["server/server.properties:view-distance"],
                                  "client_render": ["client/options.txt:renderDistance"]}},
            "launch": {"sha256": sha256(launch), "file": "launch.json", "project": "game", "launch": "default",
                       "commit": "a" * 40, "members": {"game:mod@both": sha256(self.mod)}},
            "jdk": {"26": {"build": BUILD}}, "player": {"name": "CubicLab", "uuid": "u"},
            "members": [{"member": "game:mod@both", "sha256": sha256(self.mod),
                         "placed": ["{instance}/server/mods/mod-1.jar", "{instance}/client/mods/mod-1.jar"]}],
            # the fake game is the JVM's first argument, so a session's options go after it (jvm_at)
            "server": {"cwd": "{instance}/server", "command": [sys.executable, "{instance}/server/fake.py", "server"],
                       "jvm_at": 2},
            "client": {"cwd": "{instance}/client",
                       "command": [sys.executable, "{instance}/client/fake.py", "-Dgame.mode=own", "client",
                                   "--width", "1280", "--height", "720", "--port", "{port}"], "jvm_at": 3},
            "files": {key: {"sha256": sha256(path.read_bytes()), "bytes": path.stat().st_size}
                      for key, path in files.items()},
        }
        (staging / instances.RECEIPT).write_text(json.dumps(receipt, indent=1), encoding="utf-8")
        store = Store(self.root / "instances" / ".store", instances.LAYOUT)
        store.adopt_template(staging, "k" + name, {"name": name})
        store.materialize("k" + name, self.root / "instances" / name)
        made = json.loads((self.root / "instances" / name / instances.RECEIPT).read_text(encoding="utf-8"))
        made["name"] = name
        (self.root / "instances" / name / instances.RECEIPT).write_text(json.dumps(made), encoding="utf-8")

    def context(self, label: str = "s") -> Context:
        return Context({"job": "direct", "command": "lab.run", "module": "lab", "work": str(self.root / "work"),
                        "out": str(self.root / "out" / label), "module_config": self.config, "lab": self.lab},
                       lambda event: None)

    def play(self, **params):
        ctx = self.context(params.pop("label", "s"))
        params.setdefault("instance", "game")
        result = runs.run(ctx, **params)
        record = json.loads((Path(result["folder"]) / runs.SESSION).read_text(encoding="utf-8"))
        return ctx, result, record

    def instance(self, name: str = "game") -> Path:
        return self.root / "instances" / name

    # -- tours ---------------------------------------------------------------------------------------------------
    def test_a_tour_captures_every_view_and_files_it_by_label(self):
        ctx, result, record = self.play(kind="tour", tour=str(self.tour), window="1920x1080", jvm=["client:-Dx=1"],
                                        view={"horizontal": 16})
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        folder = Path(result["folder"])
        self.assertEqual(sorted(p.name for p in (folder / "tour").glob("*.png")), ["01-arrive.png", "02-look-east.png"])
        self.assertEqual(record["tour"]["captured"], 2)
        sent = (self.instance() / "server" / "commands.log").read_text().splitlines()
        self.assertEqual(sent[:3], ["time set 6000", "setworldspawn 1 100 2", "gamemode spectator CubicLab"])
        self.assertIn("weather clear", sent)
        self.assertIn("tp CubicLab 5 110 2 90 0", sent)
        self.assertEqual(sent[-2:], ["kick CubicLab Tour finished", "stop"])
        client = record["commands"]["client"]
        self.assertEqual(client[2:5], ["-Dgame.mode=own", "-Dgame.tour=true", "-Dx=1"])  # after the launch's own
        self.assertEqual(client[client.index("--width") + 1:client.index("--width") + 4], ["1920", "--height", "1080"])
        self.assertEqual(client[-1], str(record["inputs"]["port"]))
        self.assertEqual(record["exit"]["server"], 0)
        self.assertEqual(record["stop"]["how"], "stop")
        # session.json: identity and inputs
        self.assertEqual(record["schema"], runs.SCHEMA)
        self.assertEqual(record["members"], {"game:mod@both": sha256(self.mod)})
        self.assertEqual(record["jdk"]["build"], BUILD)
        self.assertIn("name", record["gpu"])
        self.assertEqual(record["window"], "1920x1080")
        self.assertEqual(record["inputs"]["edits"], ["server/server.properties:view-distance=16"])
        self.assertTrue(record["evidence"])
        self.assertIsNone(record["failure"])
        self.assertIn("server_jvm", record["timings"])
        # its holder, so a reader can tell it from one whose process is gone, and the tour's progress as it went
        self.assertEqual((record["holder"]["pid"], record["holder"]["host"]), (os.getpid(), socket.gethostname()))
        self.assertEqual(record["progress"], {"views": 2, "captured": 2, "last": "look-east"})
        self.assertEqual(record["inputs"]["driver_args"], [])
        self.assertEqual((record["world"]["match"], record["world"]["writer_mismatch"]), ("writer", False))
        # the inputs were the session's: the instance's files are as the template made them
        self.assertEqual((self.instance() / "server" / "server.properties").read_text(),
                         "server-port=25565\nview-distance=12\n")
        template = self.root / "instances" / ".store" / "templates" / "kgame" / "instance"
        self.assertEqual((template / "server" / "server.properties").read_text(), "server-port=25565\nview-distance=12\n")

    def route(self, name: str, poses: list[tuple], fps: float = 20, phases=None) -> Path:
        path = self.root / f"{name}.json"
        path.write_text(json.dumps({"format": "wb/route/v1", "fps": fps, "frames": len(poses), "poses": [
            {"frame": i, "t": i / fps, "x": x, "y": y, "z": z, "yaw": 0, "pitch": 0,
             "phase": (phases or {}).get(i, "move")} for i, (x, y, z) in enumerate(poses)]}), encoding="utf-8")
        return path

    def test_a_route_view_is_flown_by_the_agent_and_its_end_captured(self):
        os.environ["FAKE_AGENT"] = "1"
        route = self.route("flight", [(5 + 0.8 * i, 110, 2) for i in range(41)])  # 16 blocks/s for 2 s
        views = json.loads(self.tour.read_text(encoding="utf-8"))
        views[1]["route"] = route.name  # beside the tour
        tour = self.root / "route-tour.json"
        tour.write_text(json.dumps(views), encoding="utf-8")
        ctx, result, record = self.play(kind="tour", tour=str(tour))
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        folder = Path(result["folder"]) / "tour"
        self.assertEqual(sorted(p.name for p in folder.glob("*.png")),
                         ["01-arrive.png", "02-look-east.png", "03-look-east-end.png"])
        self.assertEqual(record["tour"]["captured"], 3)
        flown = record["tour"]["routes"]
        self.assertEqual([(r["view"], r["name"], r["poses"], r["planned_s"]) for r in flown],
                         [("look-east", "02-look-east", 41, 2.0)])
        self.assertEqual(flown[0]["sha256"], sha256(route.read_bytes()))
        self.assertTrue((folder / "02-look-east.csv").is_file())
        self.assertEqual(record["inputs"]["tour"]["routes"][0]["sha256"], sha256(route.read_bytes()))
        asked = [json.loads(l) for l in (self.instance() / "client" / "routes.log").read_text().splitlines()]
        self.assertEqual([(a["action"], a["name"], a["file"]) for a in asked],
                         [("route", "02-look-east", str(route.resolve()))])

    def test_a_route_view_without_the_agent_fails_plainly(self):
        route = self.route("flight", [(5, 110, 2), (5.5, 110, 2)])
        views = json.loads(self.tour.read_text(encoding="utf-8"))
        views[1]["route"] = str(route)
        tour = self.root / "route-tour.json"
        tour.write_text(json.dumps(views), encoding="utf-8")
        saved, runs.AGENT_TIMEOUT = runs.AGENT_TIMEOUT, 1.0
        self.addCleanup(setattr, runs, "AGENT_TIMEOUT", saved)
        ctx, _, record = self.play(kind="tour", tour=str(tour))
        self.assertNotEqual(ctx.outcome, "ok")
        self.assertIn("wbdrive@client", json.dumps(record["failure"]))

    def test_routes_the_server_would_refuse_are_refused_before_start(self):
        views = json.loads(self.tour.read_text(encoding="utf-8"))
        cases = {"cuts at frame 1": self.route("cut", [(5, 110, 2), (6, 110, 2)], phases={1: "cut"}),
                 "moves 9.00 blocks in one tick": self.route("fast", [(5, 110, 2), (14, 110, 2)]),
                 "starts 50.0 blocks from the view": self.route("far", [(55, 110, 2), (55.5, 110, 2)]),
                 "is not wb/route/v1": self.root / "tour.json"}
        for why, route in cases.items():
            views[1]["route"] = str(route)
            tour = self.root / "refused.json"
            tour.write_text(json.dumps(views), encoding="utf-8")
            with self.subTest(why=why), self.assertRaisesRegex(ParamError, why):
                self.play(kind="tour", tour=str(tour), label=why.split()[0])
        # one pose in two at 40 fps: the step is a tick's, not a frame's
        slow = self.route("forty", [(5 + 0.3 * i, 110, 2) for i in range(81)], fps=40)
        self.assertAlmostEqual(runs.read_route({"label": "v", "x": 5, "y": 110, "z": 2, "route": str(slow)},
                                               self.tour)["max_step"], 0.6)
        self.launch_doc["tour"]["spectator"] = False
        self.make_instance("walker")
        views[1]["route"] = str(self.route("ok", [(5, 110, 2), (5.5, 110, 2)]))
        tour = self.root / "walker.json"
        tour.write_text(json.dumps(views), encoding="utf-8")
        with self.assertRaisesRegex(ParamError, "spectator rule"):
            self.play(instance="walker", kind="tour", tour=str(tour))

    def test_steps_between_views_far_apart_in_height(self):
        steps = runs.Session._descend_steps({"y": 200}, {"y": 40}, 32)
        self.assertEqual(steps, [168, 136, 104, 72])
        self.assertEqual(runs.Session._descend_steps({"y": 100}, {"y": 120}, 32), [])

    def test_a_tours_view_distance_is_chunks_or_a_table_of_them(self):
        views = json.loads(self.tour.read_text(encoding="utf-8"))
        bare = self.root / "bare-distance.json"
        bare.write_text(json.dumps({"viewDistance": 4, "views": views}), encoding="utf-8")
        ctx, _, record = self.play(kind="tour", tour=str(bare), label="bare")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["inputs"]["edits"], ["server/server.properties:view-distance=4",
                                                     "client/options.txt:renderDistance=4"])
        named = self.root / "named-distance.json"
        named.write_text(json.dumps({"viewDistance": {"horizontal": 6, "clientRender": 8}, "views": views}),
                         encoding="utf-8")
        ctx, _, record = self.play(kind="tour", tour=str(named), label="named")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["inputs"]["edits"], ["server/server.properties:view-distance=6",
                                                     "client/options.txt:renderDistance=8"])
        for number, declared in enumerate((True, -1, "4", 4.5, [4], {"horizontal": "4"})):
            wrong = self.root / f"wrong-distance-{number}.json"
            wrong.write_text(json.dumps({"viewDistance": declared, "views": views}), encoding="utf-8")
            with self.assertRaisesRegex(ParamError, "chunks, or a table of named chunks"):
                self.play(kind="tour", tour=str(wrong), label=f"wrong-{number}")
        self.assertEqual(runs.tour_distances({"views": {"vertical": ["server/x.cfg:I:v"]}}, None, "t.json"), {})
        self.assertEqual(runs.tour_distances({"views": {"horizontal": ["server/server.properties:view-distance"]}}, 0,
                                             "t.json"), {})  # a bare 0 declares none
        with self.assertRaisesRegex(ParamError, "neither of horizontal, client_render"):
            runs.tour_distances({"views": {"vertical": ["server/x.cfg:I:v"]}}, 4, "t.json")

    def test_a_tour_without_the_launchs_rules_is_refused(self):
        del self.launch_doc["tour"]
        self.make_instance("bare")
        with self.assertRaisesRegex(ParamError, "no tour rules"):
            self.play(instance="bare", kind="tour", tour=str(self.tour))

    # -- the receipt, checked before start -----------------------------------------------------------------------
    def test_a_jdk_of_another_build_is_refused_and_the_same_build_elsewhere_accepted(self):
        other = self.root / "elsewhere" / "jdk-other"
        self.make_jdk(other, "26.0.1+8")
        with self.assertRaisesRegex(ParamError, "is build 26.0.1\\+8.*refused before start"):
            self.play(kind="tour", tour=str(self.tour), jdk=str(other))
        self.assertFalse((self.instance() / "server" / "argv.json").exists())  # nothing started
        same = self.root / "elsewhere" / "jdk-same"
        shutil.copytree(self.jdk, same)
        ctx, _, record = self.play(kind="tour", tour=str(self.tour), jdk=str(same), label="same")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["jdk"]["home"], str(same))
        self.assertEqual(record["jdk"]["build"], BUILD)

    def test_a_cache_file_that_changed_is_refused_before_start(self):
        (self.cache / "libraries" / "lib.jar").write_bytes(b"other bytes")
        with self.assertRaisesRegex(ParamError, "differs from its receipt.*lib.jar"):
            self.play(kind="tour", tour=str(self.tour))

    def test_run_needs_the_lease(self):
        os.environ.pop("WB_TURN_TOKEN")
        with self.assertRaisesRegex(EnvironmentProblem, "under the GPU lease"):
            self.play(kind="tour", tour=str(self.tour))

    # -- failures and stops --------------------------------------------------------------------------------------
    def test_a_failure_names_the_decisive_line_the_crash_report_and_the_next_command(self):
        os.environ["FAKE_CRASH"] = "1"
        ctx, result, record = self.play(kind="tour", tour=str(self.tour))
        self.assertEqual(ctx.outcome, "finding")
        failure = record["failure"]
        self.assertEqual(failure["line"], "Description: Rendering screen")
        self.assertEqual(Path(failure["crash_report"]).name, "crash-2026-11-24_10.00.00-client.txt")
        self.assertTrue(Path(failure["crash_report"]).is_file())  # kept in the session folder
        self.assertIn("wb play --from", failure["next"])
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["exit"]["client"], 3)
        self.assertIn("Description: Rendering screen", ctx.findings[0])

    def test_a_server_that_does_not_stop_is_killed_after_the_grace(self):
        os.environ["FAKE_IGNORE_STOP"] = "1"
        saved = runs.STOP_GRACE
        runs.STOP_GRACE = 1.0
        self.addCleanup(setattr, runs, "STOP_GRACE", saved)
        ctx, _, record = self.play(kind="tour", tour=str(self.tour))
        self.assertEqual(record["stop"]["how"], "killed")
        self.assertIn("did not stop", ctx.findings[0])

    def test_an_open_session_relays_commands_until_the_game_is_closed(self):
        os.environ["FAKE_OPEN_SECONDS"] = "3"
        session = "20261124-100000-abcdef"
        commands = self.root / "sessions" / session / "commands.txt"

        def write():
            deadline = time.monotonic() + 20
            while not commands.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            with commands.open("a", encoding="utf-8") as stream:
                stream.write("say hello\n")
        threading.Thread(target=write, daemon=True).start()
        ctx, _, record = self.play(kind="open", session=session)
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertIn("say hello", (self.instance() / "server" / "commands.log").read_text().splitlines())
        self.assertEqual(record["exit"]["client"], 0)

    def test_an_open_session_matches_its_world_by_key_and_a_launch_can_ask_for_the_writer(self):
        os.environ["FAKE_OPEN_SECONDS"] = "1"
        ctx, _, record = self.play(kind="open")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["world"]["match"], "key")
        self.launch_doc["world"] = "writer"
        self.make_instance("strict")
        ctx, _, record = self.play(kind="open", instance="strict", label="strict")
        self.assertEqual((ctx.outcome, record["world"]["match"]), ("ok", "writer"))
        self.launch_doc["world"] = "any"
        self.make_instance("bogus")
        with self.assertRaisesRegex(ParamError, "the launch's world is 'any', none of key, writer"):
            self.play(kind="open", instance="bogus", label="bogus")

    def test_driver_args_are_only_a_drivers(self):
        with self.assertRaisesRegex(ParamError, "a tour session runs no driver"):
            self.play(kind="tour", tour=str(self.tour), driver_args=["fast"])

    def test_a_drivers_arguments_go_where_its_command_names_args_else_at_its_end_and_no_shell_reads_them(self):
        values = {"python": "py", "root": "/r"}
        tricky = ["two words", "$(rm -rf /)", "{root}", "; echo", ""]
        self.assertEqual(runs.driver_argv(["{python}", "{root}/d.py", "{args}", "--last"], values, tricky),
                         ["py", "/r/d.py", *tricky, "--last"])  # each one word as given, nothing in it filled
        self.assertEqual(runs.driver_argv(["{python}", "{root}/d.py"], values, ["a", "b"]), ["py", "/r/d.py", "a", "b"])
        self.assertEqual(runs.driver_argv(["{python}", "{args}"], values, []), ["py"])
        with self.assertRaisesRegex(ParamError, "inside a word"):
            runs.driver_argv(["{python}", "--scenario={args}"], values, ["x"], "probe")

    def test_session_close_ends_an_open_session_as_a_closed_game(self):
        os.environ["FAKE_OPEN_SECONDS"] = "600"  # nobody closes this game
        session = "20261124-100000-c105ed"
        self.write_commands(session, ["say hello", "session nonsense", "session close"], fixture=False)
        began = time.monotonic()
        ctx, result, record = self.play(kind="open", session=session)
        self.assertLess(time.monotonic() - began, 60)
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["close"]["how"], "signal")             # no desktop of its own: its processes were asked
        self.assertEqual(record["stop"]["how"], "stop")                # and the server stopped by itself, as after any
        sent = (self.instance() / "server" / "commands.log").read_text().splitlines()
        self.assertEqual(sent, ["say hello", "stop"])                  # the session's own lines never reach the server
        self.assertIn("closed", record["timings"])
        self.assertIs(result["clean_exit"], True)

    # -- giving up the card ----------------------------------------------------------------------------------------
    def idle_play(self, session: str, waiting=lambda: ["wb play game:lab driver"], desktop: str = "", **env):
        """An open session played with short times for the rule, on a stand-in for the hidden desktop."""
        os.environ.update({"FAKE_OPEN_SECONDS": "600", "FAKE_WORLD": "1", **env})
        for name, value in (("NOTICE", 1.0), ("GIVE_UP", 2.0)):
            self.addCleanup(setattr, runs.idles, name, getattr(runs.idles, name))
            setattr(runs.idles, name, value)
        rule = runs.Session.idle_rule

        def on_a_desktop(this, commands):  # the rule asks whether there is a hidden desktop, and nothing else of it
            this.desktop, saved = this.desktop or object(), this.desktop
            try:
                return rule(this, commands)
            finally:
                this.desktop = saved
        self.addCleanup(setattr, runs.Session, "idle_rule", rule)
        runs.Session.idle_rule = on_a_desktop
        return self.play(kind="open", session=session, limit=20 if desktop else 8, desktop=desktop,
                         **({"waiting": waiting} if waiting else {}))

    def test_an_idle_session_gives_up_the_card_with_its_game_closed_and_its_world_kept(self):
        ctx, result, record = self.idle_play("20261226-100000-1d1e01")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["released"]["for"], ["wb play game:lab driver"])
        self.assertGreaterEqual(record["released"]["idle_s"], 2.0)
        self.assertEqual((record["state"], record["close"]["how"], record["stop"]["how"]), ("ended", "signal", "stop"))
        self.assertTrue(record["world"]["kept"])
        self.assertIs(result["clean_exit"], True)
        self.assertIn(f"its world is kept as {record['world']['kept']}", runs.idles.released_text(record))

    def test_a_session_nobody_waits_for_or_that_may_have_a_person_keeps_the_card(self):
        for number, waiting in enumerate((lambda: [], None)):
            with self.subTest(waiting=waiting):
                ctx, _, record = self.idle_play(f"20261226-100000-1d1e1{number}", waiting)
                self.assertNotIn("released", record)
                self.assertIn("reached its limit", " ".join(ctx.findings))
                self.assertIs(record["idle"]["gives_up"], waiting is not None)

    def test_a_held_session_keeps_the_card(self):
        session = "20261226-100000-1d1e20"
        self.write_commands(session, ["session hold"], fixture=False)
        ctx, _, record = self.idle_play(session)
        self.assertNotIn("released", record)
        self.assertIs(record["idle"]["held"], True)
        self.assertIn("reached its limit", " ".join(ctx.findings))

    def test_a_session_somebody_uses_keeps_the_card(self):
        session = "20261226-100000-1d1e30"
        folder, done = self.root / "sessions" / session, threading.Event()
        self.addCleanup(done.set)

        def use():
            while not done.wait(0.4):
                if folder.is_dir():
                    runs.touch(folder)
        threading.Thread(target=use, daemon=True).start()
        ctx, _, record = self.idle_play(session)
        self.assertNotIn("released", record)
        self.assertIn("reached its limit", " ".join(ctx.findings))

    @unittest.skipUnless(HIDDEN, "a hidden desktop needs sway, and the stand-in client's window libX11")
    def test_an_idle_session_on_the_hidden_desktop_closes_its_window(self):
        os.environ["FAKE_WINDOW"] = "closes"
        ctx, result, record = self.idle_play("20261226-100000-1d1e50", desktop="hidden")
        self.assertEqual((record["close"]["how"], record["stop"]["how"]), ("window", "stop"))
        self.assertTrue(record["world"]["kept"])
        self.assertIn("released", record)

    def test_a_client_that_does_not_end_when_asked_is_not_killed_for_another_play(self):
        self.addCleanup(setattr, runs, "CLOSE_GRACE", runs.CLOSE_GRACE)
        runs.CLOSE_GRACE = 0.5
        ctx, _, record = self.idle_play("20261226-100000-1d1e40", FAKE_DEAF="1")
        self.assertNotIn("released", record)
        self.assertEqual(record["idle"]["why"], "its client did not end when it was asked to")
        self.assertIn("reached its limit", " ".join(ctx.findings))

    def test_what_counts_as_a_clean_exit(self):
        """What lets the next game start after the short cooldown: nothing was killed, and the record says so."""
        stopped = {"state": "ended", "stop": {"how": "stop"}, "exit": {"server": 0, "client": 0}}
        drove = {"state": "ended", "stop": {"how": None}, "exit": {"driver": 0}}
        for record, clean in (
                (stopped, True), (drove, True),
                ({**stopped, "close": {"how": "window"}}, True),
                ({**stopped, "close": {"how": "signal"}, "exit": {"client": 143}}, True),  # asked to end, and it did
                ({**stopped, "exit": {"client": 1}}, False),                               # it crashed
                ({**stopped, "exit": {"client": -9, "client_stopped": True}}, False),      # a tour's
                ({**stopped, "close": {"how": "killed"}, "exit": {"client": -9}}, False),
                ({**stopped, "stop": {"how": "killed"}}, False), ({**stopped, "stop": {"how": "exited"}}, False),
                ({**stopped, "state": "failed"}, False), ({**drove, "state": "cancelled"}, False),
                ({**drove, "exit": {"driver": 1}}, False), ({**drove, "exit": {}}, False), ({}, False)):
            with self.subTest(record=record):
                self.assertIs(runs.clean_exit(record), clean)

    def test_a_client_that_does_not_end_when_asked_is_killed_and_the_session_still_closes(self):
        os.environ.update(FAKE_OPEN_SECONDS="600", FAKE_DEAF="1")
        saved = runs.CLOSE_GRACE
        runs.CLOSE_GRACE = 1.0
        self.addCleanup(setattr, runs, "CLOSE_GRACE", saved)
        session = "20261124-100000-c105ee"
        self.write_commands(session, ["session close"], fixture=False)
        ctx, _, record = self.play(kind="open", session=session)
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual((record["close"]["how"], record["stop"]["how"]), ("killed", "stop"))

    # -- the client channel and the hidden desktop -----------------------------------------------------------------
    def fixture_instance(self, name: str = "fixture"):
        """An instance whose launch names the session's channel and folder to its client, as a fixture mod reads them."""
        self.make_instance(name)
        path = self.instance(name) / instances.RECEIPT
        receipt = json.loads(path.read_text(encoding="utf-8"))
        receipt["client"]["command"][3:3] = ["-Dfixture.channel={channel}", "-Dfixture.session={session}"]
        path.write_text(json.dumps(receipt), encoding="utf-8")
        os.environ["FAKE_FIXTURE"] = "1"

    def write_commands(self, session: str, lines: list[str], fixture: bool = True):
        """Appends ``lines`` to the session's commands file once its fixture is ready (or, with no fixture, once the
        session made the file)."""
        folder = self.root / "sessions" / session
        ready = folder / "channel" / "fixture-ready.json" if fixture else folder / "commands.txt"

        def write():
            deadline = time.monotonic() + 30
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            with (folder / "commands.txt").open("a", encoding="utf-8") as stream:
                for line in lines:
                    stream.write(line + "\n")
                    stream.flush()
                    time.sleep(0.2)
        threading.Thread(target=write, daemon=True).start()

    def test_a_line_read_while_it_is_written_waits_for_its_end(self):
        # lab.run reads the commands file as it grows: a line caught half written must not go out as two commands.
        self.fixture_instance()
        session = "20261201-110000-c0ffee"
        folder = self.root / "sessions" / session

        def write():
            deadline = time.monotonic() + 30
            while not (folder / "channel" / "fixture-ready.json").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            with (folder / "commands.txt").open("a", encoding="utf-8") as stream:
                stream.write("client sta")
                stream.flush()
                time.sleep(1.2)  # the session reads the half line on a pass in between
                stream.write("tus\nclient quit\n")
                stream.flush()
        threading.Thread(target=write, daemon=True).start()
        ctx, result, record = self.play(instance="fixture", kind="open", session=session)
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        requests = record["channel"]["requests"]
        self.assertEqual([(r["action"], r["state"]) for r in requests], [("status", "answered"), ("quit", "answered")])

    def test_answers_that_come_as_the_client_quits_are_kept(self):
        # The fixture answers "quit" and exits at once. With the session loop's pause stretched past that, the client
        # always answers and exits within one pass, which a loaded machine also does now and then: the record must
        # still have every answer.
        self.fixture_instance()
        session = "20261201-100000-c0ffee"
        self.write_commands(session, ["client status", "client quit"])
        real_sleep = time.sleep

        def slow_pass(seconds):
            real_sleep(1.5 if seconds == 0.5 else seconds)  # only the session loop's own pause

        with mock.patch.object(runs.time, "sleep", side_effect=slow_pass):
            ctx, result, record = self.play(instance="fixture", kind="open", session=session)
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        answered = [r["action"] for r in record["channel"]["requests"] if r["state"] == "answered"]
        self.assertEqual(answered, ["status", "quit"])

    def test_client_lines_of_the_commands_file_reach_the_fixture_through_the_channel(self):
        self.fixture_instance()
        session = "20261124-100000-c0ffee"
        self.write_commands(session, ["client status", 'client echo {"text": "hi"}', "say to the server",
                                      "client {broken", "client fail", "client quit"])
        ctx, result, record = self.play(instance="fixture", kind="open", session=session)
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        folder = Path(result["folder"])
        client = record["commands"]["client"]
        self.assertIn(f"-Dfixture.channel={folder / 'channel'}", client)  # {channel} filled when the game starts
        self.assertIn(f"-Dfixture.session={folder}", client)
        requests = record["channel"]["requests"]
        self.assertEqual(record["channel"]["folder"], str(folder / "channel"))
        answered = [r for r in requests if r["state"] == "answered"]
        seen = [(r.get("action"), r.get("state")) for r in requests]  # every request, should this fail again
        self.assertEqual([r["action"] for r in answered], ["status", "echo", "fail", "quit"], seen)
        self.assertEqual([r["ok"] for r in answered], [True, True, False, True])
        self.assertEqual(answered[2]["error"], "asked to fail")
        self.assertEqual(answered[1]["request"]["text"], "hi")
        echo = json.loads((folder / answered[1]["answer"]).read_text())
        self.assertEqual(echo["result"]["echo"]["action"], "echo")
        refused = [r for r in requests if r["state"] == "refused"]
        self.assertEqual(len(refused), 1)
        self.assertIn("not a JSON object", refused[0]["error"])
        self.assertIn("say to the server", (self.instance("fixture") / "server" / "commands.log").read_text())
        self.assertEqual(record["exit"]["client"], 0)  # the fixture's quit ended the session

    def test_lab_send_sends_one_request_to_a_running_session_and_waits_for_its_answer(self):
        session = "20261124-100000-5e0d00"
        folder = self.root / "sessions" / session
        (folder / "channel" / "responses").mkdir(parents=True)
        (folder / runs.SESSION).write_text(json.dumps({"state": "running"}), encoding="utf-8")
        stop = threading.Event()

        def fixture():
            inbox = folder / "channel" / "request.json"
            while not stop.is_set():
                if inbox.exists():
                    query = json.loads(inbox.read_text())
                    inbox.unlink()
                    (folder / "channel" / "responses" / f"{query['id']}.json").write_text(
                        json.dumps({"ok": True, "result": {"owner": "title", "asked": query}}))
                time.sleep(0.02)
        threading.Thread(target=fixture, daemon=True).start()
        self.addCleanup(stop.set)
        ctx = self.context("send")
        result = runs.send(ctx, session, "status", {"detail": 2}, timeout=10)
        self.assertTrue(result["ok"])
        self.assertEqual(result["answer"]["result"]["asked"]["detail"], 2)
        self.assertTrue(Path(result["file"]).is_file())
        (folder / runs.SESSION).write_text(json.dumps({"state": "ended"}), encoding="utf-8")
        with self.assertRaisesRegex(ParamError, "is ended, not running"):
            runs.send(ctx, session, "status")

    def test_lab_send_looks_again_after_its_touch(self):
        """The session gave up the card between the first look and the touch: the request is refused, not left."""
        session = "20261124-100000-5e0d01"
        folder = self.root / "sessions" / session
        (folder / "channel" / "responses").mkdir(parents=True)
        (folder / runs.SESSION).write_text(json.dumps({"state": "running"}), encoding="utf-8")
        whole = runs.touch

        def late(*args, **kwargs):
            (folder / runs.SESSION).write_text(json.dumps({"state": "running", "released": {
                "at": "now", "idle_s": 120.0, "for": ["another"]}}), encoding="utf-8")
            return whole(*args, **kwargs)
        self.addCleanup(setattr, runs, "touch", whole)
        runs.touch = late
        with self.assertRaisesRegex(ParamError, "gave up the graphics card"):
            runs.send(self.context("send"), session, "status", timeout=0.5)
        self.assertFalse((folder / "channel" / "request.json").exists())

    def ahead(self, folder: Path) -> float:
        """How many seconds from now the session counts as used."""
        return (folder / runs.TOUCHED).stat().st_mtime - time.time()

    def test_a_verb_never_shortens_the_time_of_a_request_that_runs(self):
        folder = self.root / "touches"
        folder.mkdir()
        with runs.in_use(folder, 600):
            runs.touch(folder)
            self.assertGreater(self.ahead(folder), 590)
        self.assertLess(self.ahead(folder), 1)  # its answer came: used now, and no longer ahead
        runs.touch(folder)
        self.assertLess(self.ahead(folder), 1)

    def test_two_requests_at_once_leave_the_session_in_use_whichever_ends_first(self):
        for number, (one, two) in enumerate(((600, 300), (300, 600), (600, 600))):
            for first in (0, 1):
                with self.subTest(timeouts=(one, two), ends_first=first):
                    folder = self.root / f"touches{number}{first}"
                    folder.mkdir()
                    requests = [runs.in_use(folder, one), runs.in_use(folder, two)]
                    for request in requests:
                        request.__enter__()
                    requests[first].__exit__(None, None, None)
                    self.assertGreater(self.ahead(folder), (one, two)[1 - first] - 10)  # the other still runs
                    requests[1 - first].__exit__(None, None, None)
                    self.assertLess(self.ahead(folder), max(one, two) + 1)

    def test_a_request_while_another_is_unread_waits_and_an_unanswered_one_times_out(self):
        folder = self.root / "channel"
        (folder / "responses").mkdir(parents=True)
        first = channels.post(folder, {"action": "status"})
        with self.assertRaisesRegex(channels.ChannelError, "still unread"):
            channels.post(folder, {"action": "status"})
        with self.assertRaisesRegex(channels.ChannelError, "stayed unread"):
            channels.send(folder, "status", timeout=0.3)
        relay = channels.Relay(folder, timeout=0.2)
        (folder / "request.json").unlink()
        relay.add("status")
        relay.pump()  # written
        time.sleep(0.3)
        ended = relay.pump()  # nobody read it: taken back, recorded, the channel free again
        self.assertEqual([r["state"] for r in ended], ["timed_out"])
        self.assertFalse((folder / "request.json").exists())
        self.assertNotEqual(ended[0]["id"], first["id"])
        self.assertEqual(channels.parse('capture {"name": "a.png"}'), {"name": "a.png", "action": "capture"})
        with self.assertRaisesRegex(channels.ChannelError, "names no action"):
            channels.parse('{"name": "a.png"}')

    @unittest.skipUnless(HIDDEN, "a hidden desktop needs sway, and the stand-in client's window libX11")
    def test_a_client_on_a_hidden_desktop_runs_there_and_the_desktop_never_has_the_input(self):
        self.fixture_instance("hidden")
        os.environ["FAKE_WINDOW"] = "1"
        session = "20261124-100000-d0d0d0"
        self.write_commands(session, ["client status", "client quit"])
        ctx, result, record = self.play(instance="hidden", kind="open", session=session, desktop="hidden",
                                        window="640x360")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        desktop = record["desktop"]
        self.assertTrue(desktop["name"].startswith("wb-session-"))
        self.assertTrue(desktop["never_input"])
        self.assertEqual(desktop["input_seen"], [])
        self.assertEqual((desktop["output"]["width"], desktop["output"]["height"]), (640, 360))  # the window's size
        self.assertEqual(record["inputs"]["desktop"], "hidden")
        self.assertEqual([r["action"] for r in record["channel"]["requests"]], ["status", "quit"])
        console = (Path(result["folder"]) / "client-console.log").read_text()
        self.assertIn("fixture ready", console)  # its pipe
        # the client was given the desktop's displays, not this process's, and its window was seen there
        self.assertIn(f"window on {desktop['displays']['wayland']} {desktop['displays']['x']}\n", console)
        self.assertNotEqual(desktop["displays"]["wayland"], os.environ.get("WAYLAND_DISPLAY"))
        self.assertNotEqual(desktop["displays"]["x"], os.environ.get("DISPLAY"))
        self.assertEqual([window["shell"] for window in desktop["windows"]], ["xwayland"])
        self.assertEqual(record["exit"]["client"], 0)
        self.assertFalse((desktops._folder(desktop["name"])).exists())  # the desktop ended with the session
        with self.assertRaisesRegex(ParamError, "none of hidden"):
            self.play(kind="open", desktop="elsewhere", label="other")

    @unittest.skipUnless(HIDDEN, "a hidden desktop needs sway, and the stand-in client's window libX11")
    def test_session_close_on_a_hidden_desktop_closes_the_window_once_the_requests_are_answered(self):
        self.fixture_instance("hidden")
        os.environ["FAKE_WINDOW"] = "closes"
        session = "20261124-100000-d0d0d2"
        self.write_commands(session, ["client status", "session close"])
        ctx, result, record = self.play(instance="hidden", kind="open", session=session, desktop="hidden",
                                        window="640x360")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["close"]["how"], "window")             # as a person closing the game would
        self.assertEqual([(r["action"], r["state"]) for r in record["channel"]["requests"]],
                         [("status", "answered")])                     # asked before the close, answered before it
        self.assertEqual(record["stop"]["how"], "stop")
        self.assertEqual([window["shell"] for window in record["desktop"]["windows"]], ["xwayland"])
        self.assertFalse((desktops._folder(record["desktop"]["name"])).exists())

    @unittest.skipUnless(desktops.available(), "a hidden desktop needs sway")
    def test_a_client_that_shows_no_window_on_its_hidden_desktop_is_a_finding(self):
        self.fixture_instance("hidden")
        session = "20261124-100000-d0d0d1"
        self.write_commands(session, ["client quit"])
        ctx, result, record = self.play(instance="hidden", kind="open", session=session, desktop="hidden")
        self.assertEqual(ctx.outcome, "finding")
        self.assertIn("no window of the client was seen on the hidden desktop", str(ctx.findings))
        self.assertEqual((record["desktop"]["windows"], record["desktop"]["never_input"]), ([], True))

    def test_a_machine_that_cannot_make_a_hidden_desktop_is_refused_before_the_session_starts(self):
        with mock.patch.object(desktops.shutil, "which", return_value=None):
            with self.assertRaisesRegex(EnvironmentProblem, "install sway.*nothing falls back"):
                self.play(kind="open", desktop="hidden", label="none")
        self.assertEqual(list((self.root / "sessions").glob("*")), [])

    # -- kinds that are evidence, and drivers -------------------------------------------------------------------
    def test_measure_plays_a_fresh_copy_of_the_launch_it_names(self):
        launch = self.root / "launch.json"
        launch.write_bytes((self.instance() / "launch.json").read_bytes())
        (self.instance() / "server" / "world").mkdir()  # the named instance's own world is not the copy's
        ctx, result, record = self.play(kind="measure", tour=str(self.tour), launch=str(launch))
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertNotEqual(Path(result["instance"]), self.instance())
        self.assertFalse((Path(result["instance"]) / "server" / "world").exists())
        other = self.root / "other.json"
        other.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ParamError, "not the .* measure names"):
            self.play(kind="measure", tour=str(self.tour), launch=str(other), label="other")
        with self.assertRaisesRegex(ParamError, "not evidence"):
            self.play(kind="measure", tour=str(self.tour), launch=str(launch), debug="client", label="debug")

    def test_a_fresh_world_is_removed_link_first_and_never_what_a_link_in_it_points_at(self):
        from wb.platform import make_link
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "kept.dat").write_bytes(b"not the world's")
        world = self.instance() / "server" / "world"
        (world / "region").mkdir(parents=True)
        (world / "region" / "r.0.0.mca").write_bytes(b"region")
        os.chmod(world / "region" / "r.0.0.mca", 0o444)  # a read-only file is removed too
        make_link(world / "shared", outside)
        ctx, _, record = self.play(kind="tour", tour=str(self.tour), fresh_world=True)
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertFalse(world.exists())
        self.assertEqual((outside / "kept.dat").read_bytes(), b"not the world's")
        self.assertEqual((record["world"]["choice"], record["world"]["from"]), ("fresh", "generated"))
        self.assertTrue(record["inputs"]["fresh_world"])

    def level(self, instance: Path) -> str | None:
        path = instance / "server" / "world" / "level.dat"
        return path.read_text() if path.is_file() else None

    def test_a_tours_settled_world_is_kept_and_a_measures_fresh_copy_starts_on_it(self):
        os.environ["FAKE_WORLD"] = "1"
        ctx, _, record = self.play(kind="tour", tour=str(self.tour))
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        world = record["world"]
        self.assertEqual((world["choice"], world["from"]), ("default", "generated"))
        self.assertEqual(world["kept"], worlds.label_of({"key": world["key"], "writer": world["writer"]}))
        self.assertEqual(self.level(self.instance()), "1")
        launch = self.root / "launch.json"
        launch.write_bytes((self.instance() / "launch.json").read_bytes())
        ctx, result, record = self.play(kind="measure", tour=str(self.tour), launch=str(launch), label="measure")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual((record["world"]["from"], record["world"]["label"]), ("restored", world["kept"]))
        self.assertEqual(self.level(Path(result["instance"])), "2")  # the copy's server loaded the kept world
        self.assertIsNone(record["world"]["kept"])  # a measure never keeps its world
        # the instance plays on its own world; the store keeps the latest settled one
        _, _, record = self.play(kind="tour", tour=str(self.tour), label="again")
        self.assertEqual((record["world"]["from"], self.level(self.instance())), ("instance", "2"))
        self.assertEqual(self.level(Path(self.play(kind="measure", tour=str(self.tour), launch=str(launch),
                                                   label="measure-2")[1]["instance"])), "3")
        _, _, record = self.play(kind="tour", tour=str(self.tour), fresh_world=True, label="fresh")
        self.assertEqual((record["world"]["from"], self.level(self.instance())), ("generated", "1"))
        with self.assertRaisesRegex(ParamError, "two worlds"):
            self.play(kind="tour", tour=str(self.tour), fresh_world=True, keep_world=True, label="both")

    def test_requests_from_several_senders_at_once_take_turns_and_never_replace_one_another(self):
        folder = self.root / "busy"
        (folder / "responses").mkdir(parents=True)
        stop, seen = threading.Event(), []

        def fixture():  # reads one request at a time, slowly, as a game's tick would
            inbox = folder / "request.json"
            while not stop.is_set():
                if inbox.exists():
                    query = json.loads(inbox.read_text())
                    time.sleep(0.03)
                    inbox.unlink()
                    seen.append(query["id"])
                    (folder / "responses" / f"{query['id']}.json").write_text(json.dumps({"ok": True, "result": query}))
                time.sleep(0.005)
        threading.Thread(target=fixture, daemon=True).start()
        self.addCleanup(stop.set)
        results, errors = {}, []

        def sender(n):
            try:
                results[n] = channels.send(folder, "echo", {"n": n}, timeout=20, poll=0.005)
            except channels.ChannelError as error:
                errors.append(str(error))
        relay = channels.Relay(folder, timeout=20)
        for n in range(3):
            relay.add(f'echo {{"n": {100 + n}}}')
        threads = [threading.Thread(target=sender, args=(n,)) for n in range(6)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 20
        while (relay.pending() or any(t.is_alive() for t in threads)) and time.monotonic() < deadline:
            relay.pump()
            time.sleep(0.005)
        self.assertEqual(errors, [])
        self.assertEqual({n: r["answer"]["result"]["n"] for n, r in results.items()}, {n: n for n in range(6)})
        relayed = [r["request"]["n"] for r in relay.records if r["state"] == "answered"]
        self.assertEqual(relayed, [100, 101, 102])  # in the order their lines came
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(len(seen), 9)  # every request read once: none was written over another

    def test_a_request_that_came_in_since_the_check_is_never_written_over(self):
        folder = self.root / "race"
        (folder / "responses").mkdir(parents=True)
        (folder / "request.json").write_text('{"id": "theirs", "action": "status"}')
        real = Path.exists
        with mock.patch.object(Path, "exists", lambda path: False if path.name == "request.json" else real(path)):
            with self.assertRaises(channels.Busy):
                channels.post(folder, {"action": "status"})
        self.assertEqual(json.loads((folder / "request.json").read_text())["id"], "theirs")
        self.assertEqual([p.name for p in folder.iterdir() if p.suffix == ".tmp"], [])

    def test_a_driver_gets_the_token_lease_instance_and_cache_under_the_configured_names(self):
        root = self.root / "project"
        root.mkdir()
        (root / "driver.py").write_text(
            "import json, os, sys\n"
            "json.dump({k: os.environ.get(k) for k in ('WB_TURN_TOKEN', 'OLD_TURN', 'WB_INSTANCE', 'WB_SESSION',"
            " 'CACHE_HERE', 'WB_RUNTIME_CACHE')} | {'cwd': os.getcwd()}"
            " | {'arg': sys.argv[1], 'id': sys.argv[2]},"
            " open(os.path.join(os.environ['WB_SESSION'], 'seen.json'), 'w'))\n",
            encoding="utf-8")
        self.lab["env"] = {"OLD_TURN": "token", "CACHE_HERE": "cache"}
        ctx, result, record = self.play(kind="driver", driver="probe", driver_root=str(root))
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        seen = json.loads((Path(result["folder"]) / "seen.json").read_text())
        self.assertEqual((seen["WB_TURN_TOKEN"], seen["OLD_TURN"]), ("a-token", "a-token"))
        self.assertEqual(seen["CACHE_HERE"], str(self.cache))  # and under any name [lab] env adds
        self.assertEqual(seen["WB_RUNTIME_CACHE"], str(self.cache))  # the cache always, as the instance
        self.assertEqual(Path(seen["cwd"]).resolve(), root.resolve())  # {root} is the project's tree
        self.assertEqual(seen["WB_INSTANCE"], str(self.instance() / "instance.json"))
        self.assertEqual(seen["arg"], seen["WB_INSTANCE"])
        self.assertEqual(seen["id"], record["id"])
        self.assertEqual(record["exit"]["driver"], 0)
        self.lab["trusted"] = []
        with self.assertRaisesRegex(ParamError, "not in \\[lab\\] trusted"):
            self.play(kind="driver", driver="probe", driver_root=str(root), label="untrusted")

    @unittest.skipUnless(HIDDEN, "a hidden desktop needs sway, and the stand-in client's window libX11")
    def test_a_driver_starts_its_client_on_the_sessions_hidden_desktop(self):
        root = self.root / "project"
        root.mkdir()
        # the "client": opens a window, says which displays it was given, then exits 3
        (root / "client.py").write_text(WINDOW_CLIENT, encoding="utf-8")
        # the driver: starts the client by the launcher the session names, as a MenuMod script would
        (root / "hidden.py").write_text(
            "import json, os, subprocess, sys\n"
            "desktop, launcher = sys.argv[1], sys.argv[2]\n"
            "done = subprocess.run([sys.executable, '-I', launcher, '--desktop', desktop, '--', sys.executable,"
            " os.path.join(os.path.dirname(__file__), 'client.py')], capture_output=True, text=True)\n"
            "json.dump({'desktop': desktop, 'env': os.environ.get('WB_DESKTOP'),"
            " 'launcher': os.environ.get('WB_DESKTOP_LAUNCHER') == launcher, 'out': done.stdout,"
            " 'code': done.returncode}, open(os.path.join(os.environ['WB_SESSION'], 'seen.json'), 'w'))\n",
            encoding="utf-8")
        with mock.patch.dict(os.environ, {"HYPRLAND_INSTANCE_SIGNATURE": "the-persons-own"}):
            ctx, result, record = self.play(kind="driver", driver="hidden", driver_root=str(root), desktop="hidden")
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        seen = json.loads((Path(result["folder"]) / "seen.json").read_text())
        self.assertTrue(seen["desktop"].startswith("wb-session-"))
        self.assertEqual((seen["env"], seen["launcher"]), (seen["desktop"], True))
        displays = record["desktop"]["displays"]
        # the client ran on the desktop's displays, with nothing of the person's session, and its console was relayed
        self.assertEqual(seen["out"].strip(), f"on {displays['wayland']} {displays['x']} None")
        self.assertEqual(seen["code"], 3)  # and its status is the launcher's
        self.assertEqual(record["desktop"]["name"], seen["desktop"])
        self.assertTrue(record["desktop"]["never_input"])
        self.assertEqual([window["shell"] for window in record["desktop"]["windows"]], ["xwayland"])
        self.assertEqual(record["inputs"]["desktop"], "hidden")
        # without desktop=hidden a driver gets no desktop
        ctx, result, record = self.play(kind="driver", driver="hidden", driver_root=str(root), label="plain")
        self.assertIsNone(record["desktop"])

    def refusal_driver(self, mode: str) -> Path:
        """A driver whose game is meant to refuse: ``refused`` prints its pass line and starts nothing, ``drawn``
        prints it and starts a client that opens a window on the session's desktop, ``silent`` prints nothing."""
        root = self.root / f"refusal-{mode}"
        root.mkdir()
        (root / "client.py").write_text(WINDOW_CLIENT, encoding="utf-8")
        (root / "refusal.py").write_text(
            "import os, subprocess, sys\n"
            "desktop, launcher = sys.argv[1], sys.argv[2]\n"
            f"mode = {mode!r}\n"
            "if mode == 'drawn':\n"
            "    subprocess.run([sys.executable, '-I', launcher, '--desktop', desktop, '--', sys.executable,"
            " os.path.join(os.path.dirname(__file__), 'client.py')], capture_output=True)\n"
            "print('the server stopped with exit code 78', flush=True)\n"
            "if mode != 'silent':\n"
            "    print('PROOF_RESULT stage=refusal PASS', flush=True)\n", encoding="utf-8")
        return root

    def test_a_driver_that_expects_a_refusal_is_refused_without_a_hidden_desktop(self):
        with self.assertRaisesRegex(ParamError, "only a hidden desktop shows.*give desktop=hidden"):
            self.play(kind="driver", driver="refusal", driver_root=str(self.refusal_driver("refused")))

    def test_what_settles_a_session_that_expects_a_refusal(self):
        from wb_lab.run import refusal_findings
        base = {"driver": "refusal", "pattern": "PASS", "line": "PROOF_RESULT PASS", "window": False}
        self.assertEqual(refusal_findings(base, "d"), [])
        self.assertEqual(refusal_findings({**base, "window": True}, "d"),
                         ["driver refusal expects the game to refuse, and a window of the client was seen on the "
                          "hidden desktop d"])
        self.assertEqual(refusal_findings({**base, "line": None}, "d"),
                         ["driver refusal expects the game to refuse, and its output has no line matching 'PASS'"])
        self.assertEqual(len(refusal_findings({**base, "window": True, "line": None}, "d")), 2)

    @unittest.skipUnless(HIDDEN, "a hidden desktop needs sway, and the stand-in client's window libX11")
    def test_no_window_and_the_drivers_refusal_line_settle_ok_and_a_window_settles_a_finding(self):
        ctx, result, record = self.play(kind="driver", driver="refusal", desktop="hidden",
                                        driver_root=str(self.refusal_driver("refused")))
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["refusal"], {"driver": "refusal", "pattern": r"RESULT stage=\S+ PASS",
                                             "line": "PROOF_RESULT stage=refusal PASS", "window": False})
        self.assertIn("the game refused as expected, with no window: PROOF_RESULT stage=refusal PASS",
                      ctx.summary_text)
        ctx, result, record = self.play(kind="driver", driver="refusal", desktop="hidden", label="drawn",
                                        driver_root=str(self.refusal_driver("drawn")))
        self.assertEqual(ctx.outcome, "finding")
        self.assertEqual(ctx.findings, [f"driver refusal expects the game to refuse, and a window of the client was "
                                        f"seen on the hidden desktop {record['desktop']['name']}"])
        self.assertTrue(record["refusal"]["window"])
        ctx, result, record = self.play(kind="driver", driver="refusal", desktop="hidden", label="silent",
                                        driver_root=str(self.refusal_driver("silent")))
        self.assertEqual(ctx.outcome, "finding")
        self.assertIn("its output has no line matching", ctx.findings[0])
        self.assertNotIn("no window of the client was seen", str(ctx.findings))  # no window is what it expects

    def server_driver(self, mode: str) -> Path:
        """A driver that starts only a dedicated server and passes by its own result line: ``passed`` prints that
        line and opens no window, ``drawn`` prints it and starts a client that opens a window on the session's
        desktop, ``silent`` prints nothing that passes."""
        root = self.root / f"server-{mode}"
        root.mkdir()
        (root / "client.py").write_text(WINDOW_CLIENT, encoding="utf-8")
        (root / "server.py").write_text(
            "import os, subprocess, sys\n"
            "desktop, launcher = sys.argv[1], sys.argv[2]\n"
            f"mode = {mode!r}\n"
            "if mode == 'drawn':\n"
            "    subprocess.run([sys.executable, '-I', launcher, '--desktop', desktop, '--', sys.executable,"
            " os.path.join(os.path.dirname(__file__), 'client.py')], capture_output=True)\n"
            "print('[server] Done (4.2s)!', flush=True)\n"
            "if mode != 'silent':\n"
            "    print('START_LOW_RESULT PASS chunks=0', flush=True)\n", encoding="utf-8")
        return root

    def test_a_server_only_driver_is_refused_without_a_hidden_desktop(self):
        with self.assertRaisesRegex(ParamError, "driver server starts only a server, which only a hidden desktop "
                                                "shows.*give desktop=hidden"):
            self.play(kind="driver", driver="server", driver_root=str(self.server_driver("passed")))

    def test_what_settles_a_server_only_driver(self):
        from wb_lab.run import EXPECTS, refusal_findings
        what = EXPECTS["server"]["what"]
        base = {"driver": "server", "pattern": "PASS", "line": "START_LOW_RESULT PASS", "window": False}
        self.assertEqual(refusal_findings(base, "d", what), [])
        self.assertEqual(refusal_findings({**base, "window": True}, "d", what),
                         ["driver server starts only a server, and a window of the client was seen on the hidden "
                          "desktop d"])
        self.assertEqual(refusal_findings({**base, "line": None}, "d", what),
                         ["driver server starts only a server, and its output has no line matching 'PASS'"])

    @unittest.skipUnless(HIDDEN, "a hidden desktop needs sway, and the stand-in client's window libX11")
    def test_no_window_and_the_server_drivers_pass_line_settle_ok_and_a_window_settles_a_finding(self):
        ctx, result, record = self.play(kind="driver", driver="server", desktop="hidden",
                                        driver_root=str(self.server_driver("passed")))
        self.assertEqual(ctx.outcome, "ok", ctx.findings)
        self.assertEqual(record["server_only"], {"driver": "server", "pattern": r"^START_LOW_RESULT PASS",
                                                 "line": "START_LOW_RESULT PASS chunks=0", "window": False})
        self.assertNotIn("refusal", record)
        self.assertIn("the server-only driver passed, with no window: START_LOW_RESULT PASS chunks=0",
                      ctx.summary_text)
        ctx, result, record = self.play(kind="driver", driver="server", desktop="hidden", label="drawn",
                                        driver_root=str(self.server_driver("drawn")))
        self.assertEqual(ctx.outcome, "finding")
        self.assertEqual(ctx.findings, [f"driver server starts only a server, and a window of the client was seen "
                                        f"on the hidden desktop {record['desktop']['name']}"])
        self.assertTrue(record["server_only"]["window"])
        ctx, result, record = self.play(kind="driver", driver="server", desktop="hidden", label="silent",
                                        driver_root=str(self.server_driver("silent")))
        self.assertEqual(ctx.outcome, "finding")
        self.assertEqual(len(ctx.findings), 1)
        self.assertIn("its output has no line matching '^START_LOW_RESULT PASS'", ctx.findings[0])

    @unittest.skipUnless(HIDDEN, "a hidden desktop needs sway, and the stand-in client's window libX11")
    def test_a_driver_session_cancelled_is_recorded_cancelled_with_no_window_finding(self):
        root = self.root / "project"
        root.mkdir()
        (root / "hidden.py").write_text("print('never run')\n", encoding="utf-8")
        for label, stop, session in (("interrupt", KeyboardInterrupt, "20261124-100000-c0c0c1"),
                                     ("cancel", runs.Cancelled, "20261124-100000-c0c0c2")):
            ctx = self.context(label)
            with self.subTest(stop=label), mock.patch.object(runs.processes, "run", side_effect=stop()):
                with self.assertRaises(stop):
                    runs.run(ctx, instance="game", kind="driver", driver="hidden", driver_root=str(root),
                             desktop="hidden", session=session)
                record = json.loads((self.root / "sessions" / session / runs.SESSION).read_text())
                self.assertEqual(record["state"], "cancelled")
                self.assertNotIn("no window of the client", str(ctx.findings))
                self.assertIsNone(record.get("failure"))

    # -- the debugger -------------------------------------------------------------------------------------------
    def test_debug_opens_jdwp_writes_the_attach_configuration_and_is_not_evidence(self):
        ctx, result, record = self.play(kind="tour", tour=str(self.tour), debug="client")
        self.assertFalse(record["evidence"])
        port = record["debug"]["ports"]["client"]
        self.assertIn(f"-agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=127.0.0.1:{port}",
                      record["commands"]["client"])
        attach = json.loads(Path(record["debug"]["attach"]).read_text())
        self.assertEqual(attach["configurations"][0]["request"], "attach")
        self.assertEqual(attach["configurations"][0]["port"], port)
        self.assertNotIn("-agentlib", " ".join(record["commands"]["server"]))

    # -- kept sessions ------------------------------------------------------------------------------------------
    def test_a_kept_session_is_a_retention_root(self):
        _, result, _ = self.play(kind="tour", tour=str(self.tour))
        kept = runs.keep(self.context("keep"), result["session"], "the reference capture")
        self.assertEqual(kept["roots"]["sessions"], [result["session"]])
        self.assertEqual(kept["roots"]["instances"], ["game"])
        self.assertEqual(kept["roots"]["templates"], ["kgame"])
        record = json.loads((Path(result["folder"]) / runs.SESSION).read_text())
        self.assertEqual(record["kept"]["reason"], "the reference capture")


JAVA = shutil.which("java")
JDB = shutil.which("jdb") or (str(Path(JAVA).with_name("jdb")) if JAVA else None)


@unittest.skipUnless(JAVA and JDB and Path(JDB).is_file(), "needs a JDK with java and jdb")
class Debugger(unittest.TestCase):
    """A breakpoint is hit through the port the attach configuration names."""

    def test_a_breakpoint_is_hit_from_the_attach_configuration(self):
        root = Path(tempfile.mkdtemp(prefix="wb-jdwp-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "Tick.java").write_text(
            "public class Tick {\n"
            "  static int tick(int n) { return n + 1; }\n"
            "  public static void main(String[] a) throws Exception {\n"
            "    for (int i = 0; i < 600; i++) { tick(i); Thread.sleep(100); }\n"
            "  }\n}\n", encoding="utf-8")
        subprocess.run([str(Path(JAVA).with_name("javac")), "-d", str(root), str(root / "Tick.java")], check=True,
                       capture_output=True)
        port = runs.free_port(runs.DEBUG_PORTS["client"])
        agent = f"-agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=127.0.0.1:{port}"
        game = subprocess.Popen([JAVA, agent, "-cp", str(root), "Tick"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        self.addCleanup(game.kill)
        game.stdout.readline()  # "Listening for transport dt_socket at address: <port>"
        attach = Path(root / "jdb.txt")
        attach.write_text(f"jdb -connect com.sun.jdi.SocketAttach:hostname=127.0.0.1,port={port}\n")
        argv = [JDB] + attach.read_text().split()[1:]  # the command lab.run writes beside attach/launch.json
        jdb = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True)
        self.addCleanup(jdb.kill)
        seen = []
        reader = threading.Thread(target=lambda: seen.extend(jdb.stdout), daemon=True)
        reader.start()
        for command, pause in (("stop in Tick.tick", 2), ("cont", 2), ("where", 1), ("exit", 0)):
            jdb.stdin.write(command + "\n")
            jdb.stdin.flush()
            time.sleep(pause)
        jdb.wait(timeout=30)
        reader.join(5)
        jdb = type("Done", (), {"stdout": "".join(seen)})
        self.assertIn("Breakpoint hit", jdb.stdout)
        self.assertIn("Tick.tick", jdb.stdout)


if __name__ == "__main__":
    unittest.main()
