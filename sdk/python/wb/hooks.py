"""The git hooks, answered on the host in this process: no daemon, no queue, no job.

``pre-commit`` scrubs the staged changes, ``commit-msg`` the message, and ``pre-push`` the commits and ref names being
pushed and then asks the push gate: each pushed commit of a registered project must have passed its own required
checks, which is the gate record of its project.toml commit's tree in the Store (for this release a tree without one
is still judged by CI's run summaries, with a note); a commit with no project.toml is refused. A repository that
is not a registered project, or one whose ``gate`` is false, is only scrubbed. So is a working branch pushed to the
private forge: git hands the hook the remote's URL, and when its host is one of [workspace]
private_forges, any branch but main and the set-named one is scrubbed and not gated. main and the set-named branch
still move only by landing, and every push elsewhere (GitHub) is gated as before. The gate reads files
and git only, never the daemon or the GPU lease, so a running game cannot hold a push up. The scrub reads the
machine's rules file; without one it says that it ran on its built-in rules only.

A push to a remote [workspace] mirrors lists takes the commit the Set records on its set-named branch (wb mirror).
One whose [workspace.mirror.<name>] says history = false takes snapshots only, and from no project anything else: on
the set-named branch the snapshot wb mirror made of the line, with no parent on a new branch and on the snapshot the
mirror holds otherwise, and a tag on such a snapshot. Neither that branch nor a tag is deleted through the hook. This
holds whether or not the project is gated, and for a push to that mirror's URL too, however it is spelled, and for
any URL below the url its table names, also in a checkout without that remote, but not for a URL of the landing remote
or a private forge; a URL the landing remote and that mirror share in a checkout is
refused. A branch there that still holds the landing remote's history is replaced once, and only while
refs/wb/replaced/<mirror>/<branch> names the commit it is at, which wb mirror <mirror> --replace-history writes for its
own push. The root rule below is not asked there: a snapshot has its own root.

A project whose history was replaced by a new one (a squash onto a new root, landed with wb land --reroot) names that
history's first commit as [modules.ci.projects.<name>] root. Before the gate, every pushed commit of it, to any remote
but a mirror that takes snapshots only, gated or not, must descend from that root and have no other root, so a branch,
tag or landing ref cut from the old history, or a merge of it, cannot publish the old history again. The root is the
one recorded setting: it does not move once the new history exists, it is read from git alone (no remote is asked),
and a repository that lacks it is refused every push until the new history is fetched.
Each verdict is one line in the machine's hook log. A hook that cannot pass says what to fix, or to ask the owner.

The stubs ``wb setup`` writes are the text of ``stub``. One Workbench wrote whose text differs (an older ``wb setup``'s,
or ``ci.hook``'s pre-push) is named by ``stale``: ``wb setup --report`` and ``wb doctor`` list it, and ``wb setup
--stubs`` rewrites it and touches nothing else (``wb deploy`` runs that with the new release). A hook another tool
wrote is never stale: Workbench leaves it alone."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from .workspace import GIT_ENV, Workspace, WorkspaceError, git, local_url

NAMES = ("pre-commit", "commit-msg", "pre-push")
REPOSITORY_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
                  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
MARKER = "# Written by Workbench (wb setup)"
# The lines a hook Workbench wrote carries: wb setup's stub, and ci.hook's gate-only pre-push (it calls ci.gate).
WORKBENCH_MARKERS = (MARKER, "Written by Workbench (ci.hook)")


def _scrub():
    from orthrus_tools import scrub
    return scrub


def _say(text: str):
    print(f"Workbench: {text}", file=sys.stderr)


def _log(workspace: Workspace | None, root: Path, name: str, verdict: str):
    try:
        folder = Path(workspace.config.folder) if workspace else Path.home() / ".config" / "wb"
        (folder / "run").mkdir(parents=True, exist_ok=True)
        with open(folder / "run" / "hooks.log", "a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {root} {name} {verdict}\n")
    except OSError:
        pass  # a log line never decides a commit


def rules_note(scrub) -> str | None:
    named = os.environ.get("ORTHRUS_SCRUB_RULES_FILE")
    path = Path(named) if named else scrub.RULES_FILE
    return None if path.is_file() else f"no scrub rules file at {path}: the scrub ran on its built-in rules only"


def run(name: str, args: list[str], stdin: str | None = None) -> int:
    scrub = _scrub()
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
    try:
        rules = scrub.Rules.load(root)
    except scrub.ToolError as error:
        _say(f"the scrub cannot load its rules: {error.message if hasattr(error, 'message') else error}")
        return 1
    note = rules_note(scrub)
    if note:
        _say(note)
    if name == "commit-msg":
        if not args:
            _say("commit-msg needs the message file")
            return 1
        text = Path(args[0]).read_text(encoding="utf-8", errors="replace")
        body = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
        findings = list(scrub.check_text(body, "message", rules))
        return _verdict(None, root, name, findings, [])
    if name == "pre-commit":
        return _verdict(None, root, name, scrub.check_staged(root, rules) + scrub.check_identities(root, rules), [])
    os.environ.update(GIT_ENV)  # every git below reads the commits a push sends, not what stands in their place
    lines = [line for line in (stdin if stdin is not None else sys.stdin.read()).splitlines() if line.strip()]
    findings = _push_findings(scrub, root, lines, rules)
    remote = args[0] if args else None  # git runs pre-push with the remote's name and its URL
    url = local_url(args[1], root) if len(args) > 1 else None
    refused: list[dict] = []
    ungated = 0
    workspace = None
    # git runs a hook with GIT_DIR (and others) naming the pushing worktree's own repository. The gate reads other
    # folders (the registered checkout, pinned siblings), each by its own path, so these must not redirect it.
    for name_ in REPOSITORY_ENV:
        os.environ.pop(name_, None)
    try:
        workspace = Workspace()
        project = workspace.find(root)
        if project is not None:
            rooted = workspace.root_refusals(project, lines, root, remote, url)  # gated or not
            answer = workspace.gate(project, lines, remote_url=url, remote=remote)
            refused = rooted + answer["refused"]
            ungated = len(answer.get("ungated") or [])
            for note in answer.get("notes") or []:
                _say(note)
            if answer["gated"] and not refused and answer["required"]:
                _say(f"every pushed commit of {project.name} has passed {', '.join(answer['required'])}")
    except (WorkspaceError, OSError) as error:
        _say(f"the push gate could not answer: {error}. Fix that and push again; if it cannot be fixed here, ask the "
             "owner.")
        _log(workspace, root, name, "error")
        return 1
    for item in refused:
        _say(f"{item['ref']} {item['commit'][:12]}: {item['reason']}")
    if any(not item.get("own_fix") for item in refused):  # a landing or a missing jobs file names its own fix
        _say("run `wb check` in the worktree of that commit, then push again")
    return _verdict(workspace, root, name, findings, refused, ungated)


def _push_findings(scrub, root: Path, lines: list[str], rules) -> list:
    """The scrub's findings for a push, from git's ``<local ref> <sha> <remote ref> <sha>`` lines: the commits each
    ref would gain, and the ref names."""
    findings = scrub.pre_push(root, "\n".join(lines), rules)
    for line in lines:
        if fields := scrub.push_line(line):
            for ref in (fields[0], fields[2]):
                findings += list(scrub.check_line(ref, f"ref name {ref}", rules))
    return findings


def scrubs_pushes(repo: Path) -> bool:
    """Whether a push from ``repo`` runs Workbench's pre-push hook (wb setup wrote it)."""
    folder = git(repo, "rev-parse", "--git-path", "hooks", check=False)
    if not folder:
        return False
    hook = (repo / folder / "pre-push") if not Path(folder).is_absolute() else Path(folder) / "pre-push"
    try:
        return MARKER in hook.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def push_would_find(repo: Path, commit: str, remote_ref: str, there: str | None) -> list[str]:
    """What the scrub would say of pushing ``commit`` to ``remote_ref``, whose remote copy is at ``there`` (None: the
    remote has no such ref), asked here and not of git: no hook runs and nothing is sent. Empty when a push from
    ``repo`` is not scrubbed by Workbench's hook, or the rules cannot be loaded (the push itself will say so)."""
    if not scrubs_pushes(repo):
        return []
    scrub = _scrub()
    try:
        rules = scrub.Rules.load(repo)
    except scrub.ToolError:
        return []
    line = f"{commit} {commit} {remote_ref} {there or '0' * 40}"
    return [str(finding) for finding in _push_findings(scrub, repo, [line], rules)]


def carry_findings(repo: Path, commit: str, remote_ref: str, remote: str) -> list[str]:
    """What the scrub says of the commits a push of ``commit`` to ``remote_ref`` on ``remote`` would carry: every
    commit it reaches that no ref of that remote known here holds (the remote's own refs are fetched first by the
    caller), and the ref name. Asked whether or not a hook scrubs pushes from ``repo``, so a push from a repository
    without Workbench's hook (the Set's home) is scrubbed too. A rules file that does not load is a finding."""
    scrub = _scrub()
    try:
        rules = scrub.Rules.load(repo)
        found = scrub.check_range(repo, [commit, "--not", f"--remotes={remote}"], rules)
        found += list(scrub.check_line(remote_ref, f"ref name {remote_ref}", rules))
    except scrub.ToolError as error:
        return [f"the scrub could not run: {error.message if hasattr(error, 'message') else error}"]
    return [str(finding) for finding in found]


def _verdict(workspace, root: Path, name: str, findings: list, refused: list, ungated: int = 0) -> int:
    for finding in findings:
        _say(f"scrub: {finding}")
    if findings:
        _say(f"{len(findings)} scrub finding(s). Remove them, or mark a line that must keep a local path or an "
             "address with 'scrub: allow' (it never waives attribution, denied text or a personal term).")
    verdict = "refused" if (findings or refused) else "ok"
    # Each refused ref with its commit and the gate's reason, so a refusal can be explained afterwards. A scrub
    # finding is counted only: its text may quote what the scrub caught, which a log must not keep.
    why = "".join(f" | {item['ref']} {str(item['commit'])[:12]}: {' '.join(str(item['reason']).split())[:240]}"
                  for item in refused)
    counts = f"findings={len(findings)} refused={len(refused)}" + (f" ungated={ungated}" if ungated else "")
    _log(workspace, root, name, f"{verdict} {counts}{why}")
    return 1 if (findings or refused) else 0


STUB = """#!/bin/sh
{marker}: the scrub{gate}, answered on the host.
wb="$(git config --get wb.cli)"
if [ -z "$wb" ]; then
  echo "Workbench: git config wb.cli is not set, so this hook cannot run; run wb setup in this repository, or ask the owner" >&2
  exit 1
fi
exec $wb hook {name} "$@"
"""


def stub(name: str) -> str:
    return STUB.format(marker=MARKER, gate=", and the push gate" if name == "pre-push" else "", name=name)


def stale(common: Path) -> list[str]:
    """The hooks in a repository's common git dir that Workbench wrote and that differ from ``stub``: written by an
    older ``wb setup`` (or by ``ci.hook``), whose text may still give advice the current one does not. A hook without
    a Workbench marker is never named."""
    found = []
    for name in NAMES:
        path = Path(common) / "hooks" / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(marker in text for marker in WORKBENCH_MARKERS) and text != stub(name):
            found.append(name)
    return found


def refresh(common: Path) -> list[str]:
    """Rewrites each stale stub in a repository's common git dir with ``stub`` (``wb setup --stubs``) and returns
    their names. Nothing else is touched: no other hook, no backup, no config. Each is written beside itself and
    moved into place, so a hook that runs meanwhile reads the old text or the new, never half of one."""
    done = []
    for name in stale(common):
        path = Path(common) / "hooks" / name
        part = path.with_name(f".{name}.wb-part")
        part.write_text(stub(name), encoding="utf-8", newline="\n")
        os.chmod(part, 0o755)
        os.replace(part, path)
        done.append(name)
    return done
