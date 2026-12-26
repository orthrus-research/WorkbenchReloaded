"""Module manifests (spec S3): each module package ships a static ``module.toml``.

The core reads manifests without importing module code, so it can decide at startup which commands are
active, and the SDK schemas come from manifests alone. A command whose ``runs_on`` includes ``host`` is
also a host routine: the host runner runs the same handler natively.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import types

MACHINES = {"container", "host", "rental"}
REQUIREMENT_KINDS = {"secrets", "binary", "jdk", "config", "module", "network", "disk", "host", "lease"}
VOLATILE = {"network", "disk", "host", "lease"}
MODULE_KEYS = {"name", "version", "summary", "startup", "profiles", "uses"}
COMMAND_KEYS = {"name", "summary", "handler", "deterministic", "spends", "quote", "runs_on", "requires",
                "params", "result", "resources", "version", "timeout", "cancel_grace", "schedulable", "turn",
                "role", "aliases", "inline", "quote_kind", "listed", "internal", "primary"}
QUOTE_KINDS = {"price", "plan"}  # how long a quote stays open: [quotes] ttl, or plan_ttl for a free, rechecked plan
ROLES = {"prepare", "play"}  # what a step is to a plan that compiles its game steps for another machine


class ManifestError(Exception):
    pass


@dataclass
class Command:
    module: str
    name: str
    summary: str
    handler: str
    version: str
    deterministic: bool = False
    spends: bool = False
    quote: str | None = None
    runs_on: list[str] = field(default_factory=lambda: ["container"])
    requires: dict = field(default_factory=dict)
    params: dict[str, dict] = field(default_factory=dict)
    result: dict[str, dict] = field(default_factory=dict)
    resources: dict = field(default_factory=dict)
    timeout: float | None = None
    cancel_grace: float = 30.0
    schedulable: bool = True
    turn: bool = False          # may run inside a turn: several host routines under one held lease
    role: str | None = None     # prepare or play: how a plan compiles this step for a rental
    aliases: list[str] = field(default_factory=list)  # former full names a submit may still name, each counted
    inline: bool = False        # a running job may call it in its own reservation, with no job of its own
    quote_kind: str = "price"   # plan: its quote is a free plan it checks again when it runs, kept open longer
    # false: left out of listings (wb ls, GET /v1/commands, the generated tables) but runnable, for plumbing a
    # schedule or an old hook stub still calls
    listed: bool = True
    # the verb (land) or command (plan.run) whose plumbing this is: unlisted, and a submit that does not come from
    # its owner is refused. A guard against a mistake, not security: the owner is the client's word.
    internal: str | None = None
    # the name it is filed and recorded under when that is not <module>.<name> (store.verify for ci's store-verify):
    # <module>.<name> is then only a name older job rows carry (recorded); a submit by it is refused unless aliases
    # lists it for a shim period
    primary: str | None = None

    @property
    def full(self) -> str:
        """The name it is filed, run and recorded under: its primary name, else ``<module>.<name>``."""
        return self.primary or self.own

    @property
    def own(self) -> str:
        """``<module>.<name>``, the owning module's spelling (an older name once ``primary`` names another)."""
        return f"{self.module}.{self.name}"

    @property
    def former(self) -> list[str]:
        """The other names a submit may name it by: its aliases (``<module>.<name>`` among them when a shim period
        keeps it under a primary name)."""
        return [a for a in self.aliases if a != self.full]

    @property
    def recorded(self) -> list[str]:
        """Every other name a job row of it may carry: its aliases, and ``<module>.<name>`` under a primary name (rows
        written before the rename keep it)."""
        return list(dict.fromkeys([*self.former, *([self.own] if self.primary else [])]))

    @property
    def shown(self) -> bool:
        """Whether listings show it: listed, and nobody's plumbing."""
        return self.listed and not self.internal

    def describe(self) -> dict:
        return {"name": self.full, "module": self.module, "summary": self.summary, "version": self.version,
                "deterministic": self.deterministic, "spends": self.spends, "runs_on": self.runs_on,
                "requires": self.requires, "resources": self.resources, "turn": self.turn, "role": self.role,
                "aliases": self.former, "inline": self.inline, "listed": self.shown, "internal": self.internal,
                "params": types.object_schema(self.params), "result": types.object_schema(self.result)
                if self.result else {"type": "object"}}


@dataclass
class Module:
    name: str
    version: str
    summary: str
    package: str
    directory: Path
    config: dict[str, dict] = field(default_factory=dict)
    requires: dict = field(default_factory=dict)
    startup: str | None = None
    commands: list[Command] = field(default_factory=list)
    profiles: list[str] = field(default_factory=list)
    # Modules whose Python code this one imports as a library (wb_build.files, wb_lab.process): code that is always
    # in the tree, so unlike requires.module it never decides whether a command is active, and a parked module's
    # code still serves. tests/test_module_dependencies.py holds every cross-module import to it or to requires.module.
    uses: list[str] = field(default_factory=list)

    @property
    def migrations(self) -> Path:
        return self.directory / "migrations"


def _requires(where: str, value) -> dict:
    if value in (None, {}):
        return {}
    if not isinstance(value, dict):
        raise ManifestError(f"{where}: requires must be a table")
    unknown = set(value) - REQUIREMENT_KINDS
    if unknown:
        raise ManifestError(f"{where}: unknown requirement kinds {sorted(unknown)}")
    out = {}
    for kind, items in value.items():
        if kind == "disk":
            out[kind] = float(items)
        elif kind in ("host", "lease"):
            out[kind] = items
        else:
            out[kind] = list(items) if isinstance(items, (list, tuple)) else [items]
    return out


def _fields(where: str, table) -> dict[str, dict]:
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise ManifestError(f"{where} must be a table")
    try:
        return {name: types.normalise_spec(name, spec) for name, spec in table.items()}
    except types.ValueError_ as error:
        raise ManifestError(f"{where}.{error}") from None


def parse(path: Path, package: str) -> Module:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ManifestError(f"{path}: {error}") from None
    head = data.get("module") or {}
    unknown = set(head) - MODULE_KEYS
    if unknown:
        raise ManifestError(f"{path}: unknown [module] keys {sorted(unknown)}")
    if not head.get("name") or not head.get("version"):
        raise ManifestError(f"{path}: [module] needs name and version")
    name = head["name"]
    uses = head.get("uses", [])
    if not isinstance(uses, list) or not all(isinstance(u, str) and u and u != name for u in uses):
        raise ManifestError(f"{path}: [module] uses is a list of other modules' names")
    module = Module(name=name, version=head["version"], summary=head.get("summary", ""), package=package,
                    directory=path.parent, config=_fields(f"{path}: [config]", data.get("config")),
                    requires=_requires(f"{path}: [requires]", data.get("requires")),
                    startup=head.get("startup"), profiles=list(head.get("profiles", [])), uses=list(uses))
    seen = set()
    for index, raw in enumerate(data.get("command", [])):
        where = f"{path}: command {raw.get('name', index)}"
        unknown = set(raw) - COMMAND_KEYS
        if unknown:
            raise ManifestError(f"{where}: unknown keys {sorted(unknown)}")
        for key in ("name", "handler"):
            if not raw.get(key):
                raise ManifestError(f"{where}: needs {key}")
        if raw["name"] in seen:
            raise ManifestError(f"{where}: defined twice")
        seen.add(raw["name"])
        runs_on = list(raw.get("runs_on", ["container"]))
        if not runs_on or set(runs_on) - MACHINES:
            raise ManifestError(f"{where}: runs_on must name machines from {sorted(MACHINES)}")
        if raw.get("spends") and not raw.get("quote"):
            raise ManifestError(f"{where}: a command that spends must name its quote handler")
        quote_kind = raw.get("quote_kind", "price")
        if quote_kind not in QUOTE_KINDS or (quote_kind == "plan" and not raw.get("quote")):
            raise ManifestError(f"{where}: quote_kind is one of {sorted(QUOTE_KINDS)}, and plan only beside a quote "
                                "handler")
        resources = dict(raw.get("resources", {}))
        unknown = set(resources) - {"cpu", "mem_gb", "mem_from", "gpu", "quiet", "quiet_if", "locks"}
        if unknown:
            raise ManifestError(f"{where}: unknown resources {sorted(unknown)}")
        sizer = resources.get("mem_from")
        if sizer is not None and not (isinstance(sizer, str) and sizer.startswith(f"{package}.")
                                      and ":" in sizer and "mem_gb" in resources):
            # The daemon calls it at submit, so it is a file of this module's own package, beside a fallback.
            raise ManifestError(f"{where}: resources.mem_from is '{package}.<file>:<function>', with mem_gb as the "
                                "reservation when it has no answer")
        for key in ("quiet_if", "locks"):
            names = resources.get(key, [])
            if not isinstance(names, list) or not all(isinstance(v, str) and v for v in names):
                raise ManifestError(f"{where}: resources.{key} is a list of names")
        for entry in resources.get("quiet_if", []):
            param = entry.partition("=")[0]  # a param, or param=value: quiet only for that value
            if param not in (raw.get("params") or {}):
                raise ManifestError(f"{where}: resources.quiet_if names {param!r}, which is not a param")
        if raw.get("inline") and (raw.get("spends") or runs_on != ["container"] or raw.get("turn")):
            raise ManifestError(f"{where}: an inline command runs in the container, spends nothing and takes no turn")
        timeout = raw.get("timeout")
        if raw.get("role") is not None and raw["role"] not in ROLES:
            raise ManifestError(f"{where}: role must be one of {sorted(ROLES)}")
        if raw.get("turn") and "host" not in runs_on:
            raise ManifestError(f"{where}: only host routines run in a turn")
        aliases = list(raw.get("aliases", []))
        if not all(isinstance(a, str) and a.count(".") == 1 and all(a.split(".")) for a in aliases):
            raise ManifestError(f"{where}: aliases must be full names like module.command")
        primary = raw.get("primary")
        if primary is not None and not (isinstance(primary, str) and re.fullmatch(r"[a-z][\w\-]*\.[\w\-]+", primary)
                                        and primary.partition(".")[0] != name):
            raise ManifestError(f"{where}: primary is a full name of another prefix than {name} (store.verify), which "
                                f"the command is filed under; {name}.{raw['name']} is then the name older rows carry")
        if primary is not None and primary in aliases:
            raise ManifestError(f"{where}: primary {primary} is one of its aliases too")
        if not isinstance(raw.get("listed", True), bool):
            raise ManifestError(f"{where}: listed is true or false")
        internal = raw.get("internal")
        if internal is not None and not (isinstance(internal, str) and re.fullmatch(r"[a-z][\w\-]*(\.[\w\-]+)?",
                                                                                     internal)):
            raise ManifestError(f"{where}: internal names the verb (land) or the command (plan.run) whose plumbing "
                                "this is")
        params = _fields(f"{where}.params", raw.get("params"))
        if raw.get("deterministic") and any(p.get("digest") in ("git", "none") for p in params.values()):
            raise ManifestError(f"{where}: a deterministic command is cached by its inputs' content, so none of its "
                                "params may use digest = \"git\" or \"none\"")
        module.commands.append(Command(
            module=name, name=raw["name"], summary=raw.get("summary", ""), handler=raw["handler"],
            version=str(raw.get("version", module.version)), deterministic=bool(raw.get("deterministic", False)),
            spends=bool(raw.get("spends", False)), quote=raw.get("quote"), runs_on=runs_on,
            requires=_requires(where, raw.get("requires")), params=params,
            result=_fields(f"{where}.result", raw.get("result")), resources=resources,
            timeout=types.parse_duration(timeout) if timeout is not None else None,
            cancel_grace=types.parse_duration(raw.get("cancel_grace", 30)),
            schedulable=bool(raw.get("schedulable", not raw.get("spends", False))),
            turn=bool(raw.get("turn", False)), role=raw.get("role"), aliases=aliases,
            inline=bool(raw.get("inline", False)), quote_kind=quote_kind, listed=raw.get("listed", True),
            internal=internal, primary=primary))
    return module


def _path_manifests(roots: list[Path]):
    for root in roots:
        if not root.is_dir():
            continue
        for module_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            for package_dir in sorted(module_dir.glob("wb_*")):
                manifest = package_dir / "module.toml"
                if manifest.is_file():
                    yield module_dir, package_dir.name, manifest


def discover(extra_paths: list[Path] | None = None) -> list[Module]:
    """Modules from the ``wb.modules`` entry points and from module folders on ``WB_MODULE_PATH``.
    A module found both ways is taken once (the path wins, for development)."""
    found: dict[str, Module] = {}
    roots = list(extra_paths or [])
    roots += [Path(p) for p in os.environ.get("WB_MODULE_PATH", "").split(os.pathsep) if p]
    for module_dir, package, manifest in _path_manifests(roots):
        if str(module_dir) not in sys.path:
            sys.path.insert(0, str(module_dir))
        module = parse(manifest, package)
        if module.name in found:
            raise ManifestError(f"module {module.name} found twice: {found[module.name].directory} and {manifest.parent}")
        found[module.name] = module
    for entry in importlib.metadata.entry_points(group="wb.modules"):
        spec = importlib.util.find_spec(entry.value)
        if spec is None or not spec.submodule_search_locations:
            continue
        manifest = Path(list(spec.submodule_search_locations)[0]) / "module.toml"
        if manifest.is_file():
            module = parse(manifest, entry.value)
            found.setdefault(module.name, module)
    return [found[name] for name in sorted(found)]

