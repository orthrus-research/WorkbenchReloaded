"""``wb set``: the Set itself, shown, and edited one landing at a time.

    wb set [show]                                       the Set's lines against their branches, its holds, third
                                                        entries, platform and doctor.exempt entries, open landings, and
                                                        the projects not yet converted
    wb set hold add <project>[:<artifact>][@<consumer>] <ref> --file F --source S --reason R
                                                        keep one artifact on another commit, with seeded bytes
    wb set hold drop <name> ...                         remove holds
    wb set third add <name> <file> --source S --licence L --reason R [--mod-id M]
                                                        a third-party JAR with no Maven publication
    wb set third add <name> <group:artifact:version> --repository URL --sha256 KIND[:CLASSIFIER]=SHA256 ...
                     [--licence L] [--mod-id M]         a third-party file from a Maven repository
    wb set platform <key>=<value> ...                   move platform values
    wb set doctor-exempt add <project>:<glob> ... --reason R
    wb set doctor-exempt drop <project>:<glob> ...      paths wb doctor --migration leaves alone

``wb land`` moves projects' lines; ``wb set`` makes the Set's other edits. Each edit is one landing through wb land's
Lander, so it is what a landing is: lock ``set``, the Set gate, the consumers it reaches checked against the would-be
set, one Set commit, and a lander's alone where ``[modules.ci] landers`` is set. ``--dry`` validates and composes and
publishes nothing; a caller the landers list does not hold is refused even that, before anything is seeded, since
each of these edits changes the Store or the Set.

A third entry's file goes in by ``wb store add``'s seeding step (the Store keeps it by SHA-256 with where it came from
and why), is put in its drop folder (``<out>/third/<name>/``, the one JAR set.land reads), and the landing names it.
A JAR already there whose bytes the Store holds seeded is replaced, and one it does not hold is refused, so no bytes
are lost. A hold's file is seeded the same way, as its landing begins. ``<ref>`` of a hold is read in its project's
repository (a full commit needs no repository)."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

from .workspace import Workspace, WorkspaceError, git

HELP = ("the Set itself: its view, and its holds, third entries, platform and doctor.exempt entries, each "
        "changed by one landing")
FULL = re.compile(r"[0-9a-f]{40}")
COORDINATE = re.compile(r"[^:\s]+:[^:\s]+:[^:\s]+")
THIRD_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")  # set.land's rule for a third entry's name
THIRD_DIR = "third"  # beside the Store: <out>/third/<name>/ holds the one JAR a third entry without a coordinate is


def _say(text: str):
    print(f"wb set: {text}", file=sys.stderr)


def parser(p: argparse.ArgumentParser):
    """``wb set``'s words, under the verb cli.py adds."""
    actions = p.add_subparsers(dest="action", metavar="show|hold|third|platform|doctor-exempt")

    def leaf(group, name: str, help_text: str, edit: str, dry: bool = True) -> argparse.ArgumentParser:
        q = group.add_parser(name, help=help_text)
        q.set_defaults(edit=edit)
        q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)  # also before the action
        if dry:
            q.add_argument("--dry", action="store_true",
                           help="validate and compose only; publish nothing. Where landers are named, a "
                                "lander's alone: the edit changes the Store or the Set")
        return q

    leaf(actions, "show", "the Set: its lines, holds, third entries, platform, doctor.exempt entries and open "
                          "landings", "show", dry=False)
    hold = actions.add_parser("hold", help="keep one artifact on another commit, or stop").add_subparsers(
        dest="how", required=True, metavar="add|drop")
    q = leaf(hold, "add", "keep one artifact (or one consumer's view of a project) on another commit, with "
                          "seeded bytes", "hold-add")
    q.add_argument("name", metavar="PROJECT[:ARTIFACT][@CONSUMER]")
    q.add_argument("ref", metavar="REF", help="the commit the bytes were built from, read in the project's repository")
    q.add_argument("--file", required=True, help="the bytes")
    q.add_argument("--source", required=True, help="where the bytes came from (a URL or a backup)")
    q.add_argument("--reason", required=True, help="why they are held")
    q = leaf(hold, "drop", "remove holds", "hold-drop")
    q.add_argument("names", nargs="+", metavar="NAME")
    third = actions.add_parser("third", help="a third-party file in the Set").add_subparsers(
        dest="how", required=True, metavar="add")
    q = leaf(third, "add", "land a third entry: a JAR seeded into the Store, or a Maven coordinate", "third-add")
    q.add_argument("name", metavar="NAME", help="the entry's name: lowercase letters, digits, '.', '_' and '-'")
    q.add_argument("what", metavar="FILE|GROUP:ARTIFACT:VERSION",
                   help="a JAR here, or the Maven coordinate of one in --repository")
    q.add_argument("--source", help="a file: where it came from")
    q.add_argument("--reason", help="a file: why it is seeded rather than fetched")
    q.add_argument("--repository", help="a coordinate: the Maven repository's URL")
    q.add_argument("--sha256", action="append", metavar="KIND[:CLASSIFIER]=SHA256",
                   help="a coordinate: a file and the SHA-256 it must have (runtime=..., dev:dev=...; repeatable)")
    q.add_argument("--licence", help="its licence (SPDX id); a file needs one")
    q.add_argument("--mod-id", help="the mod id it loads as")
    q = leaf(actions, "platform", "move platform values (Java, JDK builds, Gradle, Cleanroom)", "platform")
    q.add_argument("values", nargs="+", metavar="KEY=VALUE")
    exempt = actions.add_parser("doctor-exempt", help="paths wb doctor --migration leaves alone").add_subparsers(
        dest="how", required=True, metavar="add|drop")
    q = leaf(exempt, "add", "a path glob in a project's tree that wb doctor --migration leaves alone, such as "
                            "recorded evidence (the project '*' is every project)", "exempt-add")
    q.add_argument("keys", nargs="+", metavar="PROJECT:GLOB")
    q.add_argument("--reason", required=True, help="why the doctor leaves the paths alone")
    q = leaf(exempt, "drop", "remove doctor.exempt entries", "exempt-drop")
    q.add_argument("keys", nargs="+", metavar="PROJECT:GLOB")


# -- the edits: each answers Lander.land's arguments, asked of Lander.editing before anything is seeded ------------

def _hold_add(workspace: Workspace, lander, args) -> dict:
    project = re.split(r"[:@]", args.name)[0]
    commit = args.ref
    if not FULL.fullmatch(commit):
        found = workspace.projects().get(project)
        if found is None or not found.repo.is_dir():
            raise WorkspaceError(f"{args.ref}: {project} is not a project here, so name the commit in full")
        commit = git(found.repo, "rev-parse", "--verify", f"{args.ref}^{{commit}}")
    if not Path(args.file).is_file():
        raise WorkspaceError(f"hold {args.name}: no file at {args.file}")
    lander.editing("wb set hold add", args.dry)
    return {"holds": {args.name: {"file": args.file, "commit": commit, "reason": args.reason, "source": args.source}}}


def _hold_drop(workspace: Workspace, lander, args) -> dict:
    lander.editing("wb set hold drop", args.dry)
    return {"drop_holds": list(args.names)}


def _third_add(workspace: Workspace, lander, args) -> dict:
    name, what = args.name, args.what
    if not THIRD_NAME.fullmatch(name):
        raise WorkspaceError(f"third {name}: a name is lowercase letters, digits, '.', '_' and '-'")
    extra = {"licence": args.licence or "", "mod_id": args.mod_id or ""}
    if Path(what).is_file():
        if args.repository or args.sha256:
            raise WorkspaceError("--repository and --sha256 are a coordinate's; a file is hashed as it is seeded")
        if not (args.source and args.licence and args.reason):
            raise WorkspaceError(f"third {name}: a file needs --source (where it came from), --licence and --reason "
                                 "(why it is seeded rather than fetched)")
        lander.editing("wb set third add", args.dry)
        digest = _place(workspace, lander, name, Path(what), args.source, args.reason)
        return {"third": {name: {"source": args.source, "sha256": digest, **extra}}}
    if not COORDINATE.fullmatch(what):
        raise WorkspaceError(f"third {name}: {what} is neither a file here nor a Maven coordinate "
                             "group:artifact:version")
    if args.source or args.reason:
        raise WorkspaceError("--source and --reason are a file's; a coordinate comes from --repository")
    files = {}
    for item in args.sha256 or []:
        kind, sep, digest = item.partition("=")
        kind, _, classifier = kind.partition(":")
        if not sep or not kind or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise WorkspaceError(f"--sha256 {item!r}: KIND[:CLASSIFIER]=SHA256")
        files[kind] = {"sha256": digest.lower(), **({"classifier": classifier} if classifier else {})}
    if not (args.repository and files):
        raise WorkspaceError(f"third {name}: a coordinate needs --repository and at least one --sha256")
    lander.editing("wb set third add", args.dry)
    return {"third": {name: {"module": what, "repository": args.repository, "files": files, **extra}}}


def _place(workspace: Workspace, lander, name: str, file: Path, source: str, reason: str) -> str:
    """Seeds ``file`` (wb store add's step) and puts it in the entry's drop folder as its one JAR; answers its
    SHA-256. A JAR there already whose bytes the Store holds seeded is replaced; one it does not is refused."""
    from wb_core import artifacts
    from . import store
    if file.suffix != ".jar":
        raise WorkspaceError(f"third {name}: {file.name} is not a JAR (set.land takes the one *.jar of its folder)")
    note = store.add(workspace, file, f"third:{name}", source, reason)
    folder = lander.store.parent / THIRD_DIR / name
    target = folder / file.name
    for other in sorted(folder.glob("*.jar")) if folder.is_dir() else []:
        if other.resolve() == file.resolve():
            continue
        digest = artifacts.sha256(other)
        if other == target and digest == note["sha256"]:
            continue
        if not (lander.store / "seeded" / f"{digest}.json").is_file():
            raise WorkspaceError(f"third {name}: {other} is there already and the Store does not hold its bytes: "
                                 "seed them (wb store add) or move the file away, then wb set third add again")
        other.unlink()
        _say(f"third {name}: {other.name} left {folder} (its bytes stay in the Store, {digest[:12]})")
    folder.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        shutil.copyfile(file, target)
    return note["sha256"]


def _platform(workspace: Workspace, lander, args) -> dict:
    platform = {}
    for item in args.values:
        key, sep, value = item.removeprefix("platform.").partition("=")
        if not sep or not key or not value:
            raise WorkspaceError(f"{item!r}: a platform move is <key>=<value>")
        platform[key] = value
    lander.editing("wb set platform", args.dry)
    return {"platform": platform}


def _exempt_add(workspace: Workspace, lander, args) -> dict:
    lander.editing("wb set doctor-exempt add", args.dry)
    return {"doctor_exempt": {key: args.reason for key in args.keys}}


def _exempt_drop(workspace: Workspace, lander, args) -> dict:
    lander.editing("wb set doctor-exempt drop", args.dry)
    return {"doctor_unexempt": list(args.keys)}


EDITS = {"hold-add": _hold_add, "hold-drop": _hold_drop, "third-add": _third_add, "platform": _platform,
         "exempt-add": _exempt_add, "exempt-drop": _exempt_drop}


# -- the view -----------------------------------------------------------------------------------------------------

def show(workspace: Workspace, as_json: bool) -> int:
    from wb_core import setfile

    from . import setview
    home = workspace.set_home()
    if home is None:
        raise WorkspaceError("no Set on this machine: set [workspace] set to the Set's bare home")
    data = setview._set(workspace)
    if as_json:
        revision = git(home, "rev-parse", "--verify", "-q", "refs/heads/main", check=False)
        print(json.dumps({"revision": revision, "set": data}, indent=1))
        return 0
    for line in setview.report(workspace):
        print(line)
    third, platform = data.get("third") or {}, data.get("platform") or {}
    exempt = setfile.exempt_entries(data)  # a bare glob is an entry too: every project's, with no reason
    if third:
        print("third entries:")
        for name, entry in sorted(third.items()):
            what = entry.get("module") or entry.get("file") or "?"
            digests = entry.get("files") or ({"runtime": entry["sha256"]} if entry.get("sha256") else {})
            print(f"  {name} {what}: " + (", ".join(f"{k} {str(d)[:12]}" for k, d in sorted(digests.items()))
                                          or "no file"))
    if platform:
        print("platform:")
        for key, value in sorted(platform.items()):
            shown = value if isinstance(value, (str, int, float)) else json.dumps(value, sort_keys=True)
            print(f"  {key} = {str(shown)[:100]}")
    if exempt:
        print("doctor.exempt:")
        for entry, word in zip(exempt, setfile.exempt_shown(data)):
            print(f"  {word} since {entry.get('since', '?')}: {entry['reason']}" if entry.get("reason")
                  else f"  {word}: every project's, with no reason")
    return 0


def main(args) -> int:
    from . import land
    from .cli import _client
    edit = getattr(args, "edit", None) or "show"
    as_json = bool(getattr(args, "json", False))
    try:
        workspace = Workspace()
        if edit == "show":
            return show(workspace, as_json)
        lander = land.Lander(workspace, _client(), say=_say)
        result = lander.land({}, dry=args.dry, **EDITS[edit](workspace, lander, args))
    except WorkspaceError as error:
        _say(str(error))
        return 2
    return land.report(workspace, result, as_json, True, say=_say)
