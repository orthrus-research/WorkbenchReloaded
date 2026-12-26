"""The .set file: the one set revision a worktree builds against.

``.set`` ({set, label, created}) sits untracked at a worktree's top, or once at a Work folder for all its members. It
is written by the first wb verb run in a folder that has none (the head, and the verb says so), and moved only by
``wb work sync`` and by a successful ``wb land`` from that folder. Nobody else's landing changes what a worktree
resolves. A folder is behind when its revision is not the head of this machine's Set; every verb says so first:

    set 3f2a91c, 2 behind (cubature, orthlib moved; read from <folder>/.set): wb work sync

A worktree another tool made and keeps (a worktree manager's) joins a Work in place, by ``wb work link``: its
``.set`` is then a reference, {work: <the Work's folder>}, which ``find`` follows to the Work's own file, and the Work's file
lists it under ``linked``. A reference whose Work is gone, or no longer lists it, is refused with the fix; it is never
passed over for a ``.set`` further up.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from .workspace import Workspace, WorkspaceError, common_dir, git

NAME = ".set"


def _say(text: str):
    print(f"wb: {text}", file=sys.stderr)


class DanglingReference(WorkspaceError, ValueError):
    """A ``.set`` reference that names no Work which lists it: a verb stops on it rather than read another file."""


def read(path: Path) -> dict | None:
    """What a .set file says, or None when it cannot be read as one (a revision, or a reference to a Work)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("set"), str) or "work" in data:
        return data
    return None


def follow(path: Path, data: dict) -> tuple[Path, dict]:
    """The Work's own .set a reference at ``path`` names, with what it says; a reference whose Work is gone, or does
    not list the worktree, is refused, naming both fixes."""
    work = data.get("work")
    top = path.parent
    fix = f"wb work link --as <work> {top} to join a Work again, or wb work unlink {top}"
    if not isinstance(work, str) or not work:
        raise DanglingReference(f"{path} is a reference to a Work but names none: {fix}")
    own = Path(work) / NAME
    found = read(own) if own.is_file() else None
    if found is None or not isinstance(found.get("set"), str):
        raise DanglingReference(f"{path} names the Work {work}, which is gone (finished, or removed): {fix}")
    if str(top.resolve()) not in {str(Path(p).resolve()) for p in linked_paths(found)}:
        raise DanglingReference(f"{path} names the Work {work}, which does not list {top} among its members: {fix}")
    return own, found


def find(folder: Path) -> tuple[Path, dict] | None:
    """The nearest .set at or above ``folder``, with what it says. A reference is followed to its Work's file, and
    one that cannot be followed is refused (DanglingReference), not passed over for one further up."""
    for place in [folder, *folder.parents]:
        path = place / NAME
        if path.is_file():
            data = read(path)
            if data is None:
                continue
            if "work" in data and not isinstance(data.get("set"), str):
                return follow(path, data)
            return path, data
    return None


def reference(top: Path) -> Path | None:
    """The Work folder a worktree's own .set refers to, unchecked; None when its .set is none or not a reference."""
    data = read(top / NAME) if (top / NAME).is_file() else None
    if data is None or isinstance(data.get("set"), str) or not isinstance(data.get("work"), str):
        return None
    return Path(data["work"])


def linked_paths(data: dict) -> list[str]:
    """The worktrees a Work's .set lists as linked, as it records them."""
    listed = data.get("linked") or []
    return [str(p) for p in listed if isinstance(p, str) and p] if isinstance(listed, list) else []


def linked(folder: Path) -> list[Path]:
    """The worktrees a Work folder records as linked members, whether or not they are still there."""
    data = read(folder / NAME) if (folder / NAME).is_file() else None
    return [Path(p) for p in linked_paths(data or {})]


def members(folder: Path) -> list[Path]:
    """A Work folder's members: its subfolders that are worktrees (in place), then the worktrees linked to it that are
    still there and still refer to it. The one list every verb that reads a Work's members uses."""
    here = sorted(p for p in folder.iterdir() if p.is_dir() and (p / ".git").exists()) if folder.is_dir() else []
    away = [p for p in linked(folder) if (p / ".git").exists() and _refers(p, folder)]
    return here + sorted(away)


def _refers(top: Path, folder: Path) -> bool:
    work = reference(top)
    return work is not None and work.resolve() == folder.resolve()


def work_of(workspace: Workspace, folder: Path) -> Path | None:
    """The Work folder a worktree is a member of, in place or linked; None for a worktree in no Work. A linked
    worktree's reference is followed as find follows it, so one that cannot be is refused."""
    top = Path(git(folder, "rev-parse", "--show-toplevel"))
    home = home_of(workspace, folder)
    if home != top:
        return home
    path = top / NAME
    data = read(path) if path.is_file() else None
    if data is not None and "work" in data and not isinstance(data.get("set"), str):
        return follow(path, data)[0].parent
    return None


def home_of(workspace: Workspace, folder: Path) -> Path:
    """Where a folder's .set belongs: the Work folder when the worktree is a member of a Work, else its top."""
    from .work import work_root
    top = Path(git(folder, "rev-parse", "--show-toplevel"))
    try:
        root = work_root(workspace)
    except WorkspaceError:
        return top
    return top.parent if top.parent.parent.resolve() == root.resolve() else top


def write(place: Path, revision: str, label: str = "") -> Path:
    """Writes ``place``'s .set at ``revision``. A Work's list of linked members stays as it was (relink changes it)."""
    path = place / NAME
    listed = linked_paths(read(path) or {}) if path.is_file() else []
    data = {"set": revision, "label": label or os.environ.get("WB_CALLER", ""),
            "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if listed:
        data["linked"] = listed
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    _exclude(place)
    return path


def relink(folder: Path, add: list[Path] | None = None, drop: list[Path] | None = None) -> list[str]:
    """Adds worktrees to, or drops them from, the linked members a Work's .set lists, keeping everything else it
    says; answers the new list."""
    path = folder / NAME
    data = read(path) or {}
    gone = {str(p) for p in drop or []}
    listed = sorted({p for p in linked_paths(data) if p not in gone} | {str(p) for p in add or []})
    if listed:
        data["linked"] = listed
    else:
        data.pop("linked", None)
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    return listed


def write_reference(top: Path, work: Path) -> Path:
    """Makes a worktree's .set a reference to the Work in ``work``, kept out of its repository's status as any .set."""
    path = top / NAME
    path.write_text(json.dumps({"work": str(work), "created": time.strftime("%Y-%m-%dT%H:%M:%S")}) + "\n",
                    encoding="utf-8")
    _exclude(top)
    return path


def _exclude(place: Path):
    """Keeps /.set out of the repository's status: wb setup's line in info/exclude, added where it is missing."""
    try:
        common = common_dir(place)
    except Exception:
        return
    if common is None:
        return
    exclude = common / "info" / "exclude"
    try:
        lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.is_file() else []
        if "/.set" not in lines and ".set" not in lines:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with open(exclude, "a", encoding="utf-8") as handle:
                handle.write(("\n" if lines and lines[-1] else "") + "/.set\n")
    except OSError:
        pass


def head(workspace: Workspace) -> str | None:
    home = workspace.set_home()
    return git(home, "rev-parse", "--verify", "refs/heads/main", check=False) or None if home else None


def moved(workspace: Workspace, revision: str, newer: str) -> list[str]:
    """The projects whose lines differ between two revisions of the Set."""
    home = workspace.set_home()
    if home is None:
        return []
    old = json.loads(git(home, "show", f"{revision}:set.json") or "{}").get("projects") or {}
    new = json.loads(git(home, "show", f"{newer}:set.json") or "{}").get("projects") or {}
    return sorted(n for n in set(old) | set(new) if (old.get(n) or {}).get("commit") != (new.get(n) or {}).get("commit"))


def resolve(workspace: Workspace, folder: Path, *, say=_say) -> str | None:
    """This folder's revision, writing the head as its .set when it has none, and the line every verb prints first.
    None when this machine has no Set."""
    current = head(workspace)
    if current is None:
        return None
    found = find(folder)
    if found is None:
        place = home_of(workspace, folder)
        write(place, current)
        say(f"set {current[:7]} (head), written to {place / NAME}")
        return current
    revision = found[1]["set"]
    if revision == current:
        say(f"set {revision[:7]} (head)")
        return revision
    home = workspace.set_home()
    count = git(home, "rev-list", "--count", f"{revision}..{current}", check=False) or "?"
    names = moved(workspace, revision, current)
    say(f"set {revision[:7]}, {count} behind ({', '.join(names) or 'nothing'} moved; read from {found[0]}): "
        "wb work sync")
    return revision


def sync(workspace: Workspace, folder: Path) -> int:
    """Moves this folder's .set to the head, finishes any landing a publish left open, and says what this project's
    gate now lacks and whether its own line moved past HEAD (with the rebase that takes it; nothing is rebased)."""
    from .cli import _client
    from .land import Lander
    lander = Lander(workspace, _client(), say=_say)
    lander.fetch()
    settle(lander, _say)
    revision, text = lander.head()
    lander.export(revision, text, head=True)
    found = find(folder)
    place = found[0].parent if found else home_of(workspace, folder)
    before = found[1]["set"] if found else None
    write(place, revision)
    _say(f"set {revision[:7]} (head)" + (f", was {before[:7]}" if before and before != revision else ""))
    from . import gradlehome  # hand builds and IDE syncs resolve the set through the Gradle home's block
    gradlehome.ensure(workspace, _say)
    try:
        project, top = workspace.project_for(folder)
    except WorkspaceError:
        return 0
    line = workspace.set_line(project.name)
    commit = git(top, "rev-parse", "HEAD")
    if line and line["commit"] != commit and not _is_ancestor(top, line["commit"], commit):
        _say(f"{project.name} moved: git rebase {line['commit'][:7]}")
    lacking = lacks_pass(project.name, commit, workspace.gate(project, [f"HEAD {commit} HEAD {'0' * 40}"]))
    if lacking:
        _say(lacking)
    return 0


def settle(lander, say) -> list[str]:
    """Finishes or cleans up the landings a publish left open, when this caller may land ([modules.ci] landers);
    anyone else is told which are open and who finishes them, and nothing is pushed."""
    if lander.gate.allows():
        return lander.reconcile()
    left = lander.open()
    if left:
        say(f"open landing(s) {', '.join(left)}: only {' or '.join(lander.gate.landers)} may finish them (their next "
            "wb land does)")
    return []


def lacks_pass(name: str, commit: str, verdict: dict) -> str:
    """What sync says of a gate verdict on HEAD: the first refusal, and `wb check` only where a pass would take it."""
    if not (verdict["gated"] and verdict["refused"]):
        return ""
    first = verdict["refused"][0]
    return f"{name} at {commit[:7]} lacks a pass: {first['reason']}" + ("" if first.get("own_fix") else " (wb check)")


def _is_ancestor(top: Path, older: str, newer: str) -> bool:
    import subprocess
    return subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=top,
                          capture_output=True).returncode == 0
