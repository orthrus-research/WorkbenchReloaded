"""``wb work``: worktrees with a lifecycle, so nobody makes or clears them by hand.

    wb work                                 this folder: its project, worktree, branch, changes, and whether it passed
    wb work --all                           every registered project's worktrees
    wb work start <branch> <project>...     a Work: <work root>/<branch as a folder>/<project>, each on <branch>
    wb work add <project>                   another member in the Work you stand in
    wb work adopt <path>                    move a worktree made by hand into a Work (git worktree move)
    wb work link [--as <name>] <path>...    join worktrees another tool keeps to a Work in place, without moving them
    wb work unlink <path>                   take a linked worktree out of its Work
    wb work finish                          remove the Work's members that hold nothing unsaved
    wb work finish --remote                 and delete each merged branch on its remote too
    wb work sweep                           every Work under the work root: finished, or what keeps it
    wb work sweep --yes                     and finish each one whose members are all merged and hold nothing unsaved,
                                            and remove the folders finished Works left empty

A member is cut from the project's default branch on its remote (<remote>/HEAD, where the remote is the one
[workspace] remote names, origin by default), fetched first, or from the project's line in the Set while that branch
is behind it (a landing has not moved the branch yet), so that it can land. The work root is [workspace] work in
machine config, else a folder named work under the projects root. Nothing here moves a main checkout or touches
another worktree's files.

A worktree another tool made and removes (a worktree manager's: [workspace] external lists the folders) is never moved
or removed: adopt refuses it and names link, which joins it where it is. Its .set becomes a reference to the Work's,
and the Work's file lists it; it stands in as any member does, and finish and sweep name it and leave it to that tool.

A project with no remote of that name is worked in its own repository: a member is cut from the branch its checkout
is on, and finish asks whether another branch there holds the member's."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from .workspace import REMOTE, Project, Workspace, WorkspaceError, common_dir, git

SCRATCH = ("build/", ".gradle/", "out/", "__pycache__/")  # what finish may throw away with a member
CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"  # how a CACHEDIR.TAG begins, by its specification


def _say(text: str):
    print(text, flush=True)


def work_root(workspace: Workspace) -> Path:
    configured = ((workspace.values.get("workspace") or {}).get("work"))
    if configured:
        return Path(str(configured))
    root = workspace.projects_root()
    if not root:
        raise WorkspaceError("no work root: set [workspace] work or [workspace] root in machine config")
    return Path(root) / "work"


def topic_folder(branch: str) -> str:
    return branch.replace("/", "-")


def _remote(repo: Path, remote: str = REMOTE) -> bool:
    return remote in (git(repo, "remote", check=False) or "").split()


def _default_branch(project: Project) -> str:
    """The branch a project's work is cut from: its remote's default branch, or, for a project that has no remote,
    the branch its checkout is on."""
    remote = project.remote
    ref = git(project.repo, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD", check=False)
    if ref:
        return ref.split("/", 1)[1]
    if _remote(project.repo, remote):
        raise WorkspaceError(f"{project.name} has no {remote}/HEAD; set it with "
                             f"`git -C {project.repo} remote set-head {remote} --auto`")
    own = git(project.repo, "symbolic-ref", "--short", "HEAD", check=False)
    if not own:
        raise WorkspaceError(f"{project.name} has no remote named {remote}, and its checkout {project.repo} is on no "
                             "branch, so there is no branch to cut work from: check one out there")
    return own


def _worktrees(project: Project) -> list[dict]:
    text = git(project.repo, "worktree", "list", "--porcelain")
    items, item = [], {}
    for line in text.splitlines() + [""]:
        if not line:
            if item:
                items.append(item)
            item = {}
            continue
        key, _, value = line.partition(" ")
        item[key] = value or True
    return items


def _state(workspace: Workspace, project: Project, path: Path) -> dict:
    branch = git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False) or "?"
    changes = git(path, "status", "--porcelain", check=False)
    head = git(path, "rev-parse", "HEAD", check=False)
    upstream = git(path, "rev-parse", "--abbrev-ref", "@{upstream}", check=False)
    ahead = git(path, "rev-list", "--count", f"{upstream}..HEAD", check=False) if upstream else ""
    gate = "?"
    if head:
        try:
            answer = workspace.gate(project, [f"HEAD {head} HEAD {'0' * 40}"])
            gate = ("not gated" if not answer["gated"] else "passed" if not answer["refused"] else "not passed")
        except (WorkspaceError, OSError) as error:
            gate = f"unknown ({error})"
    return {"path": str(path), "branch": branch, "head": head[:12], "changes": len(changes.splitlines()),
            "ahead": ahead, "upstream": upstream, "checks": gate}


def _line(state: dict) -> str:
    ahead = f", {state['ahead']} ahead of {state['upstream']}" if state["ahead"] not in ("", "0") else ""
    changes = f", {state['changes']} changed file(s)" if state["changes"] else ""
    return f"  {state['path']}  {state['branch']} at {state['head']}{ahead}{changes}; checks {state['checks']}"


def view(workspace: Workspace, everything: bool) -> int:
    if not everything:
        project, top = workspace.project_for(Path.cwd())
        from . import setwork
        setwork.resolve(workspace, Path.cwd())
        _say(f"{project.name}:")
        _say(_line(_state(workspace, project, top)))
        others = [w for w in _worktrees(project) if Path(w["worktree"]).resolve() != top.resolve()]
        if others:
            _say(f"  ({len(others)} other worktree(s) of this repository: wb work --all)")
        return 0
    for project in sorted(workspace.projects().values(), key=lambda p: p.name):
        if not project.common:
            _say(f"{project.name}: no checkout at {project.repo}")
            continue
        _say(f"{project.name}:")
        for item in _worktrees(project):
            path = Path(item["worktree"])
            if item.get("bare") or not path.is_dir():
                continue
            _say(_line(_state(workspace, project, path)))
    from . import setview
    for text in setview.report(workspace):
        _say(text)
    return 0


def _member(workspace: Workspace, project: Project, folder: Path, branch: str) -> Path:
    target = folder / project.name
    if target.exists():
        raise WorkspaceError(f"{target} exists already: cd there to work in it, or choose another branch name")
    base = _default_branch(project)
    if _remote(project.repo, project.remote):
        git(project.repo, "fetch", "--quiet", project.remote, base)
    exists = git(project.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if exists:
        raise WorkspaceError(f"{project.name} has a branch {branch} already (git checks a branch out in one worktree "
                             f"only): choose another name, or adopt the worktree that has it")
    start, said = _cut_from(workspace, project, base)
    git(project.repo, "worktree", "add", "-q", "-b", branch, str(target), start)
    git(target, "branch", "--quiet", "--unset-upstream", check=False)
    _say(f"{project.name}: {target} on {branch}, from {said} at "
         f"{git(target, 'rev-parse', '--short=12', 'HEAD')}")
    return target


def _cut_from(workspace: Workspace, project: Project, base: str) -> tuple[str, str]:
    """What a new member is cut from, and the words for it: the remote's default branch, or the project's line in
    the Set while that branch is behind it (a landing has not moved the branch yet). Only a commit that descends
    from the line can land, so work cut from the branch then would have to be rebased before it could. A project
    with no remote is cut from its checkout's branch."""
    remote = project.remote
    if not _remote(project.repo, remote):
        return base, f"{base} of its own checkout (it has no remote)"
    line = workspace.set_line(project.name) or {}
    commit = str(line.get("commit") or "")
    if commit and (line.get("branch") or base) == base:
        tip = git(project.repo, "rev-parse", "--verify", "--quiet", f"{remote}/{base}^{{commit}}", check=False)
        held = git(project.repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", check=False)
        if tip and held and tip != held and subprocess.run(
                ["git", "merge-base", "--is-ancestor", tip, held], cwd=project.repo, capture_output=True).returncode == 0:
            return held, f"its line in the Set ({remote}/{base} is behind it: a landing has not moved the branch yet)"
    return f"{remote}/{base}", f"{remote}/{base}"


def start(workspace: Workspace, branch: str, names: list[str]) -> int:
    projects = workspace.projects()
    unknown = [n for n in names if n not in projects]
    if unknown or not names:
        raise WorkspaceError(f"name the projects to work on (registered: {', '.join(sorted(projects))})"
                             if not names else f"unknown project {unknown[0]} (registered: {', '.join(sorted(projects))})")
    folder = work_root(workspace) / topic_folder(branch)
    folder.mkdir(parents=True, exist_ok=True)
    made = [_member(workspace, projects[name], folder, branch) for name in names]
    from . import setwork
    revision = setwork.head(workspace)
    if revision:
        setwork.write(folder, revision)
        _say(f"set {revision[:7]} (head), for every member")
    _say(f"cd {made[0] if len(made) == 1 else folder}")
    return 0


def _members(folder: Path) -> list[Path]:
    """A Work folder's members, in place and linked (setwork.members)."""
    from . import setwork
    return setwork.members(folder)


def _split(folder: Path) -> tuple[list[Path], list[Path]]:
    """A Work's members in place (its subfolders), and those linked to it from elsewhere."""
    from . import setwork
    recorded = {p.resolve() for p in setwork.linked(folder)}
    members = setwork.members(folder)
    return ([m for m in members if m.resolve() not in recorded], [m for m in members if m.resolve() in recorded])


def _work_of(workspace: Workspace) -> tuple[Path, str]:
    """The Work folder you stand in (or in a member of, in place or linked), and its branch: its first member in
    place's, else its first linked member's."""
    from . import setwork
    here = Path.cwd().resolve()
    root = work_root(workspace).resolve()
    if root not in here.parents and here != root:
        folder = setwork.work_of(workspace, here) if common_dir(here) is not None else None
        if folder is None:
            raise WorkspaceError(f"{here} is not in a Work under {root}: start one with "
                                 "`wb work start <branch> <project>`")
        name = folder.name
    else:
        relative = here.relative_to(root)
        if not relative.parts:
            raise WorkspaceError(f"stand in a Work folder under {root}, not the root itself")
        folder, name = root / relative.parts[0], relative.parts[0]
    in_place, linked = _split(folder)
    members = in_place or linked
    branch = git(members[0], "rev-parse", "--abbrev-ref", "HEAD") if members else name
    return folder, branch


def add(workspace: Workspace, name: str) -> int:
    projects = workspace.projects()
    if name not in projects:
        raise WorkspaceError(f"unknown project {name} (registered: {', '.join(sorted(projects))})")
    folder, branch = _work_of(workspace)
    target = _member(workspace, projects[name], folder, branch)
    _say(f"cd {target}")
    return 0


def adopt(workspace: Workspace, path: str) -> int:
    source = Path(path).resolve()
    if not source.is_dir():
        raise WorkspaceError(f"there is no folder {source}")
    managed = workspace.managed_by_another(source)
    if managed is not None:
        raise WorkspaceError(f"{source} is under {managed}, which another tool manages; use: wb work link {source}")
    project = workspace.find(source)
    if project is None:
        raise WorkspaceError(f"{source} is not a worktree of a registered project")
    if (source / ".git").is_dir():
        raise WorkspaceError(f"{source} is a main checkout, which stays where it is; make a Work instead: "
                             f"`wb work start <branch> {project.name}`")
    branch = git(source, "rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise WorkspaceError(f"{source} is detached; check out a branch in it first")
    folder = work_root(workspace) / topic_folder(branch)
    target = folder / project.name
    if target.resolve() == source:
        _say(f"{project.name}: {source} is in its Work already")
        return 0
    if target.exists():
        raise WorkspaceError(f"{target} exists already: another worktree of {project.name} is on {branch}'s Work "
                             "folder; finish that one, or rename this branch")
    folder.mkdir(parents=True, exist_ok=True)
    moved = subprocess.run(["git", "worktree", "move", str(source), str(target)], cwd=project.repo,
                           capture_output=True, text=True)
    if moved.returncode != 0 or not target.exists():
        raise WorkspaceError(f"git could not move {source}: {(moved.stderr or moved.stdout).strip()[-300:]}")
    _say(f"{project.name}: moved {source} to {target}")
    _say(f"cd {target}")
    return 0


def link(workspace: Workspace, paths: list[str], name: str | None = None) -> int:
    """Joins worktrees to a Work where they are: the Work named ``name`` (a folder under the work root, made when it
    is new, its .set at the head), else the one you stand in. Each worktree's .set becomes a reference to the Work's,
    and the Work's .set lists it. Nothing is moved, and every path is checked before anything is written."""
    from . import setwork
    if not paths:
        raise WorkspaceError("wb work link [--as <name>] <path>...")
    if setwork.head(workspace) is None:
        raise WorkspaceError("this machine has no Set ([workspace] set), and a linked worktree reads its revision "
                             "from its Work's .set: set one up first (wb setup)")
    root = work_root(workspace)
    if name:
        folder = root / topic_folder(name)
    else:
        try:
            folder, _ = _work_of(workspace)
        except setwork.DanglingReference:
            raise
        except WorkspaceError:
            raise WorkspaceError("name the Work to link to, or stand in one: wb work link --as <name> <path>...")
    held = {}  # project name -> the member that is it, in place or linked
    for member in _members(folder) if folder.is_dir() else []:
        project = workspace.find(member)
        if project:
            held[project.name] = member
    todo = []
    for given in paths:
        source = Path(given).expanduser().resolve()
        if not source.is_dir():
            raise WorkspaceError(f"there is no folder {source}")
        project = workspace.find(source)
        if project is None:
            raise WorkspaceError(f"{source} is not a worktree of a registered project")
        top = Path(git(source, "rev-parse", "--show-toplevel")).resolve()
        if (top / ".git").is_dir():
            raise WorkspaceError(f"{top} is a main checkout, which no Work takes in: link a worktree of "
                                 f"{project.name}, or `wb work start <branch> {project.name}`")
        if top == root.resolve() or root.resolve() in top.parents:
            raise WorkspaceError(f"{top} is under the work root {root}, in a Work of its own: a Work's own members "
                                 "are not linked")
        work = setwork.reference(top)
        if work is not None and work.resolve() == folder.resolve() and \
                top in {p.resolve() for p in setwork.linked(folder)}:
            _say(f"{project.name}: {top} is linked to {folder} already")
            continue
        if work is not None and work.resolve() != folder.resolve() and (work / setwork.NAME).is_file():
            raise WorkspaceError(f"{top} is linked to the Work {work} already: wb work unlink {top} first")
        other = held.get(project.name)
        if other is not None and other.resolve() != top:
            raise WorkspaceError(f"the Work {folder} has a member of {project.name} already, {other}: one worktree of "
                                 "a project per Work")
        held[project.name] = top
        todo.append((project, top))
    if not todo:
        return 0
    if not (folder / setwork.NAME).is_file():
        folder.mkdir(parents=True, exist_ok=True)
        revision = setwork.head(workspace)
        setwork.write(folder, revision)
        _say(f"{folder}: a new Work, set {revision[:7]} (head)")
    own = setwork.read(folder / setwork.NAME) or {}
    setwork.relink(folder, add=[top for _, top in todo])
    for project, top in todo:
        before = setwork.read(top / setwork.NAME) if (top / setwork.NAME).is_file() else None
        setwork.write_reference(top, folder)
        was = (before or {}).get("set")
        note = f"; its own .set (set {was[:7]}) is now the Work's (set {own['set'][:7]})" \
            if isinstance(was, str) and was != own.get("set") else ""
        _say(f"{project.name}: linked {top} to {folder}, where it is{note}")
    return 0


def unlink(workspace: Workspace, path: str) -> int:
    """Takes a linked worktree out of its Work: the Work's .set no longer lists it, and its own .set, the reference,
    becomes a .set of its own at the Work's revision, so no revision moves. A worktree that is gone (its tool removed
    it) is dropped from whichever Work lists it."""
    from . import setwork
    given = Path(path).expanduser()
    if not given.is_dir():
        source = given.resolve()
        root = work_root(workspace)
        lists = [f for f in sorted(root.iterdir()) if f.is_dir() and str(source) in
                 {str(p.resolve()) for p in setwork.linked(f)}] if root.is_dir() else []
        if not lists:
            raise WorkspaceError(f"there is no folder {source}, and no Work under {root} lists it")
        for folder in lists:
            setwork.relink(folder, drop=[p for p in setwork.linked(folder) if p.resolve() == source])
            _say(f"{source} is gone; {folder} no longer lists it")
        return 0
    top = Path(git(given.resolve(), "rev-parse", "--show-toplevel")).resolve()
    work = setwork.reference(top)
    if work is None:
        raise WorkspaceError(f"{top} is linked to no Work: its .set is not a reference to one")
    own = setwork.read(work / setwork.NAME) if (work / setwork.NAME).is_file() else None
    if own is not None:
        setwork.relink(work, drop=[p for p in setwork.linked(work) if p.resolve() == top])
    revision = (own or {}).get("set")
    if isinstance(revision, str) and revision:
        setwork.write(top, revision)
        _say(f"{top}: unlinked from {work}; its .set keeps the Work's revision, set {revision[:7]}")
    else:
        (top / setwork.NAME).unlink(missing_ok=True)
        _say(f"{top}: unlinked from {work}, which is gone; its next verb writes its .set at the head")
    return 0


def _in_a_cache(member: Path, name: str) -> bool:
    """Whether a path is in a folder that says it is a cache: one with a CACHEDIR.TAG, as a linter, a type checker
    and a test runner each leave in the folder they fill."""
    folder = member / name
    for parent in (folder, *folder.parents):
        if parent == member or member not in parent.parents:
            return False
        try:
            with open(parent / "CACHEDIR.TAG", "rb") as tag:
                if tag.read(len(CACHE_TAG)) == CACHE_TAG:
                    return True
        except OSError:
            continue
    return False


def _unsaved(member: Path) -> list[str]:
    """Files a member holds that are not committed: changed, untracked or ignored, except build output, which may sit
    at any depth (a subproject's build/ or .gradle/ is scratch as much as the top one), and what a tool keeps in a
    folder it marks as its cache."""
    lines = git(member, "status", "--porcelain", "--untracked-files=all", "--ignored=matching",
                check=False).splitlines()
    scratch = {s.strip("/") for s in SCRATCH}
    return [line for line in lines
            if not any(part in scratch for part in _path(line).split("/"))
            and not (line[:2] in ("!!", "??") and _in_a_cache(member, _path(line)))]


def _path(line: str) -> str:
    """The path of a ``git status --porcelain`` line. The first line of the output may have lost the space its
    status begins with (" M path" read as "M path"), so the path starts after the status wherever that ends."""
    return (line[3:] if line[2:3] == " " else line[2:]).strip('"').rstrip("/")


def _holders(repo: Path, branch: str, fetched: set[Path] | None = None, remote: str = REMOTE) -> list[str]:
    """The remote branches, other than its own, that hold ``branch``. Judged against the remote as it is now, and
    against every branch there: a pull request may have merged since the last fetch, and into a branch other than the
    default (a set line). A repository in ``fetched`` was fetched already, and is not fetched again. In a
    repository with no remote, the other branches of the repository itself that hold it."""
    if not _remote(repo, remote):
        held = git(repo, "branch", "--format=%(refname:short)", "--contains", branch, check=False) or ""
        return [name for name in held.splitlines() if name and name != branch]
    if fetched is None or repo not in fetched:
        git(repo, "fetch", "--quiet", "--prune", remote, check=False)
        if fetched is not None:
            fetched.add(repo)
    return [ref.strip() for ref in (git(repo, "branch", "-r", "--contains", branch, check=False) or "").splitlines()
            if "->" not in ref and ref.strip() != f"{remote}/{branch}"]


def finish(workspace: Workspace, remote: bool = False) -> int:
    folder, branch = _work_of(workspace)
    if Path.cwd().resolve() != folder.resolve() and folder.resolve() in Path.cwd().resolve().parents:
        raise WorkspaceError(f"you stand in a member, which git cannot remove while a shell uses it: "
                             f"`cd {folder}; wb work finish`")
    return 1 if _finish(workspace, folder, branch, remote) else 0


def _finish(workspace: Workspace, folder: Path, branch: str, remote: bool = False,
            fetched: set[Path] | None = None) -> int:
    """Removes the members of the Work in ``folder`` that hold nothing unsaved, each one's ``branch`` with it when a
    remote branch holds it, and the folder with its last member; answers how many members it kept. ``fetched`` names
    the repositories fetched already (see _holders)."""
    from . import setwork
    kept = 0
    in_place, linked = _split(folder)
    for member in linked:
        _say(f"linked: {member} (remove it with the tool that made it)")
    for member in in_place:
        managed = workspace.managed_by_another(member)
        if managed is not None:
            _say(f"{member.name}: left: {member} is under {managed}, which another tool manages")
            continue
        project = workspace.find(member)
        unsaved = _unsaved(member)
        if unsaved:
            kept += 1
            _say(f"{member.name}: kept, it holds {len(unsaved)} unsaved file(s), for example {_path(unsaved[0])}; "
                 "commit or stash them, or remove them, then run wb work finish again")
            continue
        repo = project.repo if project else member
        remote_name = project.remote if project else workspace.remote
        default = _default_branch(project) if project else "main"
        holders = _holders(repo, branch, fetched, remote_name)
        merged = bool(holders)
        home = f"{remote_name}/{default}" if _remote(repo, remote_name) else default
        holder = home if home in holders or not holders else holders[0]  # the branch that holds it, for the words
        git(repo, "worktree", "remove", "--force", str(member))  # only scratch is left: checked just above
        _say(f"{member.name}: removed {member}")
        if merged:
            # Forced: a remote branch holds it, which git branch -d does not ask (it asks the checkout's own branch,
            # and that one may be behind its remote).
            deleted = subprocess.run(["git", "branch", "-q", "-D", branch], cwd=repo, capture_output=True, text=True)
            here = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
            # Name the remote's copy only when this clone knows there is one (it was pushed or fetched).
            pushed = git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/{remote_name}/{branch}", check=False)
            there = ""
            if pushed and remote:
                line = (workspace.set_line(project.name) or {}) if project else {}
                there = _delete_there(repo, branch, pushed, holder, {default, str(line.get("branch") or "")},
                                      remote_name)
            elif pushed:
                there = f"; on the remote: wb work finish --remote does it next time, or now: " \
                        f"git -C {repo} push {remote_name} --delete {branch}"
            if here:
                there = "; it was deleted on the remote" if there.startswith(" and") else there
                _say(f"{member.name}: branch {branch} is in {holder}, but it was kept here: "
                     f"{(deleted.stderr or deleted.stdout).strip()[-300:]}{there}")
            else:
                _say(f"{member.name}: branch {branch} is in {holder}, so it was deleted here{there}")
        else:
            _say(f"{member.name}: branch {branch} has commits {holder} lacks, so it was kept")
    gone = [p for p in setwork.linked(folder) if p.resolve() not in {m.resolve() for m in linked}]
    if gone:
        setwork.relink(folder, drop=gone)
        for path in gone:
            _say(f"linked: {path} is no longer linked here (gone, or linked elsewhere): the Work no longer lists it")
    if linked:
        _say(f"{folder} stays while it has linked members: wb work unlink <path> takes one out")
    elif not kept and not [p for p in folder.iterdir() if p.name != ".set"]:
        (folder / ".set").unlink(missing_ok=True)  # the Work's revision goes with its last member
        try:
            folder.rmdir()
            _say(f"removed {folder}")
        except OSError:
            _say(f"{folder} is empty; remove it once no shell stands in it")
    return kept


def _keeps(workspace: Workspace, members: list[Path], branch: str, fetched: set[Path]) -> list[str]:
    """What keeps a Work from being finished, member by member and by finish's own rules: nothing when every member
    is a registered project's worktree on ``branch`` that holds nothing unsaved, and a remote branch holds it."""
    keeps = []
    for member in members:
        project = workspace.find(member)
        if project is None or (member / ".git").is_dir():
            keeps.append(f"{member.name} is not a registered project's worktree")
            continue
        unsaved = _unsaved(member)
        on = git(member, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        if unsaved:
            keeps.append(f"{member.name} holds {len(unsaved)} unsaved file(s), for example {_path(unsaved[0])}")
        elif on == "HEAD":
            keeps.append(f"{member.name} is on no branch")
        elif on != branch:
            keeps.append(f"{member.name} is on {on}, another branch than the Work's")
        elif not _holders(project.repo, branch, fetched, project.remote):
            keeps.append(f"{member.name}'s branch {branch} has commits no "
                         f"{'remote' if _remote(project.repo, project.remote) else 'other'} branch holds")
    return keeps


def sweep(workspace: Workspace, yes: bool = False) -> int:
    """Every Work under the work root, one line each: finished (every member is merged and holds nothing unsaved), or
    what keeps it. Nothing is removed unless ``yes``, which finishes the finished ones as ``wb work finish`` would,
    without touching a remote's branches and passing over the Work you stand in. A folder that holds nothing, or
    nothing but its ``.set``, is what a finished Work left: counted, and removed with ``yes``. Each repository is
    fetched once, and whatever else is not a Work (a file, a folder of notes) is only counted."""
    root, here = work_root(workspace).resolve(), Path.cwd().resolve()
    fetched: set[Path] = set()
    works = finished = removed = left = gone = others = failed = 0
    for folder in sorted(root.iterdir()) if root.is_dir() else []:
        in_place, linked = _split(folder) if folder.is_dir() and not folder.is_symlink() else ([], [])
        members = in_place + linked
        stood_in = here == folder or folder in here.parents
        if not members:
            if not _left_empty(folder):
                others += 1
                continue
            left += 1
            if yes and not stood_in:
                try:
                    (folder / ".set").unlink(missing_ok=True)
                    folder.rmdir()
                    gone += 1
                except OSError as error:
                    _say(f"{folder.name}: kept: {error}")
            continue
        works += 1
        if yes and stood_in:
            _say(f"{folder.name}: skipped, you stand in it")
            continue
        note = "".join(f"; linked: {m} (remove it with the tool that made it)" for m in linked)
        if not in_place:
            _say(f"{folder.name}: only linked members, left as found{note}")
            continue
        try:
            branch = git(in_place[0], "rev-parse", "--abbrev-ref", "HEAD")
            keeps = _keeps(workspace, in_place, branch, fetched)
            if keeps:
                _say(f"{folder.name}: kept: {'; '.join(keeps)}{note}")
                continue
            finished += 1
            _say(f"{folder.name}: finished: every member{' in place' if linked else ''} is merged and holds nothing "
                 f"unsaved{note}")
            if yes:
                if _finish(workspace, folder, branch, fetched=fetched):
                    failed += 1
                else:
                    removed += 1
        except WorkspaceError as error:
            failed += 1
            _say(f"{folder.name}: kept: {error}")
    if others:
        _say(f"{others} other {'entry' if others == 1 else 'entries'} under {root}: not a Work, left as found")
    if yes:
        _say(f"removed {removed} of {works} Work(s)"
             + (f" and {gone} of {left} folder(s) a finished Work left empty" if left else ""))
    else:
        _say(f"{finished} of {works} Work(s) finished"
             + (f", and {left} folder(s) a finished Work left empty" if left else "")
             + (": wb work sweep --yes removes those" if finished or left else ""))
    return 1 if failed else 0


def _left_empty(folder: Path) -> bool:
    """Whether a folder under the work root is what a finished Work left: nothing, or nothing but its ``.set``."""
    if not folder.is_dir() or folder.is_symlink():
        return False
    return all(entry.name == ".set" and entry.is_file() and not entry.is_symlink() for entry in folder.iterdir())


def _delete_there(repo: Path, branch: str, copy: str, holder: str, lines: set[str], remote: str = REMOTE) -> str:
    """Deletes a merged branch on the remote and answers the words for it. The remote's copy, as just fetched, may
    hold commits the local branch never had, so it goes only when ``holder`` holds that copy too, and only while the
    remote's branch is still at it. A default branch or a set-named one (``lines``) stays."""
    if branch in lines:
        return f"; the remote keeps {branch}, which other work is cut from"
    held = subprocess.run(["git", "merge-base", "--is-ancestor", copy, holder], cwd=repo, capture_output=True)
    if held.returncode != 0:
        return (f"; the remote keeps it: its {branch} has commits {holder} lacks "
                f"(git -C {repo} log {holder}..{copy[:12]})")
    gone = subprocess.run(["git", "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{copy}", remote,
                           f":refs/heads/{branch}"], cwd=repo, capture_output=True, text=True)
    return " and on the remote" if gone.returncode == 0 else \
        f"; the remote kept it: {(gone.stderr or gone.stdout).strip()[-300:]}"


def main(args) -> int:
    try:
        workspace = Workspace()
        if args.action in (None, "view"):
            return view(workspace, args.all)
        if args.action == "start":
            if not args.names:
                raise WorkspaceError("wb work start <branch> <project>...")
            return start(workspace, args.names[0], args.names[1:])
        if args.action == "add":
            return add(workspace, args.names[0]) if args.names else _usage("wb work add <project>")
        if args.action == "adopt":
            return adopt(workspace, args.names[0]) if args.names else _usage("wb work adopt <path>")
        if args.action == "link":
            return link(workspace, list(args.names), getattr(args, "as_name", None))
        if args.action == "unlink":
            return unlink(workspace, args.names[0]) if len(args.names) == 1 else _usage("wb work unlink <path>")
        if args.action == "finish":
            return finish(workspace, remote=bool(getattr(args, "remote", False)))
        if args.action == "sweep":
            return sweep(workspace, yes=bool(getattr(args, "yes", False)))
        if args.action == "sync":
            from . import setwork
            return setwork.sync(workspace, Path.cwd())
    except WorkspaceError as error:
        print(f"wb: {error}", file=sys.stderr)
        return 2
    return _usage("wb work [start|add|adopt|link|unlink|finish|sweep|sync]")


def _usage(text: str) -> int:
    print(f"wb: {text}", file=sys.stderr)
    return 2
