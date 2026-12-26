"""``wb play``: resolve a launch, build its instance (or reuse it), and play a session of it on this machine's GPU.

    wb play [project][@set|@head][:launch] [--from launch.json] [--name N] [--tour F] [--measure]
            [--driver D] [--debug client|server|both] [--fresh-world|--keep-world] [--param k=v]...
            [--jvm OPT]... [--view k=v]... [--window WxH] [--edit side/file:key=value]... [--no-rebuild]
            [--desktop hidden] [--with project=ref|folder]... [-- DRIVER-ARG...]

Without a project it plays the worktree you stand in; a project named while you stand in one of its worktrees is
that worktree. The revision every line resolves at is the folder's .set, or the head where the folder has none ('set
<rev> (<the .set file read>, N behind)' or 'set <rev> (head)'). Played from a Work, its other members stand in for
their lines at their HEADs, and each --with stands one in at a ref or a worktree's HEAD: its checks run first (a
recorded pass stands), one that does not pass is refused, and its members come from the Store by the tree CI built;
the launch file and session.json name each stand-in's commit and tree. --from replays a launch file's exact bytes
and resolves nothing. A driver (--driver) runs from the project's tree the launch was resolved from, its {root}: the
worktree you stand in, or the registered checkout at the line; with --from, a worktree of the launch's project you
stand in at its commit, else the launch's tree exported from the project's repository (under the lab home's
driver-trees/, by tree id), as lab.build exports the trees it names. A member the Store lacks is built first by
submitting its producing check (ci.run) to the daemon; with --no-rebuild the play refuses instead, naming the check,
and the session is not evidence. The words after ``--`` are the driver's own arguments for this session
(``driver_args``): they go where its command line has the word ``{args}``, else after its last word, are recorded in
session.json and never in the template, so a scenario name or a count needs no driver entry of its own.

The instance is built from the launch file (lab.build: one template per launch file, base and params, reused when it
is already built; an instance of the name built from another launch file is replaced, its played world kept in the
lab's kept worlds first). The session plays the instance's world when its world key (seed, layout scale, definitions) and
writer build are the launch's, else the settled world kept for them, else a fresh one (wb_lab.worlds); for a tour, a
world written by another build is set aside, and the play prints the --keep-world command that plays on it. An open
session takes the world of its key whatever build wrote it, so a rebuild keeps the world you were standing in, and
says 'world: reusing the one written by <sha> (this build is <sha>)' (a launch's world = "writer" or "key" names the
rule for its open and tour sessions; a measure always needs the writer too). --fresh-world starts a fresh world.
Then the session runs (lab.run) under the GPU lease in a lane of its own, on this machine, as wb-host would run them:
the job id, launch file, instance, session id and folder are printed at once (wb session show <id>, console, send and
close reach the session by its id from anywhere), and a failure prints the decisive line, the crash report and the next
command. A --measure or --driver session (but not a driver the launch declares functional) gets the quiet machine a
daemon measurement gets: built first, it waits until
the GPU lease looks free, then claims quiet from the daemon (no new job starts while it waits; it is granted once the
jobs running here have ended), and only then takes the lease, which it never holds while it waits for quiet.
session.json records the claim under 'quiet'; a measure that a job overlapped, or whose claim was lost on the way, is a
finding and not evidence. Without a daemon to claim from, such a play is refused. Quiet covers what Workbench starts,
never what it did not (an IDE, a build by hand).
The game's consoles are streamed to a terminal; an
open or tour session whose output is not a terminal (a verb under wb mcp) leaves them in the session folder's
server-console.log and client-console.log and prints only its own 'wb:' lines. The instance is the play's alone from
its build to the session's end: a second play of the same instance name is refused at once, naming the holder (play
again once it ends, or --name another). With --desktop hidden
the client runs on a hidden desktop of its own: a compositor started for the session (sway, which must be installed)
with no screen and no keyboard or mouse, the GPU drawing the game as on the person's own display. The session, an
open one included, never takes the person's focus or input (a driver starts its client there by the desktop's name
and launcher, which it gets in WB_DESKTOP and WB_DESKTOP_LAUNCHER), and session.json records the windows seen on the
desktop; a machine that cannot make one is refused before anything is built. wb session send <id> then reaches the
client's fixture, and wb session close <id> closes the game there, where nobody can: the session ends as it does when
a person closes the game (both write the lines of the session's commands.txt that the session reads).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

TARGET = re.compile(r"^(?P<project>[a-z0-9][a-z0-9._-]*)?(?:@(?P<rev>[^:]+))?(?::(?P<launch>[A-Za-z0-9._-]+))?$")


def say(text: str):
    print(f"wb: {text}", file=sys.stderr, flush=True)


def stream_consoles() -> bool:
    """Whether the game's consoles are printed as they grow: only to a terminal, where a person reads them."""
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def attended() -> bool:
    """Whether a person may be at this play: a terminal is on any of its streams, or that cannot be told."""
    try:
        return any(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr))
    except (AttributeError, ValueError, OSError):
        return True


def parse_target(text: str | None) -> dict:
    match = TARGET.match(text or "")
    if not match:
        raise ValueError(f"{text!r} is not [project][@ref|@set|@head][:launch]" + _reordered(text or ""))
    return {"project": match.group("project"), "rev": match.group("rev"), "launch": match.group("launch") or "default"}


def _reordered(text: str) -> str:
    """The suggestion for a target written launch before revision (``cubature:ids@head``): the same parts in the
    order a target takes, when that order reads; empty otherwise."""
    project, colon, rest = text.partition(":")
    launch, at, rev = rest.partition("@")
    if not (colon and at and launch and rev and "@" not in project):
        return ""
    candidate = f"{project}@{rev}:{launch}"
    return f"; did you mean {candidate}?" if TARGET.match(candidate) else ""


def set_line(revision: str, head: str | None, behind: int | None, source: Path | None) -> str:
    """The resolution line: which set revision a play resolves at, and why: the head, or the .set file ``source``
    named, which need not be in the folder you stand in (a project named from elsewhere reads its checkout's)."""
    if source is None or revision == head:
        return f"set {revision[:7]} (head)"
    return f"set {revision[:7]} ({source}, {behind if behind is not None else '?'} behind)"


def split_driver_args(words: list[str]) -> tuple[list[str], list[str] | None]:
    """A play's words before ``--``, and the driver's arguments after it (None when there is no ``--``): read apart
    before the parser sees them, so nothing after ``--`` is taken for a play's option or its target."""
    if not words or words[0] != "play" or "--" not in words:
        return words, None
    at = words.index("--")
    return words[:at], words[at + 1:]


def pairs(items: list[str] | None, what: str) -> dict:
    out = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"{what} {item!r} is not key=value")
        try:
            out[key] = json.loads(value)
        except ValueError:
            out[key] = value
    return out


# --- running a host routine here, as wb-host runs it ------------------------------------------------------------------


class Host:
    """This machine's settings and the lab module, for host routines run in this process."""

    def __init__(self):
        from wb_core.manifest import discover
        from wb_core.service import REPO_ROOT
        from wb_core.settings import resolve

        from . import config as wbconfig
        lab_path = str(REPO_ROOT / "modules" / "lab")
        if lab_path not in sys.path:
            sys.path.insert(0, lab_path)
        self.modules = {m.name: m for m in discover([REPO_ROOT / "modules"])}
        self.settings = resolve(wbconfig.load(), {name: m.config for name, m in self.modules.items()})
        from wb_host import lease
        self.lease = lease
        self.lock, self.coordination, self.aliases = lease.paths(self.settings)
        lab = self.settings.lab
        home = Path(os.path.expanduser(lab.get("home") or self.settings.runner["lab_home"]))
        self.lab_home = home if home.is_absolute() else (REPO_ROOT / home).resolve()
        os.environ.setdefault("WB_LAB_HOME", str(self.lab_home))
        os.environ["WB_LEASE_FILE"] = str(self.lock)
        os.environ["WB_COORDINATION_DIR"] = str(self.coordination)

    def context(self, job: str, command: str, params: dict, folder: Path, printer=None):
        from wb_core.module import Context

        def emit(event: dict):
            kind = event.get("kind")
            if kind == "log" and event.get("level") in ("INFO", "WARNING", "ERROR"):
                say(event.get("msg", ""))
            elif kind == "progress" and event.get("msg"):
                say(f"{event.get('phase')}: {event['msg']}")
            elif kind == "finding":
                say(f"FINDING: {event.get('summary')}")
            if printer:
                printer(event)
        spec = {"job": job, "command": command, "module": "lab", "params": params, "machine": "host",
                "module_config": self.settings.modules.get("lab") or {}, "lab": self.settings.lab,
                "work": str(folder / "work"), "out": str(folder / "out")}
        return Context(spec, emit)


def tail(path: Path, label: str, stop: threading.Event):
    """Prints a console log as it grows, until ``stop``."""
    while not path.exists() and not stop.is_set():
        stop.wait(0.2)
    if stop.is_set() and not path.exists():
        return
    with open(path, encoding="utf-8", errors="replace") as stream:
        while True:
            line = stream.readline()
            if line:
                print(f"[{label}] {line.rstrip()}", file=sys.stderr, flush=True)
            elif stop.is_set():
                return
            else:
                stop.wait(0.2)


# --- resolving ------------------------------------------------------------------------------------------------------


def stand_ins(workspace, product: str, top: Path, given: list[str] | None) -> dict:
    """{project: {commit, folder or ref}}: the projects that stand in for their lines in this play. Played from a
    Work, every other member at its HEAD, as members stand in in every verb; then each --with <project>=<ref|folder>,
    which wins over a member of that project. A folder with uncommitted changes is refused, since a launch describes
    commits CI built. Played from outside a Work and without --with: none, and every line is the set's."""
    from . import setwork
    from .workspace import WorkspaceError, git
    found = {}
    home = setwork.work_of(workspace, top)
    if home is not None:
        for member in setwork.members(home):
            try:
                project, member_top = workspace.project_for(member)
            except WorkspaceError:
                continue
            if project.name != product:
                found[project.name] = member_top
    for item in given or []:
        name, sep, where = item.partition("=")
        project = workspace.projects().get(name)
        if not sep or project is None:
            raise ValueError(f"--with {item!r}: name a registered project as <project>=<ref or folder>")
        if name == product:
            raise ValueError(f"--with {item!r}: {name} is the launch's own project; play from a worktree of it")
        if Path(where).is_dir():
            owner, member_top = workspace.project_for(Path(where))
            if owner.name != name:
                raise ValueError(f"--with {item!r}: {where} is a worktree of {owner.name}, not of {name}")
            found[name] = member_top
        else:
            found[name] = where
    out = {}
    for name, where in found.items():
        project = workspace.projects()[name]
        if isinstance(where, Path):
            if git(where, "status", "--porcelain", "--untracked-files=no", check=False):
                raise ValueError(f"{name} stands in from {where}, which has uncommitted changes: commit them (a launch "
                                 "describes commits), or play from outside the Work")
            commit = git(where, "rev-parse", "HEAD")
            out[name] = {"commit": commit, "folder": str(where)}
        else:
            commit = git(project.repo, "rev-parse", "--verify", f"{where}^{{commit}}", check=False)
            if not commit:
                raise ValueError(f"--with {name}={where}: no such commit in {project.repo}")
            out[name] = {"commit": commit, "ref": where}
    return out


def uses_of(workspace, name: str, commit: str) -> set[str]:
    """The projects a project's manifest at a commit builds against: the names of its [uses] table."""
    import tomllib
    from .workspace import git
    text = git(workspace.projects()[name].repo, "show", f"{commit}:project.toml", check=False)
    if not text:
        return set()
    try:
        return set((tomllib.loads(text).get("uses") or {}).keys())
    except tomllib.TOMLDecodeError:
        return set()


def chain(names, uses: dict) -> list[tuple[str, list[str]]]:
    """The stand-ins in the order their checks run, each with the stand-ins it builds against: those of its [uses]
    that stand in too, whose checks run before its own. A cycle among them is refused."""
    names = sorted(names)
    needs = {name: sorted(set(uses.get(name) or ()) & set(names) - {name}) for name in names}
    order, done = [], set()
    while len(order) < len(names):
        ready = [name for name in names if name not in done and set(needs[name]) <= done]
        if not ready:
            stuck = ", ".join(name for name in names if name not in done)
            raise ValueError(f"the stand-ins {stuck} build against one another in a cycle; none can be built first")
        for name in ready:
            order.append((name, needs[name]))
            done.add(name)
    return order


def check_stand_ins(found: dict, workspace=None) -> dict:
    """Each stand-in's checks, as wb check --with runs them (a recorded pass stands), against the other stand-ins it
    uses ([uses] in its project.toml at its commit), so a Work whose members change an interface between them builds
    each against the others: those run first, and a build against them is kept in the Store under its tree and their
    keys. One that does not pass cannot stand in. Returns {name: {commit, key, against}}: the key its files are kept
    under, and the stand-ins' keys it was built against."""
    from .cli import _client
    from .workspace import Workspace, git
    from wb_core import artifacts
    workspace = workspace or Workspace()
    client = _client()
    order = chain(found, {name: uses_of(workspace, name, item["commit"]) for name, item in found.items()})
    keys: dict[str, str] = {}
    out = {}
    for name, deps in order:
        item = found[name]
        commit = item["commit"]
        against = {dep: keys[dep] for dep in deps}
        params = {"project": name, "commit": commit, **({"stand_ins": against} if against else {})}
        job = client.submit("ci.run", params)
        built = f", against {', '.join(f'{d} {k[:12]}' for d, k in against.items())}" if against else ""
        say(f"{name} stands in at {commit[:12]} ({item.get('folder') or item.get('ref')}): its checks first{built} "
            f"(wb job {job.id})")
        envelope = job.wait(None)
        if envelope.get("outcome") != "ok":
            raise ValueError(f"{name} at {commit[:12]} did not pass its checks{built}, so it cannot stand in: "
                             f"{envelope.get('summary')}")
        tree = git(workspace.projects()[name].repo, "rev-parse", f"{commit}^{{tree}}")
        keys[name] = artifacts.built_key(tree, against)
        out[name] = {"commit": commit, "key": keys[name], **({"against": against} if against else {})}
    return out


def resolve_launch(host: Host, target: dict, job: str, folder: Path, rebuild: bool,
                   given: list[str] | None = None, driver: bool = False) -> tuple[Path, Path]:
    """lab.resolve at the folder's .set (or the head), building a member the Store lacks first, unless not asked.
    A Work's other members and each --with stand in for their lines, once their checks pass.
    Returns the launch file and the project's tree it was resolved from (a driver's {root})."""
    from wb_core.module import ParamError
    from wb_lab import resolve as resolver

    from . import setwork
    from .workspace import Workspace, WorkspaceError, git
    workspace = Workspace()
    here = Path.cwd()
    try:
        project, top = workspace.project_for(here)
    except WorkspaceError:
        project, top = None, None
    if target["project"] and (project is None or project.name != target["project"]):
        named = workspace.projects().get(target["project"])
        if named is None:
            raise ValueError(f"no registered project {target['project']}")
        project, top = named, named.repo  # outside its worktrees: its registered checkout, read at the set's line
    if project is None:
        raise ValueError(f"{here} is in no registered project's worktree; name one (wb play riven) or give --from")
    if target["rev"] not in (None, "set", "head"):
        raise ValueError(f"@{target['rev']}: play a ref from a worktree at it (wb work start <branch> "
                         f"{project.name}), or replay its launch file with --from")
    head = setwork.head(workspace)
    found = setwork.find(top)
    if target["rev"] == "head" or found is None:
        revision, behind, source = head, None, None
    else:
        revision, source = found[1]["set"], found[0]
        count = git(workspace.set_home(), "rev-list", "--count", f"{revision}..{head}", check=False)
        behind = int(count) if count and count.isdigit() else None
    if revision:
        say(set_line(revision, head, behind, source))
    if top == project.repo and revision and not (project.common and Path.cwd().resolve().is_relative_to(top)):
        # outside the project's worktrees: its line in the set, which its registered checkout must have checked out
        def line_at(rev: str) -> str | None:
            line = json.loads(git(workspace.set_home(), "show", f"{rev}:set.json") or "{}")
            return ((line.get("projects") or {}).get(project.name) or {}).get("commit")
        commit = line_at(revision)
        at = git(top, "rev-parse", "HEAD", check=False)
        if commit and at != commit:
            at_head = revision != head and head and line_at(head) == at
            raise ValueError(checkout_refusal(project.name, target, commit, top, str(at), bool(at_head), driver))
    found = stand_ins(workspace, project.name, Path(top), given)
    checked = check_stand_ins(found, workspace) if found else {}
    # A stand-in built against the lines is named by its commit; one built against other stand-ins also by the key
    # its files are kept under.
    standing = {name: item if item.get("against") else item["commit"] for name, item in checked.items()}
    out = host.lab_home / "launch" / f"{project.name}-{target['launch']}-{job}.json"
    for attempt in (1, 2):
        ctx = host.context(job, "lab.resolve", {"stand_ins": standing}, folder / f"resolve-{attempt}")
        try:
            result = resolver.resolve_command(ctx, str(top), launch=target["launch"], out=str(out),
                                              stand_ins=standing)
            return Path(result["launch"]), Path(top)
        except ParamError as error:
            missing = getattr(error.__cause__, "missing", None)
            if missing is None or attempt == 2:
                raise
            name, commit = missing
            if not rebuild:
                raise ValueError(f"{error}; --no-rebuild builds nothing: run wb check in {name} at {commit[:12]}, "
                                 "then play again") from None
            build_member(name, commit)
    raise AssertionError("unreachable")


def checkout_refusal(name: str, target: dict, commit: str, top: Path, at: str, at_head: bool, driver: bool) -> str:
    """Why a play outside the project's worktrees is refused when its registered checkout is not at the line, with
    only the routes that work from here: a worktree at the line; ``@head`` when the checkout is at the head's line
    (and only then, since @head checks the checkout the same way); a launch file with --from, whose driver runs from
    the tree exported at the launch's commit."""
    routes = [f"from a worktree at the line (wb work start <branch> {name})"]
    if at_head:
        routes.append(f"{name}@head:{target['launch']} (the head's line, which {top} has checked out)")
    routes.append("--from <launch.json> (a launch file, such as a session's"
                  + ("; its driver runs from the launch's tree, exported" if driver else "") + ")")
    which = "head" if target.get("rev") == "head" else "set"
    return (f"{name}@{which} is {commit[:12]}, and {top} has {at[:12]} checked out; play "
            + ", or ".join(routes))


def replay_root(doc: dict) -> Path | None:
    """For --from: the worktree you stand in when it is one of the launch's project, else None."""
    from .workspace import Workspace, WorkspaceError
    try:
        project, top = Workspace().project_for(Path.cwd())
    except WorkspaceError:
        return None
    return Path(top) if project is not None and project.name == doc.get("project") else None


def driver_root(doc: dict, top: Path | None, head: str | None, export=None) -> Path:
    """The tree a driver runs from ({root} and its working folder): the project's worktree the launch describes.
    When there is none, or its HEAD is another commit than the launch's (the driver's code would not be the commit
    the session records), the launch's tree exported by ``export`` (doc -> folder); without one, refused."""
    commit = str(doc.get("commit") or "")
    if top is not None and not (commit and head and head != commit):
        return top
    if export is not None:
        return export(doc)
    if top is None:
        raise ValueError(f"--driver runs the program from {doc.get('project')}'s tree: play from a worktree of "
                         f"{doc.get('project')} at {commit[:12]}")
    raise ValueError(f"--driver: {top} has {str(head)[:12]} checked out, and the launch describes {commit[:12]}; "
                     "play from a worktree at the launch's commit")


def export_driver_tree(lab_home: Path, doc: dict) -> Path:
    """The launch's tree of its project, as files under ``lab_home``/driver-trees/<tree> (exported once per tree, as
    lab.build exports the trees a launch names): a driver's {root} where no worktree at the launch's commit is."""
    from wb_lab import instance as instances

    from .workspace import Workspace, git
    name, commit = str(doc.get("project") or ""), str(doc.get("commit") or "")
    project = Workspace().projects().get(name)
    if project is None:
        raise ValueError(f"--driver: {name} is not a registered project here, so its tree cannot be exported")
    tree = str(doc.get("tree") or "") or git(project.repo, "rev-parse", "--verify", f"{commit}^{{tree}}",
                                             check=False)
    if not tree or git(project.repo, "cat-file", "-t", tree, check=False) != "tree":
        raise ValueError(f"--driver: {project.repo} has no tree {tree[:12] or '(none)'} of {name} at {commit[:12]}; "
                         "fetch it there, or play from a worktree at the launch's commit")
    target = Path(lab_home) / "driver-trees" / tree
    instances.export_tree(Path(project.repo), tree, target)
    say(f"driver tree {target}: {name}'s tree at {commit[:12]}, exported (no worktree of it at that commit here)")
    return target


def build_member(project: str, commit: str):
    """Submits the producing check of a member the Store lacks and waits for it."""
    from .cli import _client
    client = _client()
    job = client.submit("ci.run", {"project": project, "commit": commit})
    say(f"{job.id}  ci.run {project} at {commit[:12]}: the Store lacks a member it makes (wb job {job.id})")
    envelope = job.wait(None)
    if envelope.get("outcome") != "ok":
        raise ValueError(f"{project} at {commit[:12]} did not build: {envelope.get('summary')}")


# --- the verb ---------------------------------------------------------------------------------------------------------


def main(args) -> int:
    t0 = time.monotonic()
    try:
        target = parse_target(args.target)
        params, view = pairs(args.param, "--param"), pairs(args.view, "--view")
    except ValueError as error:
        say(str(error))
        return 2
    if args.measure and not args.tour:
        say("--measure plays a tour: give --tour <file>")
        return 2
    if args.measure and (args.debug or args.no_rebuild):
        say("--measure refuses a session that is not evidence (--debug, --no-rebuild)")
        return 2
    if getattr(args, "driver_args", None) and not args.driver:
        say("the words after -- are a driver's arguments: give --driver NAME")
        return 2
    host = Host()
    from wb_core import process as owned_processes
    # As a worker does: the game and everything it starts die with this process, a kill of wb play included.
    owned_processes.own_tree()
    from wb_lab import run as runs
    if getattr(args, "desktop", None) == "hidden":  # asked before anything is built or the GPU is taken
        from wb_lab import desktop as desktops
        if desktops.unavailable():
            say(f"refused: --desktop hidden: {desktops.unavailable()}; nothing falls back to your own desktop")
            return 3
    session = runs.new_id()
    job = "p_" + session.replace("-", "")
    folder = host.lab_home / "play" / session
    try:
        sessions = runs.sessions_root(host.context(job, "lab.run", {}, folder / "run"))
    except Exception:  # noqa: BLE001 - a lab home that is not there is refused below, by the session's own build
        sessions = None
    beat = register(job, session, sessions / session if sessions else None, args)
    code, why = None, None
    try:
        if args.measure and not beat.known:  # a driver's launch says whether it needs one (_play)
            code, why = 3, "cannot claim a quiet machine: the daemon is not reachable"
            say(f"refused: {why} (wb up)")
            return code
        code = _play(args, host, t0, session, job, folder, target, params, view, beat)
        return code
    except KeyboardInterrupt:
        code, why = 130, "interrupted"
        raise
    except BaseException as error:
        why = f"{type(error).__name__}: {error}"[:300]
        raise
    finally:
        stopped = code in (4, 130)
        beat.end(None if stopped else code, "stopped" if stopped else "ended", "interrupted" if stopped else why)


def quiet_kind(args) -> bool:
    """Whether the play may be a measurement the machine must be quiet for: a --measure or a --driver session, though
    a driver its launch declares functional is none (``needs_quiet``)."""
    return bool(args.measure or args.driver)


def needs_quiet(kind: str, doc: dict, driver: str | None) -> bool:
    """Whether a session is a measurement: a measure, and a driver its launch does not declare functional."""
    from wb_lab.run import functional
    return kind == "measure" or kind == "driver" and not functional(doc, driver)


def register(job: str, session: str, session_folder: Path | None, args, client=None):
    """The play's activity (``p_...``), registered with the daemon and beaten from a thread until the play ends:
    ``wb jobs`` lists it, ``wb job``, ``wb logs`` and ``wb cancel`` take its id. A play whose daemon does not answer
    runs anyway and says so once, unless it may have to claim a quiet machine (``quiet_kind``): wb play refuses the one
    that does."""
    from .activity import Beat, this_host
    from .client import caller
    from .verbs import started_at
    kind = "measure" if args.measure else "tour" if args.tour else "driver" if args.driver else "open"
    words = sys.argv[sys.argv.index("play"):] if "play" in sys.argv[1:] else ["play"] + (
        [args.target] if args.target else [])
    fields = {"kind": "play", "words": words, "cwd": os.getcwd(), "host": this_host(), "pid": os.getpid(),
              "pid_started": started_at(os.getpid()), "gpu": True, "session": session,
              "note": f"{kind} session {session}", "output": str(session_folder) if session_folder else None,
              "caller": caller()}
    beat = Beat(job, {k: v for k, v in fields.items() if v is not None}, **({"client": client} if client else {}))
    if not beat.start() and not quiet_kind(args):
        say("the daemon is not reachable: this play is not listed in wb jobs")
    return beat


class Overtaken(Exception):
    """Why a quiet play that lent the lease cannot keep its claim on a quiet machine meanwhile."""


def quiet_turn(leases, lock: Path, coordination: Path | None, beat, *, note: str, job: str, lane: str,
               cancelled: threading.Event, parent: str | None = None, poll: float = 1.0) -> tuple[tuple, float]:
    """The GPU lease and a quiet machine, both held: answers what ``lease.acquire`` does, and how long the machine took
    to become quiet.

    The lease comes first, in the play's turn like any other's, and the claim on a quiet machine is made only under
    it: a claim holds every new job back, so it never waits for another play's game. The claim is granted once the jobs
    running here have ended, and one of those may be waiting for the lease itself: the lease then goes to that job
    first (``lends``), while the play keeps its place ahead of every later taker. No new job starts meanwhile, so
    there are only so many to lend to, and the turn comes back.

    A claim that cannot be kept is handed back, and the play starts over at its old place: when a taker it did not
    lend to gets the lease (one that passes a waiter after ``lease.PASS_AFTER``), and when the claim was lost or the
    daemon does not answer for a minute, so a lease nobody plays under is not kept from others. ``parent`` is
    the job this play runs under (WB_JOB), which the scheduler leaves out with its ancestors."""
    mine, held, said = time.time(), None, None

    def take(**more):
        return leases.acquire(lock, coordination, note=note, job=job, cancelled=cancelled, lane_name=lane, poll=poll,
                              report=lambda why: say(f"lease: {why}"), quiet=True, since=mine, **more)

    def borrowers(row: dict | None) -> list[str]:
        """The lanes of what the claim waits for: running jobs, and a play that holds a claim without the lease (one
        of a release that claimed first)."""
        row = row or {}
        jobs = {*(row.get("waiting_on") or []), *filter(None, [row.get("held_by")])}
        return [name for name in leases.lanes_of(coordination, jobs) if name != lane]

    try:
        while True:
            held = take()
            asked = time.monotonic()
            row, lent, back = beat.claim(parent), set(), None

            def lends(holder: str | None) -> list[str]:
                names = borrowers(beat.beat())
                if beat.check():
                    raise Overtaken(beat.lost)
                lent.update(names)  # a job may have ended while its lane still lets the lease go
                if holder and holder != lane and holder not in lent:
                    raise Overtaken(f"{holder} took the GPU lease")
                return names
            while back is None:
                if cancelled.is_set():
                    raise InterruptedError("cancelled while waiting for a quiet machine")
                if row and row.get("granted"):
                    row = beat.beat(state="running")
                    if row and row.get("granted") and not beat.check():
                        waited = time.monotonic() - asked
                        say(f"quiet machine: granted after {waited:.0f} s; no new job starts until this play ends")
                        return held, waited
                if beat.check():
                    back = beat.lost
                    break
                first = borrowers(row)
                if first:
                    say(f"the GPU lease goes to {', '.join(first)} first: this play waits for its job to end")
                    leases.release(held[0], held[1], coordination, clean=True)  # no game ran under it
                    held = None
                    try:
                        held = take(lends=lends)
                    except Overtaken as error:
                        back = str(error)
                        break
                    row = beat.beat()
                    continue
                jobs = list((row or {}).get("waiting_on") or [])
                if row is None:
                    why = "the daemon does not answer; waiting for it"
                elif jobs:
                    why = f"{len(jobs)} job{'' if len(jobs) == 1 else 's'} still running ({', '.join(jobs)})"
                elif row.get("held_by"):
                    why = f"{row['held_by']} holds it (another measurement)"
                else:
                    why = said  # the dispatcher has not looked at the claim yet
                if why and why != said:
                    say(f"waiting for a quiet machine: {why}")
                    said = why
                cancelled.wait(poll)
                row = beat.beat()
            say(f"quiet is handed back: {back}; this play takes its turn again")
            if held is not None:
                leases.release(held[0], held[1], coordination, clean=True)
                held = None
            while not beat.withdraw():
                if cancelled.is_set():
                    raise InterruptedError("cancelled while handing the quiet machine back")
                cancelled.wait(poll)
            said = None
    except BaseException:
        if held is not None:
            leases.release(held[0], held[1], coordination, clean=True)
        raise


def quiet_record(record: dict, beat, waited: float | None, kind: str) -> list[str]:
    """Writes the play's claim into a session record's ``quiet`` (held, by, waited_s, overlapped, and why it may not
    have held), and answers the problems that make a measure a finding: a job that overlapped it, or a claim lost on
    the way. A measure with either is not evidence."""
    row = beat.beat() or beat.row or {}
    lost = beat.check()
    overlapped = list(row.get("overlapped") or [])
    quiet = {"held": lost is None, "by": "play", "waited_s": round(waited or 0.0, 1), "overlapped": overlapped}
    if lost:
        quiet["lost"] = lost
    record["quiet"] = quiet
    problems = []
    if overlapped:
        problems.append(f"quiet: {', '.join(overlapped)} ran on this machine during the session")
    if lost:
        problems.append(f"quiet: the claim on a quiet machine may not have held throughout: {lost}")
    if kind == "measure" and problems:
        record["evidence"] = False
        record["not_evidence"] = list(record.get("not_evidence") or []) + problems
        return problems
    return []


def _play(args, host: Host, t0: float, session: str, job: str, folder: Path, target: dict, params: dict,
          view: dict, beat=None) -> int:
    """The launch resolved, the instance held, and the session played: wb play once its activity is registered."""
    from wb_core.module import EnvironmentProblem, ParamError
    from wb_lab import instance as instances
    try:
        if args.from_file:
            launch = Path(args.from_file).resolve()
            say(f"launch {launch} (replayed as it is; nothing resolved)")
            doc = json.loads(launch.read_text(encoding="utf-8"))
            top = replay_root(doc) if args.driver else None
        else:
            launch, top = resolve_launch(host, target, job, folder, rebuild=not args.no_rebuild,
                                         given=getattr(args, "stand_in", None), driver=bool(args.driver))
            doc = json.loads(launch.read_text(encoding="utf-8"))
        if args.driver:
            from .workspace import git
            root = driver_root(doc, top, git(top, "rev-parse", "HEAD", check=False) if top else None,
                               export=lambda d: export_driver_tree(host.lab_home, d))
    except (ParamError, EnvironmentProblem, ValueError, OSError) as error:
        say(f"refused: {error}")
        return 2 if isinstance(error, (ParamError, ValueError)) else 3
    if args.driver and beat is not None and not beat.known:
        if needs_quiet("driver", doc, args.driver):
            say("refused: cannot claim a quiet machine: the daemon is not reachable (wb up)")
            return 3
        say("the daemon is not reachable: this play is not listed in wb jobs")
    name = args.name or f"{doc['project']}-{doc['launch']}".lower()
    kind = "measure" if args.measure else "tour" if args.tour else "driver" if args.driver else "open"
    run_params = {"instance": name, "kind": kind, "session": session, "jvm": list(args.jvm or []), "view": view,
                  "edits": list(args.edit or []), "window": args.window or "", "debug": args.debug or "",
                  "fresh_world": bool(args.fresh_world), "keep_world": bool(getattr(args, "keep_world", False)),
                  "no_rebuild": bool(args.no_rebuild),
                  "desktop": getattr(args, "desktop", None) or ""}
    if args.tour:
        run_params["tour"] = str(Path(args.tour).resolve())
    if args.measure:
        run_params["launch"] = str(launch)
    if args.driver:
        run_params["driver"] = args.driver
        run_params["driver_root"] = str(root)
        run_params["driver_args"] = [str(word) for word in getattr(args, "driver_args", None) or []]
    ctx = host.context(job, "lab.run", run_params, folder / "run")
    lab_root = instances._lab_root(ctx, instances.Machine())
    if not instances.NAME.match(name):
        say(f"refused: --name {name!r} is not a lowercase instance name (letters, digits, . _ -)")
        return 2
    holding = instances.hold(lab_root, name, f"wb play {doc['project']}:{doc['launch']} session {session}",
                             retry=f"play again once it ends, or pass --name {name}-2 (an instance of its own)")
    try:  # the instance is this play's from its build to its session's end
        holding.__enter__()
    except instances.InstanceBusy as error:
        say(f"refused: {error}")
        return 3
    try:
        return _session(args, host, ctx, job, launch, name, doc, kind, session, run_params, params, folder, t0, beat)
    finally:
        holding.__exit__(None, None, None)


def _session(args, host: Host, ctx, job: str, launch: Path, name: str, doc: dict, kind: str, session: str,
             run_params: dict, params: dict, folder: Path, t0: float, beat=None) -> int:
    """The instance built and the session played, under the instance's hold wb play took."""
    from wb_core.module import EnvironmentProblem, ParamError
    from wb_lab import instance as instances
    from wb_lab import run as runs
    from wb_lab.store import StoreError
    sessions = runs.sessions_root(ctx)
    lab_root = instances._lab_root(ctx, instances.Machine())
    print(f"job       {job}")
    print(f"launch    {launch}")
    print(f"instance  {lab_root / name}")
    print(f"session   {session}  ({kind}" + (", hidden desktop" if run_params["desktop"] else "")
          + f"; wb session show {session})", flush=True)
    print(f"folder    {sessions / session}", flush=True)
    if kind == "open":
        print(f"reach     wb session console {session} \"<line>\" | send {session} ACTION [JSON] | close {session}  "
              "(close ends the session)", flush=True)
    if run_params.get("driver_args"):
        print(f"driver    {args.driver} -- {' '.join(run_params['driver_args'])}", flush=True)
    try:
        built = instances.build(host.context(job, "lab.build", {}, folder / "build"), str(launch), name,
                                params=params, configure=str(Path(args.configure).resolve()) if args.configure else None,
                                replace=True)  # a changed launch replaces the instance; its world is kept first
    except (ParamError, EnvironmentProblem) as error:
        say(f"refused: {error}")
        return 2 if isinstance(error, ParamError) else 3
    except StoreError as error:  # the folder was made by something that does not ask for the name
        say(f"refused: instance {name}: {error}; play again once it ends, or pass --name {name}-2")
        return 3
    how = "built from a new template" if built["built"] else "reused" if built["reused"] else "made from the template"
    say(f"instance {name}: {how} {built['template']}")
    stop = threading.Event()
    # A person at a terminal sees the game's consoles; an open or tour session whose output is read later (a verb
    # under wb mcp) leaves them in the session folder, so its answer holds only what wb says.
    streamed = kind == "driver" or stream_consoles()
    tails = [threading.Thread(target=tail, args=(sessions / session / f"{side}-console.log", side, stop),
                              daemon=True) for side in ("server", "client")] if streamed else []
    if not streamed:
        say(f"consoles: {sessions / session / 'server-console.log'} and client-console.log beside it (not "
            "streamed here)")
    for thread in tails:
        thread.start()
    lane = f"play-{session}"
    asked = time.monotonic()
    cancelled = threading.Event()
    held = None
    quiet = beat is not None and needs_quiet(kind, doc, getattr(args, "driver", None))
    waited = None
    clean = False
    try:
        note = f"wb play {doc['project']}:{doc['launch']} {kind}"
        if quiet:
            parent = os.environ.get("WB_JOB") or ""
            held, waited = quiet_turn(host.lease, host.lock, host.coordination, beat, note=note, job=job, lane=lane,
                                      cancelled=cancelled, parent=parent if parent.startswith("j_") else None)
        else:
            held = host.lease.acquire(host.lock, host.coordination, note=note, job=job, cancelled=cancelled,
                                      lane_name=lane, report=lambda why: say(f"lease: {why}"), poll=1.0)
        lease_wait = time.monotonic() - asked
        token = held[2]
        for name_ in ["WB_TURN_TOKEN", *host.aliases["token"]]:
            os.environ[name_] = token
        for name_ in ["WB_TURN_LANE", *host.aliases["lane"]]:
            os.environ[name_] = lane
        began = time.monotonic()
        # Only a session no person can be at may give up the card while nobody uses it (wb_lab.idle has the rule).
        spare = kind == "open" and run_params["desktop"] == "hidden" and not attended()
        try:
            result = runs.run(ctx, **run_params, **({"waiting": lambda: host.lease.waiting(host.coordination, lane)}
                                                    if spare else {}))
            clean = result.get("clean_exit") is True
        except (ParamError, EnvironmentProblem) as error:
            say(f"refused: {error}")
            return 2 if isinstance(error, ParamError) else 3
    except (KeyboardInterrupt, InterruptedError):
        cancelled.set()
        say("interrupted")
        return 4
    finally:
        if held is not None:
            host.lease.release(held[0], held[1], host.coordination, clean)
        for name_ in ["WB_TURN_TOKEN", "WB_TURN_LANE", *host.aliases["token"], *host.aliases["lane"]]:
            os.environ.pop(name_, None)
        stop.set()
        for thread in tails:
            thread.join(2)
    record_path = Path(result["folder"]) / runs.SESSION
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if quiet:
        for problem in quiet_record(record, beat, waited, kind):
            ctx.finding(problem)
        runs.write_json(record_path, record)
    jvm = record["timings"].get("server_jvm")
    if jvm is not None:
        waits = "the wait for a quiet machine and the lease" if quiet else "the lease wait"
        print(f"timing    {began - t0 - lease_wait + jvm:.2f} s from wb play to the server's JVM start: resolve and "
              f"build {asked - t0:.2f} s, the session's receipt check {record['timings'].get('verified', 0):.2f} s "
              f"({waits}, {lease_wait:.2f} s, not counted)")
    if quiet:
        q = record["quiet"]
        print(f"quiet     held by the play after a {q['waited_s']:g} s wait" if q["held"] and not q["overlapped"] else
              f"quiet     not held throughout: {'; '.join(filter(None, [q.get('lost'), ', '.join(q['overlapped'])]))}")
    world = record.get("world")
    if world:
        print(f"world     {world['from']}" + (f" {world['label']}" if world.get("label") else "")
              + (f"; written by {str(world.get('written_by'))[:12]}, not this build" if world.get("writer_mismatch")
                 else "")
              + (f"; kept as {world['kept']}" if world.get("kept") else ""))
        if world.get("hint"):
            print(f"  note    {world['hint']}")
            if world.get("set_aside") or "keep_world" in world["hint"]:
                again = "wb play" + "".join(f" {flag}{value}" for flag, value in (
                    ("", args.target), ("--from ", args.from_file), ("--name ", args.name)) if value)
                print(f"  next    {again} --keep-world")
    if record.get("released"):
        from wb_lab import idle
        print(f"released  {idle.released_text(record)}")
    failure = record.get("failure")
    if failure:
        print(f"FAILED    {failure['summary']}")
        if failure.get("line"):
            print(f"  line    {failure['line']}")
        if failure.get("crash_report"):
            print(f"  crash   {failure['crash_report']}")
        print(f"  next    {failure['next']}")
        return 1
    if record.get("tour"):
        print(f"tour      {record['tour']['captured']} of {record['tour']['views']} views captured: "
              f"{record['tour']['folder']}")
    if record.get("debug"):
        print(f"debug     attach with {record['debug']['attach']} (not evidence)")
    print(f"ok        session {session} {record['state']}; {Path(result['folder']) / runs.SESSION}")
    return 0 if ctx.outcome == "ok" else 1
