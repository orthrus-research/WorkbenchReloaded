"""wb mirror: carry what the Set records to a mirror remote, fast-forward only (but for one named replacement).

    wb mirror <remote>                 every project the Set has a line for, then the Set itself
    wb mirror <remote> lib two         only these projects (set: the Set itself)
    wb mirror <remote> --tag v1.2      also each landed commit's tag, where the landing remote has it on that commit
    wb mirror <remote> --dry           scrub and rehearse the pushes; send nothing
    wb mirror <remote> --replace-history   on a mirror that takes snapshots only: replace, once, the history it holds

A mirror is a remote that follows the landing remote ([workspace] remote) at a distance, such as GitHub beside the
private forge. wb mirror does nothing unless [workspace] mirrors in machine config lists the remote, and the shipped
default lists none.

For each project, in its registered checkout: the remote's set-named branch is fast-forwarded to exactly the commit
the Set's head records for it. The commits that push would carry (every commit no ref of that remote known here
holds) are scrubbed first, whether or not a hook scrubs pushes from that checkout. The push is a plain git push: no
force, no --no-verify, no other commit. The pre-push hook takes it because the commit is the one the Set records
(it passed its gate when it landed) and the remote is a listed mirror. A branch the mirror holds ahead of the line,
or one that has diverged from it, is refused and left as it is. A tag goes only when asked (--tag), and only where
the landing remote has it on the line's commit.

The Set itself goes last, from its home when that has the remote (else from the Set's registered checkout), and
only when the mirror holds the line of every project whose checkout has that remote, so the mirror's set.json never
names a commit the mirror lacks; otherwise it is held back. On a machine that keeps a public Set ([workspace.public],
wb public), the Set itself is never mirrored: it is skipped, or refused when named, since the public Set is the copy
that leaves the machine.

A project with no checkout here, or whose checkout has no remote of that name, is not on this mirror: it is skipped
and said so, and holds nothing back. Exit 0 when every branch is at its line (or was skipped), 1 when one was
refused or the Set held back, 2 when the mirror is not listed or the command is wrong.

A mirror that follows landings ([workspace.mirror.<name>] follow = true, which lists it as [workspace] mirrors does)
is owed a step by every landing whose Set moved (mirror:<name> in the landing record, as the store copy and the
public Set step are owed). Once the landing's branches are on the landing remote, wb land carries to the mirror the
lines of the projects that landing moved, as the Set records them then (a later line descends from the landing's
commit, and the pre-push hook takes a mirror push of the line only), puts the landing's tag on each landed commit,
and then carries the Set as above. The pushes are this command's, with the mirror remote's own credentials: never
the landing token, which is for the landing remote alone. A step that fails leaves the landing landed and the step
owed: the next wb land runs it again, and so does a full wb mirror <remote> (no project names, no --dry), which pays
every step still owed to that remote after it carries. A step still owed to a mirror that no longer follows is
dropped and never run. wb status says how many landings a following mirror is behind. The shipped default has no
mirror follow; whether one on a public forge does is the owner's decision.

A mirror that takes snapshots only ([workspace.mirror.<name>] history = false) never gets a landed commit itself. For
each line wb mirror makes one commit, the snapshot: the line's tree, the message "<project> at <commit>" with the landed
commit in a Source-Commit trailer and after it a Co-authored-by line for each one in that commit's own message, the
checkout's own user.name and user.email as author and committer, the line's committer time in UTC, no signature, and as
its one parent the snapshot the mirror holds (none on a branch it lacks). The same line on the same parent always makes
the same commit, so a run that was cut short is run again and nothing is recorded: what the mirror's tip says is the
record. A line that moved gets a snapshot even when its tree did not change; a mirror at or past the line is left alone.
The pre-push hook verifies each snapshot by the same rules (Workspace.snapshot_rule), and refuses anything else there. A
tag (--tag, or a landing's) goes on the snapshot of the tagged commit; a landing whose commit was never carried, because
the line moved on first, has its tag skipped.

There the public Set goes first and stands in for the Set, whose own history never goes there: the branch of
[workspace.public] repo is pushed as it is, with its own commits, from that repository when it has the remote. A
project whose set.pin names a commit the mirror's public Set does not hold is held back until it does.

A branch there that still holds the landing remote's history is refused until a lander runs wb mirror <remote>
[projects] --replace-history: the one push wb mirror forces, with a lease on the exact commit it replaces. It puts
one snapshot with no parent there, and names the other branches and tags the mirror still holds, which it leaves. The
hook takes that push by refs/wb/replaced/<remote>/<branch>, which names the replaced commit while the push runs and is
gone after it. Once the push is in, refs/wb/kept/<remote>/<branch> keeps the old tip in the checkout, and while it is
there no history is replaced on that branch again: run again it finds a snapshot and forces nothing, and history put
back there is refused. A push that failed, or was cut short, counts as in unless the mirror then says that it is not.
One run at a time replaces a branch, and any other run leaves the first ref of a replacement still going alone.
The public Set takes the place of the Set's own history the same way, with those refs in the Set's home, and after wb
public --reroot also of what the public Set was before it, with those refs in its own repository. A mirror that may be
the landing remote under another name (it holds a landing ref, or exactly the same refs) is never forced, nor is one
whose remote pushes anywhere but to the one URL it is read from. --dry shows what the scrub says of the whole tree
first. A branch that holds anything else, or a commit made on top of a snapshot or of the public Set, is never forced.
A landing's step never replaces."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .workspace import GIT_ENV, Workspace, WorkspaceError, common_dir, git, repository_key, snapshot_message

SET = "set"  # the Set's own repository, as a project name
REFUSAL = 1500  # how much of a refused push's words are shown


def _say(text: str):
    print(f"wb mirror: {text}", file=sys.stderr)


def _run(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV, **(env or {})})


class Mirror:
    def __init__(self, workspace: Workspace, remote: str, say=None):
        self.workspace = workspace
        self.say = say or _say
        listed = workspace.mirrors()
        if remote not in listed:
            raise WorkspaceError(f"{remote} is not a mirror on this machine ([workspace] mirrors lists "
                                 f"{', '.join(listed) or 'none'}), so nothing was carried there")
        self.remote = remote
        self.snapshots = remote in workspace.snapshot_mirrors()  # it takes snapshots, never the landed commits
        self.landing = workspace.remote
        home = workspace.set_home()
        if home is None:
            raise WorkspaceError("no Set on this machine: set [workspace] set to the Set's bare home")
        self.home = home
        # The public Set's repository, what the mirror has of it, and why it has nothing.
        self._public: tuple[Path | None, str | None, str] | None = None

    def _head(self) -> tuple[str, dict]:
        """The Set's head and its lines, by project."""
        revision = git(self.home, "rev-parse", "--verify", "refs/heads/main^{commit}")
        try:
            return revision, json.loads(git(self.home, "show", f"{revision}:set.json")).get("projects") or {}
        except ValueError:
            raise WorkspaceError(f"the Set's set.json at {revision[:12]} cannot be read") from None

    def carry(self, names: list[str] | None = None, tag: str | None = None, dry: bool = False,
              replace: bool = False) -> dict:
        if replace:
            if not self.snapshots:
                raise WorkspaceError(f"{self.remote} keeps its history ([workspace.mirror.{self.remote}] history is "
                                     "not false), so --replace-history replaces nothing there")
            from . import landers
            landers.Gate(self.workspace.ci).check()  # the one push that is forced is a lander's
        if tag:
            checked = subprocess.run(["git", "check-ref-format", f"refs/tags/{tag}"], capture_output=True)
            if checked.returncode != 0 or tag.startswith("-"):
                raise WorkspaceError(f"--tag {tag!r} is not a tag name git takes")
        revision, lines = self._head()
        unknown = [name for name in names or [] if name != SET and name not in lines]
        if unknown:
            raise WorkspaceError(f"{', '.join(unknown)}: no line in the Set at {revision[:12]}, so there is nothing "
                                 "to carry")
        wanted = list(dict.fromkeys(names)) if names else sorted(lines) + [SET]
        results = {}
        if self.snapshots and SET in wanted:  # first: a project waits for the public Set its set.pin names
            results[SET] = self._carry_public(dry, replace, named=bool(names and SET in names))
        for name in [n for n in wanted if n != SET]:
            results[name] = self._project(name, lines[name], tag, dry, replace)
        if SET in wanted and not self.snapshots:
            results[SET] = self._carry_set(revision, lines, results, dry, named=bool(names and SET in names))
        refused = any(r["state"] in ("refused", "held") for r in results.values())
        return {"remote": self.remote, "revision": revision, "projects": results,
                "state": "refused" if refused else ("dry" if dry else "mirrored")}

    def _carry_set(self, revision: str, lines: dict, results: dict, dry: bool, named: bool) -> dict:
        """The Set itself, last: never where a public Set is kept (refused when named, else skipped), held back while
        the mirror lacks a line, else its main fast-forwarded to the head."""
        from . import public
        if public.settings(self.workspace) is not None:
            # The public Set is the copy of the Set that leaves this machine; the Set's own history never does.
            why = ("[workspace.public] names a public Set, which carries the Set's public lines (wb public): the "
                   "Set itself, with its private lines and history, is never mirrored")
            return self._refuse(SET, "main", why) if named else self._skip(SET, why)
        if left := self._lacking(lines, results):
            held = {"state": "held", "why": f"the mirror lacks the line of {', '.join(left)}, so its Set would name a "
                                            "commit it does not have"}
            self.say(f"{SET}: held back ({held['why']})")
            return held
        return self._set(revision, dry)

    # -- a landing's step -----------------------------------------------------------------------------------------
    def follow(self, record: dict) -> dict:
        """One landing's step on this mirror: the lines of the projects it moved, as the Set records them now, then its
        tag on each commit it landed, then the Set. ``state`` is done when nothing was refused or held back (a project
        that is not on this mirror is skipped and counts as done), else failed with why. Every push is this class's,
        with git's environment as the caller has it: never the landing credential. On a mirror that takes snapshots only
        the public Set goes first, and nothing there is ever replaced."""
        revision, lines = self._head()
        members = {name: member for name, member in (record.get("projects") or {}).items() if name != SET}
        results = {}
        if self.snapshots:
            results[SET] = self._carry_public(False, False, named=False)
        for name in sorted(members):
            if name not in lines:  # its line left the Set since: nothing of it is carried
                results[name] = self._skip(name, f"no line in the Set at {revision[:12]} any more")
                continue
            results[name] = self._project(name, lines[name], None, False)
        tag = record.get("tag")
        if tag:
            for name, member in sorted(members.items()):
                if results[name]["state"] not in ("pushed", "current"):
                    continue
                repo, snapshot = self.workspace.projects()[name].repo, None
                if self.snapshots:
                    snapshot = self._snapshot_of(name, repo, member["commit"], results[name]["snapshot"])
                    if snapshot is None:
                        self.say(f"{name}: tag {tag} skipped ({self.remote} has no snapshot of "
                                 f"{member['commit'][:12]}: the line moved on before it was carried)")
                        continue
                tagged = self._push_tag(name, repo, tag, member["commit"], snapshot)
                if tagged["state"] == "refused":
                    results[name] = tagged
        if not self.snapshots:
            results[SET] = self._carry_set(revision, lines, results, False, named=False)
        failed = {name: result for name, result in results.items() if result["state"] in ("refused", "held")}
        summary = ("; ".join(f"{name}: {result['why']}" for name, result in sorted(failed.items()))[:REFUSAL]
                   if failed else f"carried at {revision[:12]}" + (f", tag {tag}" if tag else ""))
        return {"state": "failed" if failed else "done", "summary": summary, "revision": revision,
                "projects": results}

    def _push_tag(self, name: str, repo: Path, tag: str, commit: str, snapshot: str | None = None) -> dict:
        """The landing's tag on ``commit`` at the mirror (on its ``snapshot`` where the mirror takes those), where the
        landing remote has it on that commit; its branch holds the commit already (it was carried first)."""
        found = self._tag(repo, tag, commit, snapshot)
        commit = snapshot or commit
        if isinstance(found, str):
            return self._refuse(name, "tag", found)
        if not found:
            return {"state": "current", "tag": tag, "commit": commit}
        pushed = _run(repo, "push", "--quiet", self.remote, f"{commit}:refs/tags/{tag}")
        if pushed.returncode != 0:
            return self._refuse(name, "tag", f"the push of tag {tag} was refused: "
                                             f"{(pushed.stderr or pushed.stdout).strip()[-REFUSAL:]}")
        self.say(f"{name}: tag {tag} on {commit[:12]}")
        return {"state": "pushed", "tag": tag, "commit": commit}

    # -- one repository -------------------------------------------------------------------------------------------
    def _project(self, name: str, line: dict, tag: str | None, dry: bool, replace: bool = False) -> dict:
        project = self.workspace.projects().get(name)
        if project is None or not project.repo.is_dir():
            return self._skip(name, "not a project here (add it under [modules.ci.projects])")
        if self.snapshots:
            return self._carry_snapshot(project, line["commit"], str(line.get("branch") or "main"), tag, dry, replace)
        return self._push(name, project.repo, line["commit"], str(line.get("branch") or "main"), tag, dry)

    def _lacking(self, lines: dict, results: dict) -> list[str]:
        """The projects whose line the mirror does not hold, among those whose checkout has the mirror remote: the
        Set waits for them. A project carried here is judged by how that went (a dry run counts as carried); one
        not asked for is asked of the mirror. A project with no checkout here, or whose checkout has no such remote,
        is not on this mirror and holds nothing back."""
        lacking = []
        for name, line in sorted(lines.items()):
            done = results.get(name)
            if done is not None:
                if done["state"] == "refused":
                    lacking.append(name)
                continue
            project = self.workspace.projects().get(name)
            if project is None or not project.repo.is_dir() or self.remote not in git(project.repo, "remote").split():
                continue
            branch = str(line.get("branch") or "main")
            listed = _run(project.repo, "ls-remote", self.remote, f"refs/heads/{branch}")
            if listed.returncode != 0 or not listed.stdout.split() or listed.stdout.split()[0] != line["commit"]:
                lacking.append(name)
        return lacking

    def _set(self, revision: str, dry: bool) -> dict:
        if self.remote in git(self.home, "remote").split():
            repo = self.home
        else:
            project = self.workspace.projects().get(SET)
            if project is None or not project.repo.is_dir() or self.remote not in git(project.repo, "remote").split():
                return self._skip(SET, f"neither the Set's home nor a registered Set checkout has a remote "
                                       f"{self.remote}")
            repo = project.repo
        return self._push(SET, repo, revision, "main", None, dry)

    def _skip(self, name: str, why: str) -> dict:
        self.say(f"{name}: skipped ({why})")
        return {"state": "skipped", "why": why}

    def _refuse(self, name: str, branch: str, why: str) -> dict:
        self.say(f"{name} {branch}: refused, nothing was sent: {why}")
        return {"state": "refused", "branch": branch, "why": why}

    def _have(self, repo: Path, commit: str) -> bool:
        """Whether ``repo`` has the commit, once the landing remote was fetched when it did not."""
        if _run(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0:
            return True
        if self.landing in git(repo, "remote").split():
            _run(repo, "fetch", "--quiet", self.landing)
        return _run(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0

    def _there(self, repo: Path, ref: str) -> tuple[str | None, str | None]:
        """What the mirror's ``ref`` is at (None: it has none), and why it cannot be read."""
        listed = _run(repo, "ls-remote", self.remote, ref)
        if listed.returncode != 0:
            return None, f"{self.remote} cannot be read: {(listed.stderr or listed.stdout).strip()[-300:]}"
        return (listed.stdout.split()[0] if listed.stdout.split() else None), None

    def _fetch(self, repo: Path, branch: str) -> str | None:
        """Fetches the mirror's branch into ``repo``'s remote ref for it; why not, when it cannot."""
        fetched = _run(repo, "fetch", "--quiet", "--no-write-fetch-head", self.remote,
                       f"+refs/heads/{branch}:refs/remotes/{self.remote}/{branch}")
        if fetched.returncode != 0:
            return (f"{self.remote}'s {branch} cannot be fetched: "
                    f"{(fetched.stderr or fetched.stdout).strip()[-300:]}")
        return None

    def _push(self, name: str, repo: Path, commit: str, branch: str, tag: str | None, dry: bool) -> dict:
        if self.remote not in git(repo, "remote").split():
            return self._skip(name, f"its checkout has no remote {self.remote}")
        if not self._have(repo, commit):
            return self._refuse(name, branch, f"its checkout does not have {commit[:12]}, the commit the Set "
                                              f"records: fetch it from {self.landing}")
        ref = f"refs/heads/{branch}"
        there, unread = self._there(repo, ref)
        if unread:
            return self._refuse(name, branch, unread)
        if there:
            if unread := self._fetch(repo, branch):
                return self._refuse(name, branch, unread)
            if there != commit:
                if _run(repo, "merge-base", "--is-ancestor", commit, there).returncode == 0:
                    return self._refuse(name, branch, f"{self.remote}'s {branch} is at {there[:12]}, ahead of the "
                                                      f"line {commit[:12]}: it holds commits the Set does not name, "
                                                      "and nothing is forced: ask the owner which it should hold")
                if _run(repo, "merge-base", "--is-ancestor", there, commit).returncode != 0:
                    return self._refuse(name, branch, f"{self.remote}'s {branch} at {there[:12]} has diverged from "
                                                      f"the line {commit[:12]}, and nothing is forced: ask the owner "
                                                      "which it should hold")
        moves = there != commit
        refspecs = [f"{commit}:{ref}"] if moves else []
        tagged = False
        if tag:
            found = self._tag(repo, tag, commit)
            if isinstance(found, str):
                return self._refuse(name, branch, found)
            if found:
                refspecs.append(f"{commit}:refs/tags/{tag}")
                tagged = True
        if not refspecs:
            self.say(f"{name} {branch}: at {commit[:12]} already")
            return {"state": "current", "branch": branch, "commit": commit}
        from . import hooks
        found = hooks.carry_findings(repo, commit, ref, self.remote) if moves else []
        if found:
            return self._refuse(name, branch, "the scrub would refuse the commits it carries: "
                                              + "; ".join(found)[:REFUSAL])
        pushed = _run(repo, "push", "--quiet", *(["--dry-run"] if dry else []), self.remote, *refspecs)
        if pushed.returncode != 0:
            return self._refuse(name, branch, f"the push was refused: "
                                              f"{(pushed.stderr or pushed.stdout).strip()[-REFUSAL:]}")
        moved = f"{there[:12] if there else 'new'} -> {commit[:12]}" if moves else f"at {commit[:12]}"
        self.say(f"{name} {branch}: {moved}{f', tag {tag}' if tagged else ''}"
                 f"{' (dry: nothing was sent)' if dry else ''}")
        return {"state": "dry" if dry else "pushed", "branch": branch, "commit": commit, "from": there}

    # -- a mirror that takes snapshots ----------------------------------------------------------------------------
    def _keeps_history(self, repo: Path, landing: set[tuple | None] = frozenset()) -> str | None:
        """Why the mirror remote's URL in ``repo`` is not a mirror's: it is the landing remote's (or one of
        ``landing``, as repository_key tells them) or a private forge's, which keep the history, so nothing is sent
        there; None when it is one. A checkout names its remotes as it likes, so the name alone never decides what is
        forced."""
        urls = self.workspace.remote_urls(repo, self.remote)
        if not urls:
            return f"its remote {self.remote} has no URL, so it is not known where a push would go"
        for url in urls:
            if self.workspace.history_free(repo, self.remote, url) is None or repository_key(url, repo) in landing:
                return (f"its remote {self.remote} is {self.landing} or a private forge there, which keeps the "
                        f"history: {self.remote} takes snapshots only, so point it at the mirror")
        return None

    def _landing_itself(self, repo: Path, landing: list[tuple[str, Path, str]]) -> str | None:
        """Why the mirror remote may be the landing remote under a name no URL tells, asked before a push that is
        forced; None when what it holds says that it is another repository. ``landing`` is each repository that keeps
        the history, as (its name, a folder, the remote or path git reads from there). The landing remote alone holds
        landing refs, and two repositories hold the same refs only by chance: the mirror is read before and after
        each, so a push that arrives meanwhile hides nothing. What cannot be read is not known, so it refuses, and so
        does a remote that pushes elsewhere than to the one URL it is read from: all that is read says nothing of
        the repository the push would reach."""
        fetched = git(repo, "remote", "get-url", self.remote, check=False)
        if self.workspace.remote_urls(repo, self.remote, push_only=True) != [fetched]:
            return (f"its remote {self.remote} does not push to exactly the one URL it is read from (git remote "
                    f"get-url {self.remote}, and with --all --push, print them), so what a forced push would replace "
                    "is not known. Nothing is forced: give it one URL for both")

        def refs(where: Path, name: str) -> dict[str, str] | None:
            listed = _run(where, "ls-remote", "--refs", name)
            rows = [row.partition("\t") for row in listed.stdout.splitlines()]
            return {ref: commit for commit, _, ref in rows} if listed.returncode == 0 else None
        held = refs(repo, self.remote)
        if held is None:
            return f"{self.remote} cannot be read, so it is not known what a forced push would replace"
        if found := next((ref for ref in sorted(held) if ref.startswith("refs/landed/")), None):
            return (f"{self.remote} holds {found}, and only a remote wb lands to holds landing refs: it looks like "
                    f"{self.landing} under another URL. Nothing is forced: point it at the mirror, or, when it is the "
                    "mirror, delete its refs/landed refs there")
        for name, where, source in landing:
            theirs = refs(where, source)
            if theirs is None:
                return f"{name} cannot be read, so it is not known that {self.remote} is another repository"
            if theirs in (held, refs(repo, self.remote)):
                return (f"{self.remote} holds exactly the refs {name} holds, so it may be the same repository under "
                        "another URL. Nothing is forced: point it at the mirror, or, when it is the mirror, make a "
                        "branch there that the other does not have and run this again")
        return None

    def _carry_snapshot(self, project, commit: str, branch: str, tag: str | None, dry: bool, replace: bool) -> dict:
        """One project's branch on a mirror that takes snapshots: a snapshot of ``commit`` on what the mirror holds,
        nothing when it holds one already, and one in place of the landing remote's history only with ``replace``."""
        name, repo, space = project.name, project.repo, self.workspace
        remotes = git(repo, "remote").split()
        if self.remote not in remotes:
            return self._skip(name, f"its checkout has no remote {self.remote}")
        if self.landing not in remotes:
            return self._refuse(name, branch, f"its checkout has no remote {self.landing}, so it is not known that "
                                              f"{self.remote} is another repository")
        if why := self._keeps_history(repo):
            return self._refuse(name, branch, why)
        if not self._have(repo, commit):
            return self._refuse(name, branch, f"its checkout does not have {commit[:12]}, the commit the Set "
                                              f"records: fetch it from {self.landing}")
        ref = f"refs/heads/{branch}"
        there, unread = self._there(repo, ref)
        if there and not unread:
            unread = self._fetch(repo, branch)
        if unread:
            return self._refuse(name, branch, unread)
        kind, source = space.mirror_holds(project, commit, there)
        if kind == "foreign":  # it may be the snapshot of a landed commit this checkout has yet to fetch
            _run(repo, "fetch", "--quiet", self.landing)
            kind, source = space.mirror_holds(project, commit, there)
        spent = self._spent(repo, branch, dry)
        if kind == "history" and spent:
            return self._refuse(name, branch, spent)
        if kind == "history" and not replace:
            return self._refuse(name, branch, f"{self.remote}'s {branch} at {there[:12]} holds {self.landing}'s "
                                              f"history, and {self.remote} takes snapshots only: wb mirror "
                                              f"{self.remote} {name} --replace-history replaces it once with one "
                                              "snapshot of the line, by a forced push; every commit stays on "
                                              f"{self.landing}")
        if kind == "history" and (why := self._landing_itself(repo, [(self.landing, repo, self.landing)])):
            return self._refuse(name, branch, why)
        moves = source != commit
        if moves and (why := self._unpinned(repo, commit)):
            self.say(f"{name}: held back ({why})")
            return {"state": "held", "branch": branch, "why": why}
        snapshot = there
        if moves:
            try:
                snapshot = self._make(project, commit, there if kind == "snapshot" else None)
            except WorkspaceError as error:
                return self._refuse(name, branch, str(error))
            why = space.snapshot_rule(project, snapshot, ref, self.remote, there, {snapshot},
                                      permit=there if kind == "history" else None)
            if why:
                return self._refuse(name, branch, why)
        refspecs = [f"{snapshot}:{ref}"] if moves else []
        if tag:
            found = self._tag(repo, tag, commit, snapshot)
            if isinstance(found, str):
                return self._refuse(name, branch, found)
            if found:
                refspecs.append(f"{snapshot}:refs/tags/{tag}")
        tagged = len(refspecs) > int(moves)
        result = {"branch": branch, "commit": commit, "snapshot": snapshot, "from": there}
        if not refspecs:
            self.say(f"{name} {branch}: at the snapshot of {commit[:12]} already ({snapshot[:12]})")
            return {"state": "current", **result}
        from . import hooks
        found = hooks.carry_findings(repo, snapshot, ref, self.remote) if moves else []
        if found:
            return self._refuse(name, branch, "the scrub would refuse the snapshot: " + "; ".join(found)[:REFUSAL])
        replaces = kind == "history"
        if not (dry and replaces):  # the hook takes a replacement by its permit, which a rehearsal never writes
            options = ["--dry-run"] if dry else []
            if len(refspecs) > 1:
                options.append("--atomic")  # a tag never names a snapshot the branch did not take
            if replaces:
                why = self._replace(repo, repo, branch, there, snapshot, *options, refspecs=refspecs)
            else:
                pushed = _run(repo, "push", "--quiet", *options, self.remote, *refspecs)
                why = self._failed(pushed)
            if why:
                return self._refuse(name, branch, why)
        if moves and not dry:
            git(repo, "update-ref", f"refs/remotes/{self.remote}/{branch}", snapshot)
        moved = (f"{there[:12] if there else 'new'} -> {snapshot[:12]}, the snapshot of {commit[:12]}" if moves
                 else f"at {snapshot[:12]}")
        self.say(f"{name} {branch}: {moved}{', in place of the history it held' if replaces else ''}"
                 f"{f', tag {tag}' if tagged else ''}{' (dry: nothing was sent)' if dry else ''}")
        if replaces:
            result["left"] = self._left(name, repo, {ref, f"refs/tags/{tag}"} if tagged else {ref})
        return {"state": "dry" if dry else "pushed", **result}

    @staticmethod
    def _failed(pushed: subprocess.CompletedProcess) -> str:
        """Why a push was refused, or '' when it went through."""
        return (f"the push was refused: {(pushed.stderr or pushed.stdout).strip()[-REFUSAL:]}"
                if pushed.returncode != 0 else "")

    @contextlib.contextmanager
    def _claim(self, holder: Path, branch: str):
        """Whether this run alone may replace the mirror's branch, or settle what a run before it left, for the block.
        The lock is the system's, on a file in ``holder``'s git folder, so it ends with the process that has it."""
        path = common_dir(holder) / "wb" / "replacing" / self.remote / f"{branch}.lock"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = open(path, "ab")
        except OSError as error:
            raise WorkspaceError(f"{path} cannot be opened, so nothing is replaced: {error}") from None
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                mine = True
            except BlockingIOError:
                mine = False
            except OSError as error:
                raise WorkspaceError(f"{path} cannot be locked, so nothing is replaced: {error}") from None
            yield mine

    def _busy(self, branch: str) -> str:
        return (f"another run is replacing what {self.remote}'s {branch} holds now, and this one leaves it alone: run "
                "this again once that one has ended")

    def _spent(self, holder: Path, branch: str, dry: bool) -> str:
        """Why no history is replaced on the mirror's branch now, or ''. A permit whose run has ended is settled first;
        one whose run is still going is left to it. A rehearsal settles nothing and says what it found."""
        permit = self.workspace.permit_ref(self.remote, branch)
        cut = ""
        if git(holder, "rev-parse", "-q", "--verify", permit, check=False):
            with self._claim(holder, branch) as mine:
                if not mine:
                    return self._busy(branch)
                if not dry:
                    self._settle(holder, branch)
                elif was := git(holder, "rev-parse", "-q", "--verify", permit, check=False):
                    cut = (f"a run that replaced {was[:12]} on {self.remote}'s {branch} was cut short ({permit} is "
                           "still there). It may have arrived, so it counts as the one replacement, and nothing is "
                           f"forced again: ask the owner which it should hold (git update-ref -d {permit} in "
                           f"{holder} would allow one more)")
        return self.workspace.replaced_once(holder, self.remote, branch) or cut

    def _settle(self, holder: Path, branch: str):
        """A permit found with the claim held is a replacement that was cut short, and the mirror may have taken it: its
        tip is kept as a replaced one, so that nothing is forced there again unless the owner says so."""
        permit, kept = (named(self.remote, branch) for named in (self.workspace.permit_ref, self.workspace.kept_ref))
        if was := git(holder, "rev-parse", "-q", "--verify", permit, check=False):
            if not git(holder, "rev-parse", "-q", "--verify", kept, check=False):
                git(holder, "update-ref", kept, was)
            git(holder, "update-ref", "-d", permit)

    def _replace(self, repo: Path, holder: Path, branch: str, there: str, sent: str, *options: str,
                 refspecs: list[str]) -> str:
        """The one forced push: ``sent`` in place of ``there``, by a lease on it, from ``repo``. '' when it went
        through, else why not. ``holder`` is the repository that has the old tip. The permit names that tip there
        from before the push until it is known what came of it, and then the kept ref does, unless the mirror says
        that the push did not arrive; what cannot be told counts as arrived. The claim is held all that time, so no
        other run takes the permit for one that was left behind."""
        ref = f"refs/heads/{branch}"
        permit, kept = (named(self.remote, branch) for named in (self.workspace.permit_ref, self.workspace.kept_ref))
        with self._claim(holder, branch) as mine:
            if not mine:
                return self._busy(branch)
            self._settle(holder, branch)
            if git(holder, "rev-parse", "-q", "--verify", kept, check=False):  # it was not there a moment ago
                return (f"another run replaced what {self.remote}'s {branch} held meanwhile ({kept} is there now): run "
                        f"this again to see what {self.remote} holds")
            git(holder, "update-ref", permit, there)
            arrived = True
            try:
                why = self._failed(_run(repo, "push", "--quiet", *options, f"--force-with-lease={ref}:{there}",
                                        self.remote, *refspecs))
                arrived = not why or self._may_hold(repo, holder, ref, sent)
            finally:
                if arrived:
                    git(holder, "update-ref", kept, there)
                git(holder, "update-ref", "-d", permit, check=False)
        return why + (f". It may have arrived all the same, so {kept} keeps {there[:12]}: run this again to see what "
                      f"{self.remote} holds" if why and arrived else "")

    def _may_hold(self, repo: Path, holder: Path, ref: str, sent: str) -> bool:
        """Whether the mirror's ``ref`` may be at ``sent`` or past it after a push that failed: not when it can be
        read and is at a commit that does not reach it. A commit not known here is fetched to ask that, into a folder
        that is gone afterwards: no ref names it, and a repository never gets what someone else put on the mirror."""
        tip, unread = self._there(repo, ref)
        if unread or not tip:
            return bool(unread)
        known = next((one for one in (repo, holder)
                      if _run(one, "cat-file", "-e", f"{tip}^{{commit}}").returncode == 0), None)
        if known is not None:
            return _run(known, "merge-base", "--is-ancestor", sent, tip).returncode == 0
        with tempfile.TemporaryDirectory(prefix="wb-mirror-") as folder:
            info = Path(folder) / "info"
            info.mkdir()
            objects = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects")
            (info / "alternates").write_text(objects + "\n", encoding="utf-8")
            aside = {"GIT_OBJECT_DIRECTORY": folder}  # new objects go there; the repository's own are read as well
            _run(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
                 "--no-prune", "--no-recurse-submodules", "--refmap=", self.remote, ref, env=aside)
            # 1 alone says that it does not reach it: a tip that did not come is an error here, so it is not known
            return _run(repo, "merge-base", "--is-ancestor", sent, tip, env=aside).returncode != 1

    def _make(self, project, commit: str, parent: str | None) -> str:
        """The snapshot of ``commit`` on ``parent``, as an object in the checkout: a function of the two and of the
        checkout's identity, so making it twice makes one commit. Its message credits whom ``commit`` credits."""
        repo = project.repo
        name, email = (git(repo, "config", key, check=False) for key in ("user.name", "user.email"))
        if not name or not email:
            raise WorkspaceError("its checkout has no user.name and user.email: set the identity its snapshots are "
                                 "published as (git config user.name ...)")
        tree, when = git(repo, "show", "-s", "--format=%T %ct", commit).split()
        identity = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
                    for key, value in (("NAME", name), ("EMAIL", email), ("DATE", f"@{when} +0000"))}
        made = subprocess.run(["git", "-c", "i18n.commitEncoding=UTF-8", "commit-tree", "--no-gpg-sign", tree,
                               *(["-p", parent] if parent else []), "-F", "-"], cwd=repo, capture_output=True,
                              text=True, encoding="utf-8", input=snapshot_message(repo, project.name, commit),
                              env={**os.environ, **GIT_ENV, **identity})
        if made.returncode != 0:
            raise WorkspaceError(f"the snapshot of {commit[:12]} could not be made: {made.stderr.strip()[-300:]}")
        return made.stdout.strip()

    def _snapshot_of(self, name: str, repo: Path, commit: str, tip: str) -> str | None:
        """The snapshot of ``commit`` on the mirror's branch at ``tip``, or None when it was never carried."""
        listed = _run(repo, "log", "--format=%H", "--fixed-strings", f"--grep=Source-Commit: {commit}", tip)
        for found in listed.stdout.split():
            if self.workspace.snapshot_source(repo, found) == commit:
                return found
        return None

    def _left(self, name: str, repo: Path, sent: set[str]) -> list[str]:
        """The other branches and tags the mirror holds after a replacement: old history may still be reached from
        them, and Workbench deletes none."""
        listed = _run(repo, "ls-remote", "--refs", "--heads", "--tags", self.remote)
        left = sorted(line.partition("\t")[2].strip() for line in listed.stdout.splitlines())
        left = [ref for ref in left if ref and ref not in sent]
        if left:
            self.say(f"{name}: {self.remote} still holds {', '.join(left)}, which may reach the old history; "
                     f"Workbench deletes none of them, and a tag is deleted at {self.remote} itself")
        return left

    def _unpinned(self, repo: Path, commit: str) -> str | None:
        """Why the project waits: its set.pin at ``commit`` names a commit the mirror's public Set does not hold, so a
        build from the mirror would not find it. None when it holds it, or the project has no set.pin."""
        shown = _run(repo, "show", f"{commit}:set.pin")
        if shown.returncode != 0:
            return None
        try:
            pin = str(json.loads(shown.stdout)["set"])
        except (ValueError, KeyError, TypeError):
            return "its set.pin cannot be read, so it is not known which public Set it needs"
        if self._public is None:
            self._public = self._public_there()
        public, tip, why = self._public
        if why:
            return f"its set.pin names {pin[:12]}, and {why}"
        if public is not None and tip and _run(public, "merge-base", "--is-ancestor", pin, tip).returncode == 0:
            return None
        return (f"its set.pin names {pin[:12]}, which the public Set on {self.remote} does not hold: carry the public "
                f"Set first (wb mirror {self.remote} set), and land a new set.pin when that is not enough")

    def _public_there(self) -> tuple[Path | None, str | None, str]:
        """The public Set's repository here, what the mirror's branch of it is at (None: the mirror has none), and
        what to do first when that cannot be known ('': nothing)."""
        from . import public
        try:
            if public.settings(self.workspace) is None:
                return None, None, (f"no public Set is kept here: set [workspace.public] and carry it to {self.remote} "
                                    "first")
            kept = public.Public(self.workspace)
            if self.remote not in git(kept.repo, "remote").split():
                return None, None, (f"the public Set's repository has no remote {self.remote}: add it there, and carry "
                                    f"the public Set first (wb mirror {self.remote} set)")
            tip, unread = self._there(kept.repo, f"refs/heads/{kept.branch}")
            return kept.repo, tip, f"the public Set there cannot be told: {unread}" if unread else ""
        except WorkspaceError as error:
            return None, None, f"the public Set cannot be read: {error}"

    def _carry_public(self, dry: bool, replace: bool, named: bool) -> dict:
        """The public Set in place of the Set: its branch as it is, fast-forward, or with ``replace`` in place of the
        Set's own history or of what the public Set was before its reroot. The Set's own history is told from the
        Set's home and never fetched into the public Set's repository."""
        from . import hooks, public
        if public.settings(self.workspace) is None:
            why = (f"the Set's own history never goes to {self.remote}, which takes snapshots only, and "
                   "[workspace.public] names no public Set to carry in its place")
            return self._refuse(SET, "main", why) if named else self._skip(SET, why)
        try:
            kept = public.Public(self.workspace)
        except WorkspaceError as error:
            return self._refuse(SET, "main", str(error))
        repo, branch, tip = kept.repo, kept.branch, kept.tip()
        if self.remote not in git(repo, "remote").split():
            return self._skip(SET, f"the public Set's repository has no remote {self.remote}")
        checkout = self.workspace.projects().get(SET)
        sets = [("the Set's", self.home)]  # where the Set's own history is; each reads its remotes' URLs its own way
        if checkout is not None and checkout.repo.is_dir():
            sets.append(("the Set checkout's", checkout.repo))
        landing = {repository_key(url, where) for _, where in sets
                   for url in (str(where), *self.workspace.remote_urls(where, self.landing))}
        if why := self._keeps_history(repo, landing):
            return self._refuse(SET, branch, why)
        if tip is None:
            return self._refuse(SET, branch, "the public Set has no commit yet: wb public makes the first one")
        ref = f"refs/heads/{branch}"
        there, unread = self._there(repo, ref)
        if unread:
            return self._refuse(SET, branch, unread)
        self._public = repo, there, ""
        result = {"branch": branch, "commit": tip, "from": there}
        if there == tip:
            self.say(f"{SET} {branch}: the public Set is at {tip[:12]} already")
            return {"state": "current", **result}
        replaces, holder = False, repo
        if there and _run(repo, "merge-base", "--is-ancestor", there, tip).returncode != 0:
            if _run(repo, "merge-base", "--is-ancestor", there, public.REROOTED).returncode == 0:
                holds, stays = "the public Set from before its reroot", f"the public Set's {public.REROOTED}"
            elif (_run(self.home, "merge-base", "--is-ancestor", there, "refs/heads/main").returncode == 0
                  and not self._on_public(repo, tip, there)):
                holds, stays, holder = "the Set's own history", "the Set's home", self.home
            else:
                return self._refuse(SET, branch, f"{self.remote}'s {branch} at {there[:12]} has diverged from the "
                                                 f"public Set {tip[:12]}, and nothing is forced: ask the owner which "
                                                 "it should hold")
            if why := self._spent(holder, branch, dry):
                return self._refuse(SET, branch, why)
            if not replace:
                return self._refuse(SET, branch, f"{self.remote}'s {branch} at {there[:12]} holds {holds}: wb "
                                                 f"mirror {self.remote} {SET} --replace-history replaces it once with "
                                                 f"the public Set, by a forced push; every commit stays in {stays}")
            keeps = [("the Set's home", self.home, str(self.home)),
                     *((f"{whose} {self.landing}", where, self.landing) for whose, where in sets
                       if self.landing in git(where, "remote").split())]
            if why := self._landing_itself(repo, keeps):
                return self._refuse(SET, branch, why)
            replaces = True
        if found := hooks.carry_findings(repo, tip, ref, self.remote):
            return self._refuse(SET, branch, "the scrub would refuse the commits it carries: "
                                             + "; ".join(found)[:REFUSAL])
        if replaces and not dry:
            why = self._replace(repo, holder, branch, there, tip, refspecs=[f"{tip}:{ref}"])
        else:
            options = ["--dry-run"] if dry else []
            if replaces:
                options.append(f"--force-with-lease={ref}:{there}")
            why = self._failed(_run(repo, "push", "--quiet", *options, self.remote, f"{tip}:{ref}"))
        if why:
            return self._refuse(SET, branch, why)
        self._public = repo, tip, ""  # a rehearsal counts as carried: the projects after it are judged as they will be
        self.say(f"{SET} {branch}: the public Set, {there[:12] if there else 'new'} -> {tip[:12]}"
                 f"{', in place of the history it held' if replaces else ''}"
                 f"{' (dry: nothing was sent)' if dry else ''}")
        if replaces:
            result["left"] = self._left(SET, repo, {ref})
        return {"state": "dry" if dry else "pushed", **result}

    def _on_public(self, repo: Path, tip: str, there: str) -> bool:
        """Whether ``there``, a commit of the Set's home, stands on a commit of the public Set: someone made it on the
        mirror's branch, and it is not the Set's own history though the Set took it in since. True too when that
        cannot be read to its end."""
        from . import public
        rerooted = git(repo, "rev-parse", "-q", "--verify", public.REROOTED, check=False)
        roots = _run(repo, "rev-list", "--max-parents=0", tip, *([rerooted] if rerooted else []))
        if roots.returncode != 0 or self.workspace.shallow(repo) or self.workspace.shallow(self.home):
            return True
        return any(_run(self.home, "merge-base", "--is-ancestor", root, there).returncode == 0
                   for root in roots.stdout.split())

    def _tag(self, repo: Path, tag: str, commit: str, snapshot: str | None = None) -> bool | str:
        """Whether the tag is to be pushed (True), is on the mirror already (False), or why not (a string): the
        landing remote must have it on the line's commit, and the mirror must not have it elsewhere than on that
        commit (on its ``snapshot``, where the mirror takes those)."""
        def peeled(remote: str) -> tuple[bool, str | None]:
            """Whether ``remote`` could be read, and the commit its tag names there (None: it has no such tag)."""
            listed = _run(repo, "ls-remote", remote, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
            if listed.returncode != 0:
                return False, None
            found = {}
            for line in listed.stdout.splitlines():
                sha, _, name = line.partition("\t")
                found[name.strip()] = sha.strip()
            return True, found.get(f"refs/tags/{tag}^{{}}") or found.get(f"refs/tags/{tag}")
        read, landed = peeled(self.landing) if self.landing in git(repo, "remote").split() else (False, None)
        if not read:
            return f"tag {tag}: {self.landing} cannot be read here, so it is not known to name the line"
        if landed != commit:
            return (f"tag {tag} is not on the line {commit[:12]} at {self.landing}"
                    + (f" (it names {landed[:12]})" if landed else "") + ": a tag goes on a landed commit")
        read, mirrored = peeled(self.remote)
        if not read:
            return f"tag {tag}: {self.remote} cannot be read"
        if mirrored and mirrored != (snapshot or commit):
            return (f"{self.remote} has tag {tag} on {mirrored[:12]}, not on {(snapshot or commit)[:12]}, and nothing "
                    "is forced")
        return not mirrored


def pay(workspace: Workspace, store: Path, remote: str, say=_say) -> list[dict]:
    """Runs every step still owed to ``remote`` by a landed landing, oldest first, and records how each went; a step
    owed to a mirror that no longer follows is dropped and never run. What each step did, by landing."""
    from wb_core import landing as landings
    key = landings.MIRROR + remote
    follows = remote in workspace.following()
    mirror = Mirror(workspace, remote, say=say) if follows else None
    done = []
    for record in landings.mirrors_due(store, remote):
        due = record.get(key) or {}
        if mirror is None:
            summary = (f"{remote} no longer follows landings ([workspace.mirror.{remote}] follow is not true): "
                       f"wb mirror {remote} carries it by hand")
            landings.move(store, record["id"], record["state"], **{key: {**due, "state": "dropped",
                                                                         "summary": summary}})
            done.append({"landing": record["id"], "state": "dropped", "summary": summary})
            continue
        if record.get("state") != "landed":
            continue  # its branches are not all on the landing remote yet: the mirror never gets ahead of it
        tries = int(due.get("tries") or 0) + 1
        try:
            result = mirror.follow(record)
            state, summary = result["state"], result["summary"]
        except Exception as error:  # the landing stands whatever happens here
            state, summary = "failed", str(error) or type(error).__name__
        current = landings.read(store, record["id"]) or record
        landings.move(store, record["id"], current["state"],
                      **{key: {"state": state, "tries": tries, "summary": summary}})
        if state == "failed":
            say(f"warning: landing {record['id']}'s step on mirror {remote} did not succeed ({summary}); the landing "
                f"stands, and the next wb land runs it again (or wb mirror {remote})")
        done.append({"landing": record["id"], "state": state, "summary": summary})
    return done


def behind(workspace: Workspace) -> dict[str, int]:
    """How many landings still owe each mirror that follows its step, by mirror name (each following mirror is
    named, 0 when it is current)."""
    from wb_core import landing as landings
    names = workspace.following()
    store = workspace.store_root() if names else None
    if store is None:
        return {}
    return {name: len(landings.mirrors_due(store, name)) for name in names}


def main(args) -> int:
    try:
        workspace = Workspace()
        mirror = Mirror(workspace, args.remote)
        result = mirror.carry(list(args.projects or []), tag=args.tag, dry=args.dry, replace=args.replace_history)
        store = workspace.store_root()
        if not args.projects and not args.dry and store is not None:
            paid = pay(workspace, store, args.remote, say=_say)
            if paid:
                result["landings"] = paid
                if any(step["state"] == "failed" for step in paid):
                    result["state"] = "refused"
    except WorkspaceError as error:
        _say(str(error))
        return 2
    if args.json:
        print(json.dumps(result, indent=1))
    return 1 if result["state"] == "refused" else 0
