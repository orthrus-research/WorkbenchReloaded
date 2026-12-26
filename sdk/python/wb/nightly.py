"""The two runs that keep a machine in order each night: retention (``wb gc --nightly``) and the backup
(``wb backup``), started by systemd timers from the release in service.

``wb setup --yes`` installs each as a timer and a oneshot service, ``wb setup --undo --yes`` removes them. They are
the user's own units (``systemctl --user``), which run while the user is logged in, or always once lingering is on
(``loginctl enable-linger``). ``wb gc --schedule`` prints the equivalent crontab lines, for a machine without systemd.
A timer that missed its time (the machine was off) runs at the next boot (``Persistent=true``)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Task:
    name: str          # the unit's name: wb-<name>.timer and wb-<name>.service
    at: str            # HH:MM, local time: off the hour, after the day's work, apart from each other
    args: tuple        # the wb verb and its arguments

    @property
    def timer(self) -> str:
        return f"wb-{self.name}.timer"

    @property
    def service(self) -> str:
        return f"wb-{self.name}.service"


TASKS = (Task("gc", "03:31", ("gc", "--nightly")),
         Task("backup", "04:07", ("backup",)))


def _wb(config) -> Path:
    from . import releases
    return releases.current(config) / "bin" / "wb"


def line(config, task: Task) -> str:
    """The crontab line equivalent to ``task``'s timer."""
    wb = _wb(config)
    hour, minute = task.at.split(":")
    return f"{int(minute)} {int(hour)} * * * {wb} {' '.join(task.args)}"


def units_folder(home: Path | None = None) -> Path:
    return Path(home or Path.home()) / ".config" / "systemd" / "user"


def units(config, task: Task) -> dict[str, str]:
    """The text of ``task``'s service and timer units."""
    service = "\n".join([
        "[Unit]",
        f"Description=Workbench nightly: wb {' '.join(task.args)}",
        "",
        "[Service]",
        "Type=oneshot",
        f"ExecStart={_wb(config)} {' '.join(task.args)}",
        "Nice=10",
        "IOSchedulingClass=idle",
        "",
    ])
    timer = "\n".join([
        "[Unit]",
        f"Description=Workbench nightly: wb {' '.join(task.args)} at {task.at}",
        "",
        "[Timer]",
        f"OnCalendar=*-*-* {task.at}:00",
        "Persistent=true",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
    return {task.service: service, task.timer: timer}


def installed(task: Task, home: Path | None = None) -> bool:
    """Whether ``task``'s timer is installed for this user."""
    return (units_folder(home) / task.timer).is_file()


def steps(config, home: Path | None = None) -> list[dict]:
    """The plan's lines for the nightly runs."""
    return [{"what": f"nightly: {task.name}",
             "action": "keep (installed)" if installed(task, home) else
             f"install the timer {task.timer}: wb {' '.join(task.args)} daily at {task.at}"} for task in TASKS]


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def install(config, say=print, home: Path | None = None) -> int:
    """Writes each run's units (an installed one is rewritten to the release's path) and enables its timer."""
    folder = units_folder(home)
    folder.mkdir(parents=True, exist_ok=True)
    for task in TASKS:
        for name, text in units(config, task).items():
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
    status = 0
    reload = _systemctl("daemon-reload")
    for task in TASKS:
        done = reload if reload.returncode != 0 else _systemctl("enable", "--now", task.timer)
        if done.returncode == 0:
            say(f"nightly: {task.timer} runs `wb {' '.join(task.args)}` daily at {task.at}")
        else:
            status = 1
            say(f"nightly: {task.timer} could not be enabled: {(done.stderr or done.stdout).strip()}")
    return status


def remove(say=print, home: Path | None = None):
    """Disables and removes the nightly runs setup installed."""
    folder = units_folder(home)
    for task in TASKS:
        if installed(task, home):
            _systemctl("disable", "--now", task.timer)
            for name in (task.timer, task.service):
                (folder / name).unlink(missing_ok=True)
            say(f"nightly: removed {task.timer}")
    _systemctl("daemon-reload")
