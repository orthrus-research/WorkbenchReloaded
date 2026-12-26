"""A hidden desktop for a session's client: a display of its own that no screen shows and that has no keyboard or
mouse, so a session never takes the person's focus or input (lab.run ``desktop=hidden``).

The desktop is a compositor started for the session on its headless backend (sway): it has one output, which no
monitor shows, and no input device, while the GPU draws the game as it would on the person's own display. A window
keeps the size it asks for. A process started on the desktop is given the desktop's displays in place of the
person's, never beside them: when the desktop has no X display the variable is removed, so nothing falls back to the
person's desktop, and a desktop that cannot be made refuses the session. The process leads a session of its own, so
killing it kills everything it started, and its console comes back on a pipe, as ``subprocess.Popen``'s does. The
desktop notes every window opened on it as it opens, with the process that opened it, the session that process
belongs to and the shell it came through (``windows``), and asks the compositor for its input devices each time it is
asked (``observe``), so a session can record that the game drew there and that the desktop never had the input.

A driver session (lab.run ``kind=driver desktop=hidden``) makes the desktop and gives the driver its name in
``WB_DESKTOP`` and this file's path in ``WB_DESKTOP_LAUNCHER``; the driver starts the client it runs there, either
with this file as a program, which needs nothing but the standard library::

    python -I $WB_DESKTOP_LAUNCHER --desktop $WB_DESKTOP [--cwd DIR] -- <client command line>

(the client's console comes back on its standard output and its exit status is the launcher's; a killed launcher
kills the client), or, from Python with this file's folder's parent on ``sys.path``,
``wb_lab.desktop.start_on(name, args, cwd=..., env=...)``. Only a trusted project's driver runs, and the desktop
lives as long as the session.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

COMPOSITOR = "sway"
MISSING = (f"a hidden desktop needs {COMPOSITOR} (a compositor that runs with no screen), which is not on PATH: "
           f"install {COMPOSITOR}")
SIZE = (1920, 1080)
READY = 20.0  # seconds a compositor gets to say where its displays are
# The person's own session, as a process inherits it: none of these may reach a process on the hidden desktop.
THEIRS = ("WAYLAND_DISPLAY", "WAYLAND_SOCKET", "DISPLAY", "XAUTHORITY", "SWAYSOCK", "I3SOCK",
          "HYPRLAND_INSTANCE_SIGNATURE", "HYPRLAND_CMD", "NIRI_SOCKET", "DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN")
MAGIC = b"i3-ipc"
RUN_COMMAND, SUBSCRIBE, GET_OUTPUTS, GET_TREE, GET_VERSION, GET_INPUTS, GET_SEATS = 0, 2, 3, 4, 7, 100, 101
PR_SET_PDEATHSIG = 1

try:
    _PRCTL = ctypes.CDLL(None).prctl
except (OSError, AttributeError):
    _PRCTL = None


def unavailable() -> str | None:
    """Why this machine cannot make a hidden desktop, with what to do about it; None when it can."""
    if shutil.which(COMPOSITOR) is None:
        return MISSING
    try:
        _runtime()
    except OSError as error:
        return f"a hidden desktop needs the user's runtime folder: {error}"
    return None


def available() -> bool:
    return unavailable() is None


def _die_with_parent():  # runs in the child between fork and exec
    if _PRCTL is not None:
        _PRCTL(PR_SET_PDEATHSIG, signal.SIGKILL)


def _folder(name: str) -> Path:
    """Where the desktop named ``name`` says how to reach it: a folder of the user's runtime folder."""
    if not name or name != Path(name).name or name.startswith("."):
        raise OSError(f"{name!r} is not a desktop's name")
    return _runtime() / "wb-desktops" / name


def _runtime() -> Path:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if not runtime.is_dir():
        raise OSError(f"XDG_RUNTIME_DIR is not set and there is no {runtime}, so a compositor has nowhere to put "
                      "its displays (log in, or loginctl enable-linger)")
    return runtime


def _exactly(connection: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise OSError("the compositor closed its connection")
        data += chunk
    return data


def _answer(connection: socket.socket) -> tuple[int, object]:
    head = _exactly(connection, len(MAGIC) + 8)
    size, kind = struct.unpack("=II", head[len(MAGIC):])
    return kind, json.loads(_exactly(connection, size) or b"null")


def _connect(path: str, kind: int, payload: bytes = b"") -> tuple[socket.socket, object]:
    """A connection to the compositor (the i3 IPC protocol sway speaks) with one request sent and its answer read."""
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(5)
        connection.connect(path)
        connection.sendall(MAGIC + struct.pack("=II", len(payload), kind) + payload)
        return connection, _answer(connection)[1]
    except BaseException:
        connection.close()
        raise


def _ask(path: str, kind: int) -> list | dict:
    """One request to the compositor and its answer."""
    connection, answer = _connect(path, kind)
    connection.close()
    if not isinstance(answer, (list, dict)):
        raise OSError("the compositor answered with nothing")
    return answer


def _records(answer: list | dict) -> list[dict]:
    return [item for item in answer if isinstance(item, dict)] if isinstance(answer, list) else []


def _x_ready(display: str, seconds: float) -> socket.socket:
    """A connection to the X display ``display``, made once the compositor manages its windows. The compositor starts
    its X server when the first program connects and becomes the display's window manager a moment later. It never
    looks for a window that was opened before that, and may leave one opened while it sets itself up unread until
    something else happens on the display, so either could stay unseen for as long as it was open. This is therefore
    the first program: it waits for the compositor to take the display's windows over, then asks to resize a window it
    never shows, again until the compositor answers, which it does only once it is set up. The connection is to be
    kept: with none left the X server ends, and the next program would start it anew."""
    deadline = time.monotonic() + seconds
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    def packet() -> bytes:
        head = _exactly(connection, 32)
        if head[0] == 0:
            raise OSError(f"the X display {display} refused a request (error {head[1]})")
        return head + (_exactly(connection, 4 * struct.unpack_from("=I", head, 4)[0]) if head[0] == 1 else b"")

    try:
        connection.settimeout(seconds)
        connection.connect(f"/tmp/.X11-unix/X{display.lstrip(':').split('.')[0]}")
        connection.sendall(struct.pack("=BxHHHHxx", ord("l" if sys.byteorder == "little" else "B"), 11, 0, 0, 0))
        accepted, size = struct.unpack("=B5xH", _exactly(connection, 8))
        setup = _exactly(connection, 4 * size)
        if accepted != 1:
            raise OSError(f"the X display {display} refused a connection")
        window, vendor, formats = struct.unpack_from("=4xI8xH3xB", setup)
        root = struct.unpack_from("=I", setup, 32 + (vendor + 3) // 4 * 4 + 8 * formats)[0]
        while True:  # until a client (the compositor) has SubstructureRedirect on the root window
            connection.sendall(struct.pack("=BxHI", 3, 2, root))  # GetWindowAttributes
            if struct.unpack_from("=I", packet(), 32)[0] & 0x100000:
                break
            if time.monotonic() > deadline:
                raise OSError(f"{COMPOSITOR} did not take over the X display {display} within {seconds:.0f} s")
            time.sleep(0.01)
        connection.sendall(struct.pack("=BBHIIhhHHHHIII", 1, 0, 9, window, root, 0, 0, 1, 1, 0, 1, 0, 0x800, 0x20000))
        while True:  # CreateWindow above asked for StructureNotify; ConfigureWindow until a ConfigureNotify
            connection.sendall(struct.pack("=BxHIHxxI", 12, 4, window, 4, 2))
            if select.select([connection], [], [], 0.05)[0] and packet()[0] & 0x7F == 22:
                break
            if time.monotonic() > deadline:
                raise OSError(f"{COMPOSITOR} did not manage the X display {display} within {seconds:.0f} s")
        connection.sendall(struct.pack("=BxHI", 4, 2, window))  # DestroyWindow
        return connection
    except BaseException:
        connection.close()
        raise


def _session_of(pid: int) -> int | None:
    try:
        return os.getsid(pid)
    except OSError:
        return None


def displays(name: str) -> dict:
    """How to reach the desktop named ``name``: its Wayland display, its X display (None when it has none) and its
    compositor's socket."""
    try:
        found = json.loads((_folder(name) / "display.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise OSError(f"there is no hidden desktop {name} here ({error})") from None
    if not found.get("wayland"):
        raise OSError(f"the hidden desktop {name} names no display")
    return found


def environment(name: str, env: dict) -> dict:
    """``env`` for a process on the desktop named ``name``: the desktop's displays in place of the person's. Every
    variable that names the person's session is removed first, so a display the desktop lacks is absent, never
    inherited."""
    found = displays(name)
    out = {str(k): str(v) for k, v in env.items() if k not in THEIRS}
    out.update(WAYLAND_DISPLAY=found["wayland"], SWAYSOCK=found["ipc"], XDG_SESSION_TYPE="wayland",
               XDG_CURRENT_DESKTOP=COMPOSITOR)
    if found.get("x"):
        out["DISPLAY"] = found["x"]
    return out


class DesktopProcess(subprocess.Popen):
    """A process on a hidden desktop: a ``subprocess.Popen`` whose ``kill`` ends everything the process started
    (its session), and which ``close`` lets go of."""

    def kill(self):
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except OSError:
            if self.returncode is None:
                super().kill()

    def close(self):
        if self.stdout and not self.stdout.closed:
            self.stdout.close()


def start_on(desktop: str, args: list, *, cwd, env: dict) -> DesktopProcess:
    """Starts ``args`` on the desktop named ``desktop`` (one a session made), in a session of its own that ``kill``
    ends whole, with its console on a pipe. It is killed when the thread that started it ends, so with this process."""
    return DesktopProcess([str(a) for a in args], cwd=str(cwd), env=environment(desktop, env),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace", start_new_session=True, preexec_fn=_die_with_parent)


class HiddenDesktop:
    """``with HiddenDesktop() as desktop: desktop.start(args, cwd=..., env=...)``. ``size`` is the output's, in
    pixels: the screen a full-screen client would fill."""

    def __init__(self, prefix: str = "wb-session", size: tuple[int, int] | None = None):
        if not available():
            raise OSError(MISSING)
        self.name = f"{prefix}-{uuid.uuid4().hex[:12]}"
        self.size = tuple(size or SIZE)
        self.processes: list[DesktopProcess] = []
        self.input_seen: list[str] = []
        self.input_unknown = False
        self.output: dict = {}
        self.compositor = COMPOSITOR
        self._windows: dict[int, dict] = {}
        self._found: dict = {}
        self._process: subprocess.Popen | None = None
        self._events: socket.socket | None = None
        self._x: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()

    # -- making it ------------------------------------------------------------------------------------------------
    def __enter__(self) -> HiddenDesktop:
        folder = _folder(self.name)
        folder.parent.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700)
        try:
            self._start(folder)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _start(self, folder: Path):
        ready = folder / "ready"
        (folder / "ready.sh").write_text(
            'printf "%s\\n%s\\n%s\\n" "$WAYLAND_DISPLAY" "$DISPLAY" "$SWAYSOCK" > "$1.part" && mv "$1.part" "$1"\n',
            encoding="utf-8")
        width, height = self.size
        (folder / "config").write_text("\n".join([
            "xwayland enable",
            "swaybg_command -",
            "swaynag_command -",
            f"output HEADLESS-1 resolution {int(width)}x{int(height)}",
            "default_border none",
            "default_floating_border none",
            "focus_on_window_activation none",
            "floating_maximum_size -1 x -1",
            "for_window [all] floating enable",  # a window keeps the size it asks for
            f"exec sh {shlex.quote(str(folder / 'ready.sh'))} {shlex.quote(str(ready))}",
            ""]), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in THEIRS}
        env.update(WLR_BACKENDS="headless", WLR_LIBINPUT_NO_DEVICES="1")  # no screen, and no input device
        with open(folder / "log", "wb") as log:
            self._process = subprocess.Popen([COMPOSITOR, "--unsupported-gpu", "-c", str(folder / "config")],
                                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                                             start_new_session=True, preexec_fn=_die_with_parent)
        deadline = time.monotonic() + READY
        while not ready.is_file():
            if self._process.poll() is not None or time.monotonic() > deadline:
                said = (folder / "log").read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
                how = f"exited {self._process.returncode}" if self._process.poll() is not None else \
                    f"did not start within {READY:.0f} s"
                raise OSError(f"{COMPOSITOR} {how}: {' | '.join(said) or 'it said nothing'}")
            time.sleep(0.05)
        wayland, x, ipc = (ready.read_text(encoding="utf-8").split("\n") + ["", "", ""])[:3]
        if not (wayland and ipc):
            raise OSError(f"{COMPOSITOR} named no display")
        self._found = {"wayland": wayland, "x": x or None, "ipc": ipc, "pid": self._process.pid}
        if x:
            self._x = _x_ready(x, READY)
        part = folder / "display.json.part"
        part.write_text(json.dumps(self._found), encoding="utf-8")
        part.replace(folder / "display.json")
        version = _ask(ipc, GET_VERSION)
        if isinstance(version, dict):
            self.compositor = f"{COMPOSITOR} {version.get('human_readable') or ''}".strip()
        for output in _records(_ask(ipc, GET_OUTPUTS)):
            mode = output.get("current_mode") or {}
            self.output = {"name": output.get("name"), "width": mode.get("width"), "height": mode.get("height"),
                           "refresh_hz": round((mode.get("refresh") or 0) / 1000, 3)}
        events, _ = _connect(ipc, SUBSCRIBE, b'["window"]')
        events.settimeout(None)
        self._events = events
        self._reader = threading.Thread(target=self._read, name="hidden-desktop", daemon=True)
        self._reader.start()
        self.observe()

    def _read(self):
        """Every window the compositor reports, as it is opened: none is missed between two ``observe``s."""
        events = self._events
        try:
            while events is not None:
                _, event = _answer(events)
                if isinstance(event, dict) and isinstance(event.get("container"), dict):
                    self._note(event["container"])
        except (OSError, ValueError):
            return  # the desktop was closed

    def _note(self, node: dict):
        pid = node.get("pid")
        if not pid:
            return
        named = node.get("app_id") or (node.get("window_properties") or {}).get("class") or node.get("name")
        with self._lock:
            window = self._windows.setdefault(int(pid), {"pid": int(pid), "session": _session_of(int(pid)),
                                                         "shell": None, "names": []})
            if named and str(named) not in window["names"]:
                window["names"].append(str(named))
            if node.get("shell"):
                window["shell"] = str(node["shell"])

    # -- what it saw ----------------------------------------------------------------------------------------------
    def observe(self):
        """Asks the compositor for its input devices and its windows now. A desktop that cannot be asked is noted
        as unknown, not as without input."""
        if not self._found:
            return
        try:
            devices = [str(device.get("identifier") or device.get("name") or "device")
                       for device in _records(_ask(self._found["ipc"], GET_INPUTS))]
            devices += [f"seat {seat.get('name')}" for seat in _records(_ask(self._found["ipc"], GET_SEATS))
                        if seat.get("capabilities")]
            tree = _ask(self._found["ipc"], GET_TREE)
        except (OSError, ValueError):
            self.input_unknown = True
            return
        if not isinstance(tree, dict):
            self.input_unknown = True
            return
        for device in devices:
            if device not in self.input_seen:
                self.input_seen.append(device)
        stack = [tree]
        while stack:
            node = stack.pop()
            self._note(node)
            stack += list(node.get("nodes") or []) + list(node.get("floating_nodes") or [])

    @property
    def never_input(self) -> bool:
        return not self.input_seen and not self.input_unknown

    def windows(self, pid: int | None = None) -> list[dict]:
        """The windows seen on this desktop, each with its process, that process's session, its shell (xdg_shell,
        or xwayland for an X window) and what it called itself; with ``pid``, those of that process and of what it
        started (its session)."""
        with self._lock:
            return [{**window, "names": list(window["names"])} for window in self._windows.values()
                    if pid is None or pid in (window["pid"], window["session"])]

    def record(self) -> dict:
        return {"name": self.name, "never_input": self.never_input, "input_seen": list(self.input_seen),
                **({"input_unknown": True} if self.input_unknown else {}),
                "windows": self.windows(), "compositor": self.compositor, "output": dict(self.output),
                "displays": {"wayland": self._found.get("wayland"), "x": self._found.get("x")}}

    def close_windows(self) -> int | None:
        """Asks every window on this desktop to close, as a person closing it would: the compositor sends each its
        close request, and the program ends itself. The number of windows asked; None when the compositor could not
        be asked."""
        if not self._found:
            return None
        try:
            tree = _ask(self._found["ipc"], GET_TREE)
            found, stack = [], [tree] if isinstance(tree, dict) else []
            while stack:
                node = stack.pop()
                if node.get("pid") and node.get("id") is not None:
                    found.append(int(node["id"]))
                stack += list(node.get("nodes") or []) + list(node.get("floating_nodes") or [])
            if found:
                command = "; ".join(f"[con_id={one}] kill" for one in found)
                _connect(self._found["ipc"], RUN_COMMAND, command.encode())[0].close()
        except (OSError, ValueError):
            return None
        return len(found)

    # -- using it -------------------------------------------------------------------------------------------------
    def environment(self, env: dict) -> dict:
        return environment(self.name, env)

    def start(self, args: list, *, cwd, env: dict) -> DesktopProcess:
        """Starts ``args`` on this desktop, in a session of its own, with its console on a pipe."""
        process = start_on(self.name, args, cwd=cwd, env=env)
        self.processes.append(process)
        return process

    def __exit__(self, *exc):
        if self._found and self._process is not None and self._process.poll() is None:
            self.observe()
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    pass
            process.close()
        if self._process is not None:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(5)
                except subprocess.TimeoutExpired:
                    pass
            try:
                os.killpg(self._process.pid, signal.SIGKILL)  # its X server, and itself when it did not stop
            except OSError:
                pass
            self._process.wait()
            self._process = None
        if self._x is not None:
            self._x.close()
            self._x = None
        if self._events is not None:
            try:
                self._events.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._events.close()
            self._events = None
        if self._reader is not None:
            self._reader.join(5)
            self._reader = None
        try:
            shutil.rmtree(_folder(self.name), ignore_errors=True)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    """The launcher a driver runs: ``desktop.py --desktop NAME [--cwd DIR] -- COMMAND...`` starts the command on the
    hidden desktop NAME, writes its console to standard output as it comes, and exits with its status."""
    parser = argparse.ArgumentParser(prog="desktop.py", description=main.__doc__)
    parser.add_argument("--desktop", default=os.environ.get("WB_DESKTOP", ""),
                        help="the hidden desktop's name (default: WB_DESKTOP)")
    parser.add_argument("--cwd", default=os.getcwd(), help="the command's working folder")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not args.desktop or not command:
        parser.error("give --desktop NAME (or WB_DESKTOP) and a command after --")
    try:
        process = start_on(args.desktop, command, cwd=args.cwd, env=dict(os.environ))
    except OSError as error:
        print(f"desktop.py: {command[0]} could not be started on desktop {args.desktop}: {error}", file=sys.stderr)
        return 127
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a stopped launcher still takes the client with it
    try:
        for line in process.stdout or ():
            sys.stdout.write(line)
            sys.stdout.flush()
        return process.wait()
    except KeyboardInterrupt:
        return 130
    finally:
        process.kill()  # a launcher that ends, however it ends, takes the client with it
        process.close()


if __name__ == "__main__":
    sys.exit(main())
