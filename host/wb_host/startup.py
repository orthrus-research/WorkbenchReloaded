"""Starting wb-host when the user logs in, on each platform (spec 12).

wb-host runs game clients that open GPU windows, so on a workstation it lives in the user's desktop session, never
as a system service. Each platform has its own way to start a program at login:

| platform | how                                                    |
|----------|--------------------------------------------------------|
| linux    | a systemd --user unit, wanted by graphical-session.target (DISPLAY / WAYLAND_DISPLAY come with it) |
| macos    | a launchd LaunchAgent in ~/Library/LaunchAgents, in the GUI session |

Every backend starts the checkout's own launcher (bin/wb), so nothing is installed and no global environment
variable is set. ``plan`` returns what would be written and run; ``apply`` does it.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

UNIT = "wb-host.service"
LABEL = "cc.orthrus.wb-host"


@dataclass
class Plan:
    platform: str
    files: dict[Path, str] = field(default_factory=dict)
    commands: list[list[str]] = field(default_factory=list)
    summary: str = ""

    def describe(self) -> str:
        lines = [self.summary]
        for path in self.files:
            lines.append(f"  write {path}")
        for command in self.commands:
            lines.append("  run   " + " ".join(command))
        return "\n".join(lines)


def _launcher(repo: Path) -> Path:
    return repo / "bin" / "wb"


def unit_file(home: Path | None = None) -> Path:
    return Path(home or Path.home()) / ".config" / "systemd" / "user" / UNIT


def _installed_file(deployment=None, home: Path | None = None) -> Path:
    """The host runner's installed unit: the deployment's (a server's is the system's wb-host@<instance>), else the
    user's wb-host.service."""
    return deployment.unit_file("wb-host") if deployment is not None else unit_file(home)


def installed(home: Path | None = None, deployment=None) -> bool:
    """Whether the host runner's unit is installed."""
    return _installed_file(deployment, home).is_file()


def exec_start(home: Path | None = None, deployment=None) -> str | None:
    """The command the installed unit starts, or None when there is no unit."""
    try:
        text = _installed_file(deployment, home).read_text(encoding="utf-8")
    except OSError:
        return None
    return next((line.split("=", 1)[1] for line in text.splitlines() if line.startswith("ExecStart=")), None)


def restart(deployment=None) -> str:
    """Restarts the installed unit; what happened, in words."""
    if not installed(deployment=deployment):
        return "no host runner unit is installed (wb host install --yes)"
    if deployment is not None:
        command = deployment.systemctl("restart", "wb-host")
    else:
        command = ["systemctl", "--user", "restart", UNIT]
    done = subprocess.run(command, capture_output=True, text=True)
    return "restarted" if done.returncode == 0 else f"could not restart it: {(done.stderr or done.stdout).strip()}"


def install_plan(repo: Path, platform: str, home: Path | None = None) -> Plan:
    home = Path(home or Path.home())
    launcher = _launcher(repo)
    if platform == "linux":
        unit = unit_file(home)
        text = "\n".join([
            "[Unit]",
            "Description=Workbench host runner (wb host serve)",
            "PartOf=graphical-session.target",
            "After=graphical-session.target",
            "",
            "[Service]",
            "Type=simple",
            f"WorkingDirectory={repo}",
            f"ExecStart={launcher} host serve",
            "Restart=on-failure",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=graphical-session.target",
            "",
        ])
        return Plan(platform, files={unit: text},
                    commands=[["systemctl", "--user", "daemon-reload"],
                              ["systemctl", "--user", "enable", "--now", UNIT]],
                    summary=f"Install the systemd user unit {UNIT}, started with the graphical session")
    if platform == "macos":
        plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        logs = home / "Library" / "Logs" / "wb-host.log"
        text = "\n".join([
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
            '<plist version="1.0">',
            "<dict>",
            f"  <key>Label</key><string>{LABEL}</string>",
            "  <key>ProgramArguments</key>",
            f"  <array><string>{escape(str(launcher))}</string><string>host</string><string>serve</string></array>",
            f"  <key>WorkingDirectory</key><string>{escape(str(repo))}</string>",
            "  <key>RunAtLoad</key><true/>",
            "  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>",
            "  <key>LimitLoadToSessionType</key><string>Aqua</string>",
            f"  <key>StandardOutPath</key><string>{escape(str(logs))}</string>",
            f"  <key>StandardErrorPath</key><string>{escape(str(logs))}</string>",
            "</dict>",
            "</plist>",
            "",
        ])
        uid = str(os.getuid()) if hasattr(os, "getuid") else "$UID"
        return Plan(platform, files={plist: text},
                    commands=[["launchctl", "bootstrap", f"gui/{uid}", str(plist)]],
                    summary=f"Install the LaunchAgent {LABEL}, started in the GUI session at login")
    raise ValueError(f"unknown platform {platform}")


def uninstall_plan(repo: Path, platform: str, home: Path | None = None) -> Plan:
    home = Path(home or Path.home())
    if platform == "linux":
        return Plan(platform, commands=[["systemctl", "--user", "disable", "--now", UNIT]],
                    summary=f"Disable and remove the systemd user unit {UNIT}",
                    files={unit_file(home): ""})
    if platform == "macos":
        plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        uid = str(os.getuid()) if hasattr(os, "getuid") else "$UID"
        return Plan(platform, commands=[["launchctl", "bootout", f"gui/{uid}", str(plist)]],
                    summary=f"Remove the LaunchAgent {LABEL}", files={plist: ""})
    raise ValueError(f"unknown platform {platform}")


def apply(plan: Plan, removing: bool = False) -> int:
    if not removing:
        for path, text in plan.files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
    code = 0
    for command in plan.commands:
        done = subprocess.run(command, capture_output=True, text=True)
        if done.stdout.strip() or done.stderr.strip():
            print((done.stdout + done.stderr).strip())
        code = code or done.returncode
    if removing:
        for path in plan.files:
            path.unlink(missing_ok=True)
    return code
