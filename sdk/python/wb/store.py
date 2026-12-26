"""``wb store``: what CI built, on the host.

    wb store [show] [<project>] [<ref>]                what the Store holds for a project at a commit (default:
                                                       where you stand, at HEAD)
    wb store path <project> <ref> <artifact>           the kept file's path, re-hashed first (for a script or a launcher)
    wb store add <file> --as <label> --source <where> --reason <why>
                                                       keep bytes no container can build, with where they came from

The first word is the action: ``show`` (also a bare ``wb store``), ``path`` or ``add``; any other first word is
refused, naming the actions and ``wb store show <word>`` for a project of that name. A project named ``add`` or
``path`` is shown by ``wb store show <name>``.

``wb store add`` is the one seeding step: bytes the Store keeps by SHA-256 with a note of where they came from and why.
``wb set third add <name> <file>`` builds on it (it seeds the file so, then lands the third entry that names it), and
a hold's bytes are seeded the same way by ``wb set hold add``.

A tree whose bytes depend on the set has a build under each set identity it was built under; ``wb store`` lists the
ones whose files are not the first build's, and ``wb store path`` gives the first build's file (a Set line names the
bytes it carries by SHA-256).

The Store is <out>/store, under [paths] out in machine config (the rw root, so the host reads it)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .workspace import Workspace, WorkspaceError, git


def _root(workspace: Workspace) -> Path:
    root = workspace.store_root()
    if root is None:
        raise WorkspaceError("[paths] out is not set, so the host cannot read the Store (<out>/store)")
    return root


def _pins(workspace: Workspace) -> Path | None:
    return workspace.folder("pin_cache")


def _resolve(workspace: Workspace, project: str | None, ref: str | None):
    from wb_core import artifacts
    if project:
        projects = workspace.projects()
        if project not in projects:
            raise WorkspaceError(f"unknown project {project} (registered: {', '.join(sorted(projects))})")
        found, where = projects[project], projects[project].repo
    else:
        found, where = workspace.project_for(Path.cwd())
    commit = git(where, "rev-parse", "--verify", f"{ref or 'HEAD'}^{{commit}}")
    tree = git(where, "rev-parse", f"{commit}^{{tree}}")
    return found, commit, tree, artifacts.find(_root(workspace), found.name, tree)


def missing(project: str, commit: str, tree: str, name: str, index: dict | None) -> str:
    """Why ``wb store path`` has no path: the names the Store holds at that commit when it holds any (the name asked
    for is wrong, and checks would not make it), or that nothing was built there yet."""
    held = sorted((index or {}).get("artifacts") or {})
    where = f"{project} at {commit[:12]} (tree {tree[:12]})"
    if held:
        return f"the Store has no {name} of {where}; it holds {', '.join(held)}"
    return f"the Store has nothing of {where}: run its checks there (wb check)"


def builds_text(index: dict) -> list[str]:
    """Lines for each build of the tree, under a set identity, whose files are not the first build's: a build whose
    bytes depend on the set (a manifest naming the platform's digest) has other files under another set."""
    first = {name: item["sha256"] for name, item in (index.get("artifacts") or {}).items()}
    out = []
    for identity, build in sorted((index.get("builds") or {}).items()):
        other = {n: i for n, i in (build.get("artifacts") or {}).items() if first.get(n) != i["sha256"]}
        if not other:
            continue
        sets = ", ".join(r[:12] for r in build.get("sets") or []) or "an unrecorded set"
        out.append(f"  under set {sets} (identity {identity[:12]}):")
        out += [f"    {n}  {i['sha256']}  from {i.get('job')} in run {i.get('run')}" for n, i in sorted(other.items())]
    return out


ACTIONS = ("show", "path", "add")


def add(workspace: Workspace, file: Path, label: str, source: str, reason: str) -> dict:
    """The one seeding step (``wb store add``): ``file``'s bytes kept in the Store by SHA-256, with a note of what
    they are, where they came from and why; answers the note."""
    from wb_core import artifacts
    if not file.is_file():
        raise WorkspaceError(f"no file at {file}")
    return artifacts.seed(_root(workspace), file, label, source, reason, _pins(workspace))


def _action(workspace: Workspace, args) -> tuple[str, list[str]]:
    """The action and its words; a first word that is no action is refused, naming the actions."""
    names = list(args.names)
    if args.action is None:
        return "show", names
    if args.action not in ACTIONS:
        raise WorkspaceError(f"{args.action} is no action of wb store ({', '.join(ACTIONS)}); a project's Store is "
                             f"wb store show {' '.join([args.action, *names])}")
    if args.action in ("add", "path") and args.action in workspace.projects():
        print(f"wb: a project is named {args.action}, and wb store {args.action} is the action: its Store is "
              f"wb store show {args.action}", file=sys.stderr)
    return args.action, names


def main(args) -> int:
    from wb_core import artifacts
    try:
        workspace = Workspace()
        action, names = _action(workspace, args)
        if action != "add" and (args.label or args.source or args.reason):
            raise WorkspaceError("--as, --source and --reason are wb store add's")
        if action == "add":
            if not (len(names) == 1 and args.label and args.source and args.reason):
                raise WorkspaceError("wb store add <file> --as <project:artifact@commit> --source <where> --reason <why>")
            note = add(workspace, Path(names[0]), args.label, args.source, args.reason)
            print(json.dumps(note, indent=1) if args.json else f"kept {note['name']} {note['sha256']} as {note['as']}")
            return 0
        if action == "path":
            if len(names) != 3:
                raise WorkspaceError("wb store path <project> <ref> <artifact>")
            project, ref, name = names
            _, commit, tree, index = _resolve(workspace, project, ref)
            item = (index or {}).get("artifacts", {}).get(name)
            if not item:
                raise WorkspaceError(missing(project, commit, tree, name, index))
            print(artifacts.path_of(_root(workspace), item["sha256"], name))
            return 0
        if len(names) > 2:
            raise WorkspaceError("wb store show [<project>] [<ref>]")
        project, commit, tree, index = _resolve(workspace, names[0] if names else None, names[1] if len(names) > 1
                                                else None)
        if args.json:
            print(json.dumps({"project": project.name, "commit": commit, "tree": tree, "index": index}, indent=1))
            return 0 if index else 1
        if not index:
            print(f"{project.name} at {commit[:12]} (tree {tree[:12]}): nothing in the Store; run its checks there "
                  "(wb check)")
            return 1
        print(f"{project.name} at {commit[:12]} (tree {tree[:12]}):")
        for name, item in sorted(index["artifacts"].items()):
            print(f"  {name}  {item['sha256']}  {item.get('bytes') or '?'} bytes  from {item['job']} in run {item['run']}")
        for line in builds_text(index):
            print(line)
        for disagreement in index.get("disagreements") or []:
            print(f"  ! {disagreement['name']}: another build of this tree made {disagreement['other'][:12]}"
                  + (" under the same set identity" if disagreement.get("identity") else ""))
        return 0
    except (WorkspaceError, artifacts.StoreError, OSError) as error:
        print(f"wb: {error}", file=sys.stderr)
        return 2
