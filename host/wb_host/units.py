"""A server's units: Workbench as system services on a shared or headless Linux machine (wb.deployment, kind server).

A workstation starts wb-host in the user's desktop session (wb_host.startup). A server has no one logged in, so each
part is a system unit of the instance, named ``<part>@<instance>.service`` (a unit of its own per instance, not a
template, so every path in it is written out):

| unit                       | runs                                              | as                                 |
|----------------------------|---------------------------------------------------|------------------------------------|
| wb-core@<instance>         | ``wb up --foreground``: the container, supervised | wb (group docker; Podman: wb's own) |
| wb-display@<instance>      | a headless X server on display :<n>               | wb-host                            |
| wb-host@<instance>         | ``wb host serve`` on that display                 | wb-host (video, render, wb-gpu)    |

The display is Xorg on the GPU (``headless = "xorg"``: a virtual screen with no monitor, the GPU doing the GL), or
Xvfb (``headless = "xvfb"``: software GL, for sessions that measure nothing on the GPU). The GPU lease is one folder
for every GPU user of the machine, /var/lib/wb-gpu, the wb-gpu group's (setgid, so each lane and the lock are the
group's). sysusers.d makes the users and groups, tmpfiles.d the shared folders.

``server_plan`` returns what would be written and run; installing it is root's (``sudo wb host install --yes``).
The units pass ``systemd-analyze verify``; they have not yet been installed and run on a machine, so ``wb host
install --yes`` refuses them, as it does a headless display, unless ``[core.deployment] untested = true``
(wb.deployment.UNTESTED).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .startup import Plan

SYSTEMD = Path("/etc/systemd/system")
SYSUSERS = Path("/etc/sysusers.d/wb.conf")
TMPFILES = Path("/etc/tmpfiles.d/wb.conf")
HEADLESS = ("xorg", "xvfb")


@dataclass(frozen=True)
class Server:
    """What a server's units are written from."""
    instance: str
    config: Path          # the instance's config folder (/etc/wb)
    release: Path         # <releases>/current: the units start the release in service through its link
    display: int = 90     # the headless X display's number
    headless: str = "xorg"
    engine: str = "docker"
    gpu_folder: Path = Path("/var/lib/wb-gpu")

    @property
    def wb(self) -> Path:
        return self.release / "bin" / "wb"

    @property
    def xorg_conf(self) -> Path:
        return self.config / f"xorg-{self.instance}.conf"


def _environment(server: Server, *extra: str) -> list[str]:
    return [f"Environment=WB_CONFIG={server.config}", "Environment=WB_KIND=server",
            f"Environment=WB_INSTANCE={server.instance}", f"Environment=WB_ENGINE={server.engine}", *extra]


def core_unit(server: Server) -> str:
    engine_unit = "podman.socket" if server.engine == "podman" else "docker.service"
    return "\n".join([
        "[Unit]",
        f"Description=Workbench core ({server.instance})",
        "Wants=network-online.target",
        f"After=network-online.target {engine_unit}",
        f"Requires={engine_unit}" if server.engine == "docker" else f"Wants={engine_unit}",
        "",
        "[Service]",
        "Type=exec",
        "User=wb",
        "Group=wb",
        *(["SupplementaryGroups=docker"] if server.engine == "docker" else []),
        *_environment(server),
        # The token, the compose file and the deploy records: kept across reboots, the wb group's clients read them.
        f"StateDirectory=wb-{server.instance}",
        "StateDirectoryMode=0750",
        "UMask=0027",
        f"ExecStart={server.wb} up --foreground",
        f"ExecStop={server.wb} down",
        "Restart=on-failure",
        "RestartSec=10",
        "TimeoutStopSec=150",  # the compose file gives the container two minutes to stop
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])


def xorg_conf(server: Server) -> str:
    """Xorg on the GPU with no monitor: a virtual screen the size of a capture. BusID is the card's (nvidia-smi
    --query-gpu=pci.bus_id); with one card the driver finds it without."""
    return "\n".join([
        'Section "Device"',
        '    Identifier "gpu"',
        '    Driver "nvidia"',
        '    Option "AllowEmptyInitialConfiguration" "true"',
        '    # BusID "PCI:1:0:0"',
        "EndSection",
        'Section "Screen"',
        '    Identifier "screen"',
        '    Device "gpu"',
        "    DefaultDepth 24",
        '    SubSection "Display"',
        "        Depth 24",
        '        Virtual 1920 1080',
        "    EndSubSection",
        "EndSection",
        'Section "ServerFlags"',
        '    Option "AutoAddGPU" "false"',
        "EndSection",
        "",
    ])


def display_unit(server: Server) -> str:
    if server.headless == "xorg":
        start = (f"ExecStart=/usr/bin/Xorg :{server.display} -config {server.xorg_conf} -noreset -nolisten tcp "
                 "-novtswitch -sharevts")
    else:
        start = f"ExecStart=/usr/bin/Xvfb :{server.display} -screen 0 1920x1080x24 -nolisten tcp -noreset"
    return "\n".join([
        "[Unit]",
        f"Description=Workbench headless display :{server.display} ({server.instance}, {server.headless})",
        "After=systemd-user-sessions.service",
        "",
        "[Service]",
        "Type=simple",
        "User=wb-host",
        "Group=wb-host",
        "SupplementaryGroups=video render",
        start,
        "Restart=on-failure",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])


def host_unit(server: Server) -> str:
    display = f"wb-display@{server.instance}.service"
    core = f"wb-core@{server.instance}.service"
    return "\n".join([
        "[Unit]",
        f"Description=Workbench host runner ({server.instance}, display :{server.display})",
        f"Requires={display}",
        f"Wants={core}",  # the core makes the host token this runner reads
        f"After={display} {core} network-online.target",
        "",
        "[Service]",
        "Type=exec",
        "User=wb-host",
        "Group=wb-host",
        "SupplementaryGroups=video render wb-gpu wb",
        *_environment(server, f"Environment=DISPLAY=:{server.display}"),
        f"StateDirectory=wb-host/{server.instance}",
        "StateDirectoryMode=0750",
        "UMask=0007",  # the lanes and the lock it makes are the wb-gpu group's to read and write
        f"ExecStart={server.wb} host serve",
        "Restart=on-failure",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])


def sysusers() -> str:
    return "\n".join([
        "# Workbench: the core's user and its clients' group, the host runner's user, and the GPU users' group.",
        "g wb -",
        'u wb - "Workbench core" /var/lib/wb',
        "g wb-gpu -",
        'u wb-host - "Workbench host runner" /var/lib/wb-host',
        "m wb-host wb-gpu",
        "m wb-host video",
        "m wb-host render",
        "",
    ])


def tmpfiles(server: Server) -> str:
    gpu = server.gpu_folder
    return "\n".join([
        "# Workbench: the instance's config (root's, read by the wb group: the core and wb-host), where its releases",
        "# are kept, and the machine's one GPU lease and its lanes, the wb-gpu group's (setgid keeps what is made",
        "# there the group's).",
        f"d {server.config} 0750 root wb -",
        f"d {server.release.parent} 0755 root root -",
        f"d {gpu} 2775 root wb-gpu -",
        f"d {gpu}/coordination 2775 root wb-gpu -",
        f"d {gpu}/coordination/logs 2775 root wb-gpu -",
        "",
    ])


def unit_names(server: Server) -> list[str]:
    return [f"wb-display@{server.instance}.service", f"wb-core@{server.instance}.service",
            f"wb-host@{server.instance}.service"]


def server_plan(server: Server, root: Path = Path("/")) -> Plan:
    """The files and commands that install ``server``'s units; ``root`` prefixes every file (a test's folder)."""
    if server.headless not in HEADLESS:
        raise ValueError(f"[runner] headless = {server.headless!r}: one of {', '.join(HEADLESS)}")

    def at(path: Path) -> Path:
        return root / path.relative_to("/")

    files = {
        at(SYSUSERS): sysusers(),
        at(TMPFILES): tmpfiles(server),
        at(SYSTEMD / f"wb-core@{server.instance}.service"): core_unit(server),
        at(SYSTEMD / f"wb-display@{server.instance}.service"): display_unit(server),
        at(SYSTEMD / f"wb-host@{server.instance}.service"): host_unit(server),
    }
    if server.headless == "xorg":
        files[at(server.xorg_conf)] = xorg_conf(server)
    commands = [["systemd-sysusers", str(SYSUSERS)], ["systemd-tmpfiles", "--create", str(TMPFILES)],
                ["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", *unit_names(server)]]
    return Plan("linux", files=files, commands=commands,
                summary=f"Install Workbench instance {server.instance} as system services: the core, a headless "
                        f"{server.headless} display :{server.display} and the host runner on it, the users wb and "
                        f"wb-host, and the shared GPU lease in {server.gpu_folder}")


def server_uninstall_plan(server: Server, root: Path = Path("/")) -> Plan:
    """Disables and removes the instance's units. The users, groups, shared GPU folder and state stay: another
    instance may use them, and the state is not the units'."""
    files = {root / (SYSTEMD / name).relative_to("/"): "" for name in unit_names(server)}
    if server.headless == "xorg":
        files[root / server.xorg_conf.relative_to("/")] = ""
    return Plan("linux", files=files,
                commands=[["systemctl", "disable", "--now", *reversed(unit_names(server))],
                          ["systemctl", "daemon-reload"]],
                summary=f"Disable and remove Workbench instance {server.instance}'s units (its state is kept)")
