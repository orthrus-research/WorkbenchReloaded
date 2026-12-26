"""The core's config schema, and the check of a whole config folder against it and the modules' schemas.

Unknown keys and wrong types stop startup with the file and line that set them (spec S10).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from wb import config as wbconfig

from . import types

CORE = {
    "api": {
        "port": {"type": "int", "default": 7377, "min": 0, "max": 65535, "summary": "0 picks a free port (tests)"},
        "listen": {"type": "string", "default": "0.0.0.0",
                   "summary": "address inside the container; the compose file publishes it on 127.0.0.1 only"},
        "publish": {"type": "enum", "values": ["127.0.0.1", "localhost", "::1"], "default": "127.0.0.1",
                    "summary": "where the compose file publishes the port: loopback only (D3)"},
        "host_check": {"type": "bool", "default": True},
        "token_file": {"type": "string", "default": "", "summary": "empty: wb_token in the secrets folder"},
        "max_wait": {"type": "duration", "default": "60s"},
    },
    "logging": {
        "stdout_level": {"type": "enum", "values": ["DEBUG", "INFO", "WARNING", "ERROR"], "default": "INFO"},
        "file_level": {"type": "enum", "values": ["DEBUG", "INFO", "WARNING", "ERROR"], "default": "DEBUG"},
        "rotate_mb": {"type": "int", "default": 64, "min": 1},
        "color": {"type": "bool", "default": True},
    },
    "state": {
        "dir": {"type": "string", "default": "/var/lib/wb",
                "summary": "where the daemon keeps its database, jobs and logs; run natively, the default is the "
                           "user's own state folder"},
    },
    "deployment": {
        "kind": {"type": "enum", "values": ["workstation", "server"], "default": "workstation",
                 "summary": "workstation: one developer's desktop (the user's folders and units); server: a shared or "
                            "headless machine (/etc/wb, /var/lib/wb-<instance>, system units, a headless display)"},
        "instance": {"type": "string", "default": "wb",
                     "summary": "the name that keeps two Workbenches on one machine apart: compose project, state "
                                "volume, units and folders"},
        "engine": {"type": "enum", "values": ["auto", "docker", "docker-rootless", "docker-desktop", "podman",
                                              "podman-rootless"], "default": "auto",
                   "summary": "the container engine; auto asks docker, then podman, and each whether it runs "
                              "rootless; a -rootless name says so itself"},
        "untested": {"type": "bool", "default": False,
                     "summary": "true: wb up and wb host install use parts that have never run end to end (rootless "
                                "Docker, Podman, Docker Desktop, a server's units and headless display); without "
                                "it they are refused, naming the part"},
    },
    "modules": {
        "park": {"type": "list", "items": "string", "default": [],
                 "summary": "modules this machine does not run: their manifests and config are still read, but their "
                            "commands are inactive, their startup hooks and schedules do not run and the host runner "
                            "refuses their routines; a change needs a restart"},
    },
    "budget": {
        "cpu_cores": {"type": "float", "optional": True, "min": 0.5},
        "mem_gb": {"type": "float", "optional": True, "min": 0.5},
    },
    "retention": {
        "days": {"type": "int", "default": 30, "min": 1},
        "records": {"type": "int", "default": 180, "min": 1,
                    "summary": "the days a settled job's record (its row, envelope and events) is kept before wb gc "
                               "lists it (class jobs.records); never fewer than days"},
    },
    "host": {
        "url": {"type": "string", "default": "http://host.docker.internal:7378"},
        "token_secret": {"type": "string", "default": "wb_host_token"},
        "enabled": {"type": "bool", "default": True},
        "heartbeat_timeout": {"type": "duration", "default": "60s"},
    },
    "image": {
        "name": {"type": "string", "default": "wb-core:dev"},
        "volume": {"type": "string", "default": "", "summary": "empty: <instance>-state, wb-state for the default"},
        "tools": {"type": "list", "items": "string", "default": [],
                  "summary": "optional tools built into the image (image/pins.toml [tool.<name>]); wb build installs them"},
    },
    "quotes": {
        "ttl": {"type": "duration", "default": "5m", "min": "30s", "max": "30m",
                "summary": "how long a priced quote (vast.rent, vast.probe) stays open for a yes"},
        "plan_ttl": {"type": "duration", "default": "24h", "min": "30s", "max": "7d",
                     "summary": "how long a quote that is a free plan, checked again when the job runs "
                                "(release.publish), stays open for a yes; a quote with a price keeps ttl"},
    },
    "inputs": {
        "max_files": {"type": "int", "default": 200000, "min": 1,
                      "summary": "the most files one input folder may hold when its content is digested; a larger "
                                 "one is refused once it is listed, before any file is read"},
        "max_gb": {"type": "float", "default": 64.0, "min": 0.001,
                   "summary": "the most GiB one input may hold when its content is digested"},
        "notice": {"type": "duration", "default": "5s",
                   "summary": "a digest that takes longer than this is shown as the job's wait reason, with its "
                              "progress"},
    },
    "jdks": {
        "root": {"type": "string", "default": "/opt/jdk"},
    },
    "config": {
        "layers": {"type": "list", "items": "string", "default": [],
                   "summary": "shared config folders this folder lies over, merged first in this order (only in the "
                              "machine folder's workbench.toml)"},
        "ignore": {"type": "list", "items": "string", "default": [],
                   "summary": "files in this config folder that hold other tools' settings, not Workbench config "
                              "(glob patterns relative to the folder); they are mounted with it but never read as config"},
    },
}

ROOT_FIELDS = {"host": {"type": "string"}, "container": {"type": "string", "optional": True,
                                                            "summary": "old: derived as /mnt/<name>"},
               "mode": {"type": "enum", "values": ["ro", "rw"], "default": "ro"}}
# [paths]: each folder named once, in host form (the container spelling is derived), besides [paths.roots].
PATHS = {
    "out": {"type": "string", "default": "",
            "summary": "the read-write root, mounted as the root named out (/mnt/out): the Store (<out>/store), CI's "
                       "records (<out>/ci/records) and the pin cache (<out>/cache/pins) are folders in it"},
    "releases": {"type": "string", "default": "",
                 "summary": "where wb deploy keeps releases; empty: ~/.local/share/wb/releases (WB_RELEASES wins)"},
    "backup": {"type": "string", "default": "",
               "summary": "where wb backup copies what cannot be rebuilt, on another volume; empty: ~/wb-backup"},
}
SECRET_FIELDS = {"host": {"type": "string"}, "container": {"type": "string", "optional": True}}
SCHEDULE_FIELDS = {"command": {"type": "string"}, "every": {"type": "duration", "min": "1m"},
                   "params": {"type": "object", "default": {}}, "enabled": {"type": "bool", "default": True}}
HOST_RUNNER = {
    "port": {"type": "int", "default": 7378},
    "lab_home": {"type": "string", "default": "",
                 "summary": "the host's lab home; relative paths are from the Workbench checkout; empty: the "
                            "deployment's (~/.local/share/wb/lab, a server's /var/lib/wb-host/<instance>/lab)"},
    "lease_file": {"type": "string", "optional": True,
                   "summary": "the GPU lease file; defaults to <lab_home>/lease/gpu.lock, a server's "
                              "/var/lib/wb-gpu/gpu.lock (one for every GPU user)"},
    "token_file": {"type": "string", "default": "",
                   "summary": "the host runner's token; empty: host.token in the deployment's run folder"},
    "coordination_dir": {"type": "string", "optional": True,
                         "summary": "the folder where every GPU user publishes its lane; defaults to "
                                    "<lab_home>/coordination, a server's /var/lib/wb-gpu/coordination"},
    "lane": {"type": "string", "default": "workbench", "summary": "Workbench's lane name in the coordination folder"},
    "display": {"type": "int", "default": 90, "min": 1, "max": 999,
                "summary": "a server's headless X display (:<n>) that wb-host runs game sessions on"},
    "headless": {"type": "enum", "values": ["xorg", "xvfb"], "default": "xorg",
                 "summary": "a server's headless display: xorg on the GPU (no monitor), or xvfb (software GL, for "
                            "sessions that measure nothing on the GPU)"},
    "abandon_after": {"type": "duration", "default": "10m",
                      "summary": "a run the daemon has not asked about for this long is cancelled: the daemon that "
                                 "started it is gone, and nobody would see its result"},
    "token_env": {"type": "list", "items": "string", "default": [],
                  "summary": "more variables a host routine gets the turn token in (WB_TURN_TOKEN always), for "
                             "launchers that join a held lease by their own variable"},
    "lane_env": {"type": "list", "items": "string", "default": [],
                 "summary": "more variables a host routine gets the lane name in (WB_TURN_LANE always)"},
    "jdks": {"type": "object", "default": {},
             "summary": "the host's JDKs by key (\"26\" = its home); host routines get JAVA_HOME_<major>_X64 for each"},
    "java_home": {"type": "string", "default": "26", "summary": "the JDK key host routines get as JAVA_HOME"},
}
# Where a person's work lives on this host, read by the host CLI (the daemon only checks it).
WORKSPACE = {
    "root": {"type": "string", "default": "",
             "summary": "the folder project homes are under: a relative [modules.ci.projects] repo is read from it, "
                        "and the work root defaults to <root>/work; empty: [modules.ci] projects_root. [paths.roots] "
                        "names what the container may read, which need not be this folder"},
    "work": {"type": "string", "default": "", "summary": "the folder Works are made in; empty: <projects root>/work"},
    "set": {"type": "string", "default": "",
            "summary": "the Set's home: a bare repository on this host that wb land writes with plumbing"},
    "remote": {"type": "string", "default": "origin",
               "summary": "the git remote wb land publishes to and wb work cuts from, by name, in the Set's home and "
                          "in every project checkout; a checkout without a remote of that name is worked and "
                          "landed in its own repository"},
    "private_forges": {"type": "list", "items": "string", "default": [],
                       "summary": "the hosts of the private forge (host:port, or a host alone for any port), read from "
                                  "a push's remote URL and never its name: a push of a working branch there is "
                                  "scrubbed but not gated. main, the set-named branch, landing refs and tags are "
                                  "judged as anywhere, and every other host keeps the gate; empty: the gate everywhere"},
    "mirrors": {"type": "list", "items": "string", "default": [],
                "summary": "the git remotes, by name, that wb mirror may carry the Set's lines to: each project's "
                           "set-named branch is fast-forwarded to the commit the Set records for it, after the scrub "
                           "of the commits it carries, and the pre-push hook takes exactly that commit there; empty: "
                           "wb mirror carries nothing anywhere"},
    "mirror": {"type": "object", "default": {},
               "summary": "how each mirror is used, by remote name ([workspace.mirror.<name>]); a table here lists the "
                          "mirror as [workspace] mirrors does",
               "entries": {"type": "object", "fields": {
                   "follow": {"type": "bool", "default": False,
                              "summary": "true: every landing owes this mirror its branches and tag (the step "
                                         "mirror:<name>), pushed with that remote's own credentials after the "
                                         "landing's branches move, and a failed push is run again by the next wb "
                                         "land or wb mirror; false: only wb mirror carries anything there"},
                   "history": {"type": "bool", "default": True,
                               "summary": "true: the mirror takes the landed commits themselves, with their history; "
                                          "false: it takes only the current files, as one commit wb mirror makes of "
                                          "each line (a snapshot, which names the landed commit in its "
                                          "Source-Commit trailer), and the pre-push hook refuses every other branch, "
                                          "tag and commit there"},
                   "url": {"type": "string", "default": "",
                           "summary": "where the mirror's repositories are: its host, or the host with the first part "
                                      "of the path (github.com/my-org), without a user or a port. With history = "
                                      "false the pre-push hook takes every push below it as one to this mirror, in a "
                                      "checkout that has no remote of its name too; empty: the mirror is known only "
                                      "by the URLs its remote has in that checkout"}}}},
    "external": {"type": "list", "items": "string", "default": [],
                 "summary": "folders (~ allowed) whose worktrees another tool made and manages, such as a "
                            "worktree manager's: wb work adopt refuses to move one and names wb work link, which "
                            "joins it to a Work in place, and wb work finish and sweep leave it to that tool; empty: "
                            "none"},
    "public": {"type": "object", "default": {},
               "summary": "the public Set (wb public), read by the host CLI: a repository of its own that takes one "
                          "commit after each Set move that changes what it carries; empty repo: none",
               "fields": {
                   "repo": {"type": "string", "default": "",
                            "summary": "the public Set's repository on this host (a bare one); empty: no public Set"},
                   "branch": {"type": "string", "default": "main", "summary": "the branch its commits go on"},
                   "remote": {"type": "string", "default": "",
                              "summary": "a remote of that repository the branch is pushed to after each commit, "
                                         "fast-forward only; empty: it stays on this host"},
                   "lines": {"type": "list", "items": "string", "default": [],
                             "summary": "the projects whose lines it carries; every other line, every hold and the "
                                        "doctor.exempt entries of other projects stay in the Set"},
                   "urls": {"type": "object", "entries": "string", "default": {},
                            "summary": "the url a carried line has there, by project, where the Set's line has none"},
                   "reasons": {"type": "object", "entries": "string", "default": {},
                               "summary": "a doctor.exempt entry's reason there, by <project>:<glob>"},
                   "own": {"type": "list", "items": "string", "default": [],
                           "summary": "paths it keeps as its own: taken from its previous commit, never from the Set"},
                   "forbid": {"type": "list", "items": "string", "default": [],
                              "summary": "words that may appear nowhere in its tree, its messages or its identity, in "
                                         "any case: a commit holding one is refused"},
               }},
}
# The game lab on this machine: asked by wb setup before any configure hook or driver runs.
LAB = {
    "home": {"type": "string", "default": "",
             "summary": "the lab home (instances, sessions, the lease and lanes); empty: [runner] lab_home"},
    "trusted": {"type": "list", "items": "string", "default": [],
                "summary": "the projects whose configure hooks and drivers may run on this machine; a launch of any "
                           "other project is built and played without them"},
    "eula": {"type": "bool", "default": False,
             "summary": "true records that you accept the Minecraft EULA for the instances built here (eula.txt)"},
    "env": {"type": "object", "default": {},
            "summary": "more variable names a session's driver gets a value in, NAME = one of " + ", ".join(
                ("token", "lane", "lease", "coordination", "instance", "session", "launch", "cache"))
            + " (WB_TURN_TOKEN, WB_TURN_LANE, WB_LEASE_FILE, WB_COORDINATION_DIR, WB_INSTANCE, WB_SESSION, "
              "WB_LAUNCH and WB_RUNTIME_CACHE, the runtime cache the receipt's {cache} paths are under, always)"},
}
LAB_VALUES = ("token", "lane", "lease", "coordination", "instance", "session", "launch", "cache")
# The MCP server (wb mcp), read by the client: the daemon only checks it.
MCP = {
    "session_env": {"type": "string", "optional": True,
                    "summary": "the variable the MCP client sets to its session, read when WB_SESSION is not set; "
                               "unset: the server's process id and start time (a reconnect then starts a fresh caller)"},
}
TOP_LEVEL = {"core", "paths", "secrets", "schedules", "modules", "runner", "workspace", "lab", "mcp"}


class SettingsError(Exception):
    pass


@dataclass
class Root:
    name: str
    host: str
    container: str
    mode: str


@dataclass
class Settings:
    config: wbconfig.Config
    core: dict
    roots: list[Root] = field(default_factory=list)
    secrets: dict[str, dict] = field(default_factory=dict)
    schedules: dict[str, dict] = field(default_factory=dict)
    modules: dict[str, dict] = field(default_factory=dict)
    runner: dict = field(default_factory=dict)
    workspace: dict = field(default_factory=dict)
    lab: dict = field(default_factory=dict)
    mcp: dict = field(default_factory=dict)
    paths: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)  # old keys still read, each with what replaced it

    @property
    def parked(self) -> set[str]:
        """The modules this machine does not run ([core.modules] park)."""
        return set((self.core.get("modules") or {}).get("park") or [])

    @property
    def state_dir(self) -> Path:
        if os.environ.get("WB_STATE_DIR"):
            return Path(os.environ["WB_STATE_DIR"])
        configured = self.core["state"]["dir"]
        if configured == DEFAULT_STATE and not in_container():
            return native_state_dir()  # the container's path would land at the root of a Windows drive
        return Path(configured)

    def secret_path(self, name: str) -> Path | None:
        entry = self.secrets.get(name)
        if entry is None:
            return mounted_secret(name)
        return Path(entry["container"])


def _where(config: wbconfig.Config, dotted: str) -> str:
    origin = config.origin(dotted)
    return f"{origin}: " if origin else ""


def _check(config: wbconfig.Config, prefix: str, fields: dict, values) -> dict:
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise SettingsError(f"{_where(config, prefix)}[{prefix}] must be a table")
    try:
        return types.validate(fields, values, where="keys")
    except types.ValueError_ as error:
        dotted = f"{prefix}.{error.field}"
        raise SettingsError(f"{_where(config, dotted)}{dotted}: {error.detail}") from None


OLD_SECRETS_DIR = Path("/run/secrets")  # where a compose file from before the private folder mounted them


def secrets_dir() -> Path:
    """Where the container's secrets are mounted: WB_SECRETS_DIR (the compose file says), else the private folder's
    secrets when there are any, else the old /run/secrets."""
    explicit = os.environ.get("WB_SECRETS_DIR")
    if explicit:
        return Path(explicit)
    private = Path("/run/wb/secrets")
    return private if private.is_dir() else OLD_SECRETS_DIR


def mounted_secret(name: str) -> Path | None:
    """The mounted file of secret ``name``, in the secrets folder or, from an older compose file, /run/secrets."""
    for folder in dict.fromkeys([secrets_dir(), OLD_SECRETS_DIR]):
        if (folder / name).exists():
            return folder / name
    return None


def in_container() -> bool:
    return Path("/.dockerenv").exists() or os.environ.get("WB_IN_CONTAINER") == "1"


DEFAULT_STATE = "/var/lib/wb"  # the container's state volume


def native_state_dir() -> Path:
    """A daemon run outside the container keeps its state in the user's own folder: XDG_STATE_HOME, else
    ~/.local/state."""
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "wb"


LEGACY_LAB_HOME = "../Lab"  # beside the checkout: where a workstation's lab was before the deployment named one


CHECKOUT = Path(__file__).resolve().parents[2]


def _lab_home(found) -> str:
    """The lab home of a config that names none: the deployment's. A workstation whose lab already stands in the
    earlier place, and has none in the new one, keeps it: an update never moves a lab."""
    home = found.lab_home()
    if not found.server and not home.exists() and (CHECKOUT / LEGACY_LAB_HOME).is_dir():
        return LEGACY_LAB_HOME
    return str(home)


def _deployment_places(config: wbconfig.Config, deployment: dict, runner: dict):
    """Fills the host runner's places the config leaves to the deployment (wb.deployment): the lab home, the run
    folder's host token and, on a server, the one GPU lease and lanes every GPU user shares."""
    from wb.deployment import DeploymentError, named
    try:
        found = named(deployment["kind"], deployment["instance"])
    except DeploymentError as error:
        raise SettingsError(f"{_where(config, 'core.deployment.instance')}{error}") from None
    if not runner["lab_home"]:
        runner["lab_home"] = _lab_home(found)
    if not runner["token_file"]:
        # Where `wb up` makes the host token: the run folder of this config folder, wherever that is (WB_CONFIG), so
        # the runner reads the token the core mounts and never another folder's.
        folder = Path(config.folder) if config.folder else wbconfig.default_folder()
        runner["token_file"] = str(found.run_folder(folder) / "host.token")
    gpu = found.gpu_folder()
    if gpu is not None:
        runner["lease_file"] = runner.get("lease_file") or str(gpu / "gpu.lock")
        runner["coordination_dir"] = runner.get("coordination_dir") or str(gpu / "coordination")


def resolve(config: wbconfig.Config, module_schemas: dict[str, dict] | None = None) -> Settings:
    values = config.values
    try:
        wbconfig.refuse_retired(config)  # a key that is gone, said with its file, line and what replaced it
    except wbconfig.ConfigError as error:
        raise SettingsError(str(error)) from None
    unknown = set(values) - TOP_LEVEL
    if unknown:
        key = sorted(unknown)[0]
        raise SettingsError(f"{_where(config, key)}unknown top-level table [{key}] "
                            f"(known: {', '.join(sorted(TOP_LEVEL))})")
    core_values = values.get("core", {}) or {}
    unknown = set(core_values) - set(CORE)
    if unknown:
        key = sorted(unknown)[0]
        raise SettingsError(f"{_where(config, 'core.' + key)}unknown table [core.{key}]")
    core = {section: _check(config, f"core.{section}", fields, core_values.get(section))
            for section, fields in CORE.items()}
    raw_paths = values.get("paths") or {}
    extra = set(raw_paths) - {"roots"} - set(PATHS)
    if extra:
        raise SettingsError(f"{_where(config, 'paths.' + sorted(extra)[0])}unknown key paths.{sorted(extra)[0]} "
                            f"(known: {', '.join(sorted({'roots', *PATHS}))})")
    paths = _check(config, "paths", PATHS, {k: v for k, v in raw_paths.items() if k != "roots"})
    roots = []
    try:
        configured_roots = wbconfig.roots(config)
    except wbconfig.ConfigError as error:
        raise SettingsError(str(error)) from None
    for name, raw in configured_roots.items():
        entry = _check(config, f"paths.roots.{name}", ROOT_FIELDS, raw)
        # In the container a root lives where `wb up` mounted it; run natively, it is the host path itself.
        container = wbconfig.root_mount(name, entry) if in_container() else (entry.get("container") or entry["host"])
        roots.append(Root(name=name, host=entry["host"], container=container, mode=entry["mode"]))
    secrets = {}
    for name, raw in (values.get("secrets") or {}).items():
        entry = _check(config, f"secrets.{name}", SECRET_FIELDS, raw)
        entry.setdefault("container", str(mounted_secret(name) or secrets_dir() / name))
        if not in_container() and "container" not in raw:
            entry["container"] = os.path.expanduser(entry["host"])
        secrets[name] = entry
    schedules = {name: _check(config, f"schedules.{name}", SCHEDULE_FIELDS, raw)
                 for name, raw in (values.get("schedules") or {}).items()}
    module_values = values.get("modules") or {}
    module_schemas = module_schemas or {}
    unknown = set(module_values) - set(module_schemas)
    if unknown and module_schemas:
        key = sorted(unknown)[0]
        raise SettingsError(f"{_where(config, 'modules.' + key)}config for unknown module [modules.{key}]")
    modules = {name: _check(config, f"modules.{name}", schema, module_values.get(name))
               for name, schema in module_schemas.items()}
    runner = _check(config, "runner", HOST_RUNNER, values.get("runner"))
    _deployment_places(config, core["deployment"], runner)
    workspace = _check(config, "workspace", WORKSPACE, values.get("workspace"))
    if workspace["root"] and "ci" in modules and not modules["ci"].get("projects_root"):
        modules["ci"]["projects_root"] = workspace["root"]  # the one place relative repos resolve from
    lab = check_lab(values.get("lab"), config)
    mcp = _check(config, "mcp", MCP, values.get("mcp"))
    _out_folders(config, roots, modules)
    warnings = wbconfig.deprecations(config)
    if module_schemas:
        # A name this release does not have (misspelt, or a module a newer release adds) parks nothing: said, not
        # refused, so a shared layer can park a module older releases lack.
        warnings += [f"{_where(config, 'core.modules.park')}[core.modules] park names {name}, which this release "
                     "does not have; it is passed over"
                     for name in core["modules"]["park"] if name not in module_schemas]
    return Settings(config=config, core=core, roots=roots, secrets=secrets, schedules=schedules,
                    modules=modules, runner=runner, workspace=workspace, lab=lab, mcp=mcp, paths=paths,
                    warnings=warnings)


def _out_folders(config: wbconfig.Config, roots: list[Root], modules: dict[str, dict]) -> None:
    """The folders under [paths] out given to the modules that keep or read them, as this machine names them: CI's
    Store, records and pin cache, and the same folder to every other module whose config has that key empty
    (toolchain's pin cache, release's Store): one folder, named once. The keys are the daemon's to fill: a config
    that sets one is refused (``wbconfig.refuse_retired``)."""
    out = next((root for root in roots if root.name == wbconfig.OUT_ROOT), None)
    ci = modules.get("ci")
    if ci is not None and out is not None and config.get("paths.out"):
        for key, parts in wbconfig.OUT_FOLDERS.items():
            if key in ci and not ci[key]:
                # In the container the mount's spelling; run natively, the host's own.
                ci[key] = "/".join([out.container.rstrip("/"), *parts]) if in_container()                     else os.path.join(out.container, *parts)
    if not ci:
        return
    for name, values in modules.items():
        if name == "ci" or values is None:
            continue
        for key in wbconfig.OUT_FOLDERS:
            if key in values and not values[key] and ci.get(key):
                values[key] = ci[key]


def check_lab(values, config: wbconfig.Config | None = None) -> dict:
    """[lab] checked: its keys and types, and each env name mapped to a value a session has."""
    config = config or wbconfig.Config(None)
    lab = _check(config, "lab", LAB, values)
    for name, value in lab["env"].items():
        if value not in LAB_VALUES:
            raise SettingsError(f"{_where(config, 'lab.env.' + name)}lab.env.{name}: {value!r} is none of "
                                f"{', '.join(LAB_VALUES)}")
        if not name.replace("_", "").isalnum():
            raise SettingsError(f"{_where(config, 'lab.env.' + name)}lab.env: {name!r} is not a variable name")
    lab["trusted"] = [str(name) for name in lab["trusted"]]
    return lab
