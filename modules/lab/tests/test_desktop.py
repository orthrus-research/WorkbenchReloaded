"""The hidden desktop (wb_lab.desktop): a process started on one is given the desktop's displays in place of the
person's and never beside them, an unknown desktop starts nothing, a killed process takes what it started with it,
the launcher relays the console and the exit status, and a machine without the compositor says what to install.
With the compositor installed, a real desktop has no input device and leaves nothing behind."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[0])]

from wb_lab import desktop as desktops  # noqa: E402

def runs(pid: int) -> bool:
    """Whether the process still runs: one that was killed and not yet reaped (its parent gone, a reaper slow) does
    not."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


THEIRS = {"WAYLAND_DISPLAY": "wayland-1", "DISPLAY": ":0", "XAUTHORITY": "/their/xauthority", "SWAYSOCK": "/their/sock",
          "HYPRLAND_INSTANCE_SIGNATURE": "theirs", "XDG_ACTIVATION_TOKEN": "a-token", "HOME": "/their/home"}


class Named(unittest.TestCase):
    """A desktop that is only its record: what a process started on it is given needs no compositor."""

    def setUp(self):
        self.runtime = Path(tempfile.mkdtemp(prefix="wb-desktop-"))
        self.addCleanup(shutil.rmtree, self.runtime, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)})
        patch.start()
        self.addCleanup(patch.stop)

    def desktop(self, name: str, x: str | None) -> str:
        folder = self.runtime / "wb-desktops" / name
        folder.mkdir(parents=True)
        (folder / "display.json").write_text(json.dumps({"wayland": "wayland-9", "x": x, "ipc": "/its/sock"}))
        return name

    def test_a_process_gets_the_desktops_displays_and_none_of_the_persons(self):
        env = desktops.environment(self.desktop("wb-session-a", ":7"), THEIRS)
        self.assertEqual((env["WAYLAND_DISPLAY"], env["DISPLAY"], env["SWAYSOCK"]), ("wayland-9", ":7", "/its/sock"))
        self.assertEqual(env["HOME"], "/their/home")
        for name in ("XAUTHORITY", "HYPRLAND_INSTANCE_SIGNATURE", "XDG_ACTIVATION_TOKEN"):
            self.assertNotIn(name, env)

    def test_a_display_the_desktop_lacks_is_removed_and_never_inherited(self):
        env = desktops.environment(self.desktop("wb-session-b", None), THEIRS)
        self.assertNotIn("DISPLAY", env)
        self.assertEqual(env["WAYLAND_DISPLAY"], "wayland-9")

    def test_an_unknown_desktop_starts_nothing(self):
        for name in ("wb-session-none", "../wb-session-a", "", ".hidden"):
            with self.assertRaises(OSError, msg=name):
                desktops.start_on(name, [sys.executable, "-c", "print('ran')"], cwd=self.runtime, env=THEIRS)
        (self.runtime / "wb-desktops" / "wb-session-c").mkdir(parents=True)
        (self.runtime / "wb-desktops" / "wb-session-c" / "display.json").write_text("{}")  # it names no display
        with self.assertRaisesRegex(OSError, "names no display"):
            desktops.environment("wb-session-c", THEIRS)

    def test_killing_a_process_ends_what_it_started(self):
        process = desktops.start_on(self.desktop("wb-session-d", None), ["sh", "-c", "sleep 300 & echo $!; wait"],
                                    cwd=self.runtime, env=dict(os.environ))
        child = int(process.stdout.readline())
        self.assertIsNone(process.poll())
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(0.2)
        process.kill()
        process.wait(10)
        process.close()
        deadline = time.monotonic() + 10
        while runs(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(runs(child))

    def test_the_launcher_relays_the_console_and_the_exit_status(self):
        name = self.desktop("wb-session-e", None)
        env = {**os.environ, **THEIRS, "XDG_RUNTIME_DIR": str(self.runtime), "WB_DESKTOP": name}
        done = subprocess.run([sys.executable, "-I", desktops.__file__, "--cwd", str(self.runtime), "--", "sh", "-c",
                               'echo "on $WAYLAND_DISPLAY ${DISPLAY-no X} in $PWD"; exit 3'],
                              capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((done.stdout.strip(), done.returncode), (f"on wayland-9 no X in {self.runtime}", 3))
        done = subprocess.run([sys.executable, "-I", desktops.__file__, "--desktop", "wb-session-none", "--", "true"],
                              capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 127)
        self.assertIn("could not be started on desktop wb-session-none", done.stderr)

    def test_a_machine_without_the_compositor_says_what_to_install(self):
        with mock.patch.object(desktops.shutil, "which", return_value=None):
            self.assertIn("install sway", desktops.unavailable())
            self.assertFalse(desktops.available())
            with self.assertRaisesRegex(OSError, "install sway"):
                desktops.HiddenDesktop()


@unittest.skipUnless(desktops.available(), "a hidden desktop needs sway")
class Made(unittest.TestCase):
    def test_a_desktop_has_displays_of_its_own_no_input_device_and_leaves_nothing_behind(self):
        with desktops.HiddenDesktop(prefix="wb-test", size=(800, 600)) as first:
            with desktops.HiddenDesktop(prefix="wb-test") as second:
                one, two = first.record(), second.record()
                self.assertNotEqual(one["displays"]["wayland"], two["displays"]["wayland"])
                self.assertEqual((two["output"]["width"], two["output"]["height"]), desktops.SIZE)
            self.assertEqual((one["output"]["width"], one["output"]["height"]), (800, 600))
            self.assertNotIn(one["displays"]["wayland"], (os.environ.get("WAYLAND_DISPLAY"), None))
            process = first.start(["sh", "-c", "echo $WAYLAND_DISPLAY; sleep 300"], cwd=tempfile.gettempdir(),
                                  env=dict(os.environ))
            self.assertEqual(process.stdout.readline().strip(), one["displays"]["wayland"])
            first.observe()
            self.assertEqual((first.never_input, first.input_seen, first.windows()), (True, [], []))
            folder, compositor = desktops._folder(first.name), first._process.pid
        self.assertIsNotNone(process.poll())  # what the desktop started ended with it
        self.assertFalse(folder.exists())
        self.assertFalse(runs(compositor))
        self.assertTrue(first.record()["never_input"])
        with self.assertRaisesRegex(OSError, "no hidden desktop"):
            desktops.environment(first.name, {})

    def test_a_desktop_is_handed_over_with_its_x_server_running(self):
        """The compositor starts its X server for the first program that connects, and never looks for a window opened
        before it became the display's window manager. The desktop is therefore that first program, and no other is
        given the display before the compositor manages it."""
        with desktops.HiddenDesktop(prefix="wb-test") as desktop:
            servers = []
            for folder in Path("/proc").iterdir():
                try:
                    words = (folder / "cmdline").read_bytes().split(b"\0") if folder.name.isdigit() else []
                except OSError:  # it ended meanwhile
                    continue
                if desktop.record()["displays"]["x"].encode() in words and words[0].endswith(b"Xwayland"):
                    servers.append(folder.name)
            self.assertEqual(len(servers), 1)


if __name__ == "__main__":
    unittest.main()
