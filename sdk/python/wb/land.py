"""wb land: move projects' lines in the Set, the only route to a set-named branch.

    wb land                          HEAD of the worktree you stand in (or of every member of your Work)
    wb land cubature=<ref> ...       named projects at refs of their own repositories
    wb land --add cubature=<url>     a project's first line, with the url a public repository carries
    wb land --branch B cubature=<ref> also make B the branch the Set tracks for it (see --branch below)
    wb land ... --tag v1.2           also tag each landed commit on its remote, as part of the publish
    wb land a=<ref> b=<ref> --only a land only a of what was asked
    wb land --dry                    validate and compose only: nothing is published (open to anyone)
    wb land --reroot a=<ref> b=<ref> re-root: each line takes a commit on a new history with its line's tree

An edit of the Set itself is wb set's (wb/setcmd.py), one landing per edit through this Lander: a hold, a third
entry, a platform value or a doctor.exempt entry.

--reroot is for a project whose history was replaced by a new one holding the same tree (a squash onto a new root, or
a rewrite of the commits above an unchanged root).
Each commit's tree must be the tree of the commit its line names, and the commit must not descend from the line (a
parentless root, a short new history such as a release root and the landed tree on it, or commits rewritten above a
root the old history shares are all accepted); a commit that differs, or that has the line in its own history, is
refused. No gate check runs, set.reach is not asked and no pass is needed: a pass and the
Store's files are keyed by tree, so the Set commit changes each line's commit field and nothing else (every artifact's
SHA-256, file, glob and check stays). Name every re-rooted project in one invocation, so one Set commit moves them
all. A re-root never forces a branch: each set-named branch must hold the commit already (the owner moves it on the
forge first) or fast-forward to it, else it is refused before anything is submitted, and the publish (landing refs,
rehearsal, the Set commit, the record, recovery by the next wb land) is a landing's like any other. Nothing else lands
with it: no --add, --branch, --tag, hold, third entry, platform value or doctor.exempt entry. A pass whose key reads
a re-rooted line (a consumer whose [uses] names it) has a new key under the new set, so that consumer's checks run
again at its next landing.

--branch names the branch the Set tracks for each landed project, which the landing moves: never the branch the
commit comes from. Naming another branch than the line's changes the tracked branch, and is said; it works at the
commit the line names already (the line moves, the new branch takes the commit only as a fast-forward, and the
commit's recorded gate passes stand). Onto a branch other than the remote's default it is refused unless
--move-branch is given too, so a --branch meant as "where the commit comes from" moves nothing.

What happens, in order:

1. Any unfinished landing is finished (its Set commit exists: its branches are fast-forwarded, no check runs) or
   cleaned up (it stopped before the Set moved: its landing refs are deleted).
2. Each project's remote is fetched; a commit that does not descend from its line is refused with the git command
   that fixes it. Where pushes are scrubbed (wb setup's hook), the commits each set-named branch would gain are
   scrubbed here, so a push the scrub would refuse ends the landing before a check runs, a dry landing too. The
   head of the Set is exported for the job.
3. Each commit's gate checks run (ci.run, and ci.host-run for the host checks its gate lists; a pass already
   recorded stands), outside the lock, producers first: a project that uses another one landing with it runs
   against the would-be set holding that one's new line.
4. set.reach composes the would-be set and names every consumer the landing reaches (its [uses] names a project
   whose files changed, its tools read a moved project's tree, it uses a moved third entry, or it builds with
   {gradle} and the platform moved); each one with no pass under its new key runs its gate checks against that set.
5. set.land takes lock set, checks every pass again at the head, applies the Set gate (no private URL, no launch with
   two builds of one mod id), composes set.json and its commit body, scrubs them with every ref name, and writes the
   landing record.
6. Here, with the caller's own git: each commit is pushed to refs/landed/<id> on its remote, and the push of each
   set-named branch is rehearsed (git push --dry-run: the pre-push hook judges the commits the branch would gain,
   and the remote says whether it is a fast-forward), so a push that would be refused ends the landing here, with
   nothing moved; the Set commit is made with plumbing in the Set's bare home and becomes the head (pushed
   fast-forward to the Set's remote when it has one; this is the commit point); each set-named branch is
   fast-forwarded and tagged when --tag names a tag; the landing refs are deleted.
7. When [modules.release.landing] names a store channel, release.land-copy copies the artifacts it lists of each
   moved line into it, from the Store by the SHA-256 the new set names, so a plain clone pinned to that revision
   finds them in the mirror. A copy that fails leaves the landing as it is: it is recorded, and the next wb land runs
   it again.
8. When [workspace.public] names a repository, the public Set (wb public: a derived copy of the Set that carries
   only its public lines) takes one commit on its previous one if what it holds changed. A failure there leaves the
   landing as it is: it is recorded, and the next wb land runs it again.
9. For each mirror that follows landings ([workspace.mirror.<name>] follow = true; none does by default), once every
   branch is on the landing remote, the lines of the projects that moved, the landing's tag and the Set are carried
   there as wb mirror carries them (wb/mirror.py: snapshots and the public Set, where history = false), with that
   remote's own credentials and never the landing token. A failure there leaves the landing as it is: the step
   mirror:<name> is recorded as owed, and the next wb land (or wb mirror <name>) runs it again.

A failure before the Set moves leaves every branch as it was. A failure after it leaves 'landed, branch behind',
which the next wb land (or wb work sync) finishes from the record: it pushes the branch again, and takes a branch
that already holds its line (a pull request merged it) as moved. While the push is still refused, each wb land says
why, and the landing's job gives lock set back at once.

A pull request is marked merged on its forge once its branch lands. The branch moves by a plain fast-forward push,
and Forgejo (and Gitea) with "Autodetect manual merge" on (repository settings, Pull requests) marks merged each open
pull request into that branch whose head the branch now holds. A head that was rebased before it landed (a commit that
does not descend from its line is refused, so a branch behind it is rebased first) never reaches the branch, so once
the landing is landed, wb land marks it itself (forge.mark_landed): for each project's set-named branch, the open pull
request into it whose head branch is a local branch at the landed commit is marked merged as that commit (Do
"manually-merged" with MergeCommitID, which needs the repository's "Allow manual merge" setting on). A pull request
whose head the branch holds is left to autodetect (off by default: with it off, that pull request stays open; with
it on, a pull request from a branch with no commits of its own is marked merged at the next push too). None, or several, is a warning, and nothing is marked. Only a remote
over http(s) that answers as Forgejo is asked, with the credential git pushes with; a failure there is a warning that
names the pull request and never fails or undoes the landing.

Who lands, and as whom (wb/landers.py): with [modules.ci] landers set, wb land goes on only for a caller [modules.ci]
lander_command names as one of them, and is refused before anything is fetched, checked or pushed otherwise; set.land
refuses a caller the list does not hold as well (wb land sends the name). wb work sync then leaves an open landing to
a lander. A dry landing (--dry) is open to anyone, since it moves no ref and publishes nothing: one by a non-lander
fetches, leaves an open landing to a lander (it says what is open), reads no landing token, takes project targets
only (a hold, third entry, platform value, doctor.exempt entry or set=<ref> changes the Store or the Set, and is
refused), runs the scrub, the checks and set.reach, then set.land dry=true, and ends with the exact command to hand
over: validated. Hand it to <lander>: wb land <project>=<full sha> .... A dry set.land writes no landing record and
gives lock set back at once. set.land, set.reach and release.land-copy are plumbing of wb land (internal = "land"):
the daemon runs them only when wb land submits them. With [modules.ci] landing_token_file set,
every push to the landing remote and every forge call of a landing authenticate as [modules.ci] landing_user with
that token, never with the caller's own credential, and before the Set moves the forge is asked whether that
credential may push each set-named branch and the Set's main (git push --dry-run never asks its branch protection),
so a forge that protects them for the landing account alone refuses nothing mid-landing."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import landers
from .client import caller
from .workspace import GIT_ENV, Workspace, WorkspaceError, git


SET = "set"  # the Set's own repository, as a ci project
REFUSAL = 1500  # how much of a refused push's words are shown: a hook's findings come before git's own last line
LAND_COPY = "release.land-copy"  # the store copy a landing makes once its Set moved


def _say(text: str):
    print(f"wb land: {text}", file=sys.stderr)


class Lander:
    def __init__(self, workspace: Workspace, client, say=_say):
        self.workspace = workspace
        self.client = client
        self.say = say
        self.remote = workspace.remote  # [workspace] remote: where landings are published, in the home and each project
        configured = str((workspace.values.get("workspace") or {}).get("set") or "")
        if not configured:
            raise WorkspaceError("no Set on this machine: set [workspace] set to the Set's bare home")
        self.home = Path(configured)
        if not (self.home / "HEAD").is_file():
            raise WorkspaceError(f"{self.home} is not a bare repository: [workspace] set names the Set's bare home")
        store = workspace.store_root()
        if store is None:
            raise WorkspaceError("no Store: set [paths] out (the Store is <out>/store)")
        self.store = store
        self.sets = self.store.parent / "sets"
        self.gate = landers.Gate(workspace.ci)  # [modules.ci] landers and the landing credential
        self._lander: tuple | None = None

    # -- who lands ----------------------------------------------------------------------------------------------
    def authorize(self) -> str | None:
        """The lander's name when [modules.ci] landers is set (None when anyone may land); anyone else is refused
        with a WorkspaceError before anything is fetched, checked or pushed. The landing credential, when one is
        configured, is read here too, so a missing token file refuses the landing before it starts."""
        if self._lander is None:
            name = self.gate.check()
            self.gate.token()
            self._lander = (name,)
        return self._lander[0]

    def editing(self, what: str, dry: bool):
        """Asked by an edit of the Set (wb set, or an old wb land flag) before it seeds anything into the Store: a
        real edit is a lander's (authorize); a dry one by a caller the landers list does not hold is refused, since
        the edit changes the Store or the Set."""
        if dry and not self.gate.allows():
            raise WorkspaceError(self._not_a_landers(what))
        if not dry:
            self.authorize()

    def _not_a_landers(self, what: str) -> str:
        return (f"a dry landing by a non-lander takes project targets only; {what} changes the Store or the Set. "
                f"Nothing was checked: hand the landing to {' or '.join(self.gate.landers)}")

    def _push_env(self) -> dict:
        """git's environment for each push to the landing remote: the landing credential's, when one is configured."""
        return {**os.environ, **GIT_ENV, **self.gate.git_env()}

    # -- the Set ------------------------------------------------------------------------------------------------
    def fetch(self):
        """Brings the bare home's main to the Set's remote: a landing made elsewhere is built on, never raced. A
        home that has commits the remote lacks, or that diverged from it, is refused with what to do."""
        if not self._remote():
            return
        done = subprocess.run(["git", "fetch", "--quiet", self.remote,
                               f"+refs/heads/main:refs/remotes/{self.remote}/main"],
                              cwd=self.home, capture_output=True, text=True)
        if done.returncode != 0:
            raise WorkspaceError(f"cannot fetch the Set's remote, so nothing can land: {done.stderr.strip()[-300:]}")
        local = git(self.home, "rev-parse", "--verify", "refs/heads/main")
        remote = git(self.home, "rev-parse", "--verify", f"refs/remotes/{self.remote}/main")
        if local == remote:
            return
        def ancestor(a, b):
            return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=self.home).returncode == 0
        if ancestor(local, remote):
            git(self.home, "update-ref", "refs/heads/main", remote, local)
            self.say(f"the Set moved elsewhere: {local[:12]} -> {remote[:12]}")
        elif ancestor(remote, local):
            raise WorkspaceError(f"the Set's home has commits its remote lacks ({remote[:12]}..{local[:12]}): a "
                                 f"landing stopped before its push; push them with git -C <home> push {self.remote} main")
        else:
            raise WorkspaceError(f"the Set's home ({local[:12]}) and its remote ({remote[:12]}) have diverged; "
                                 "nothing lands until one of them is chosen")

    def head(self) -> tuple[str, str]:
        from wb_core import setfile
        revision = git(self.home, "rev-parse", "--verify", "refs/heads/main")
        text = git(self.home, "show", f"{revision}:set.json") + "\n"
        setfile.parse(text)
        return revision, text

    def export(self, revision: str, text: str, head: bool = False) -> Path:
        from wb_core import setfile
        path = setfile.export(self.sets, revision, text)
        if head:
            setfile.write_head(self.sets, revision)
        return path

    def _remote(self) -> bool:
        return self.remote in git(self.home, "remote").split()

    # -- reconcile ----------------------------------------------------------------------------------------------
    def reconcile(self) -> list[str]:
        """Finishes or cleans up each landing a publish left open whose job has ended. Only a lander does: anyone
        else is refused (see authorize), and wb work sync and a non-lander's dry landing ask open() instead."""
        from wb_core import landing as landings
        self.authorize()
        done = []
        for record in landings.unfinished(self.store):
            if not self._ended(record):
                continue
            if record["state"] == "set-pushed":
                self.say(f"finishing landing {record['id']}: its Set commit exists, so its branches move now")
                finished = self.finish(record)
                done.append(f"{record['id']} finished" if finished["state"] == "landed" else
                            f"{record['id']} still behind")
            else:
                self.say(f"cleaning up landing {record['id']}: it stopped before the Set moved")
                self._drop_refs(record)
                landings.move(self.store, record["id"], "abandoned", why=record.get("why") or "its publish stopped",
                              refs_dropped=True)
                done.append(f"{record['id']} cleaned up")
        for record in landings.with_refs(self.store):
            self._drop_refs(record)
            landings.move(self.store, record["id"], "abandoned", refs_dropped=True)
            done.append(f"{record['id']} landing refs removed")
        for record in landings.copies_due(self.store):
            if self._copy_ready(record):
                self.say(f"landing {record['id']} still owes its store copy: running it now")
                copied = self.copy(record["id"])
                done.append(f"{record['id']} store copy {copied['state'] if copied else 'not due'}")
        for record in landings.publics_due(self.store):
            # A pending step is the publishing CLI's to run, once its landing's job has ended; a failed one runs now.
            if (record.get("public") or {}).get("state") != "pending" or self._ended(record):
                self.say(f"landing {record['id']} still owes its public Set step: running it now")
                published = self.public(record["id"])
                done.append(f"{record['id']} public Set {published['state'] if published else 'not due'}")
        for name in self._owed_mirrors():
            for step in self.mirror(name):
                done.append(f"{step['landing']} mirror {name} {step['state']}")
        return done

    def open(self) -> list[str]:
        """The landings a publish left open, by id and state, for a caller who may not finish them."""
        from wb_core import landing as landings
        return [f"{r['id']} ({r['state']})" for r in landings.unfinished(self.store)]

    def _ended(self, record: dict) -> bool:
        if time.time() > record.get("deadline", 0):
            return True
        try:
            return self.client.job(record["job"]).refresh().state in ("settled", "cancelled", "interrupted")
        except Exception:  # an unknown job cannot be holding the publish
            return True

    def _repo(self, name: str) -> Path:
        project = self.workspace.projects().get(name)
        if project is None or not project.repo.is_dir():
            raise WorkspaceError(f"{name} is not a project here: add it under [modules.ci.projects]")
        return project.repo

    def _drop_refs(self, record: dict):
        for name in record.get("projects") or {}:
            subprocess.run(["git", "push", "--quiet", self.remote, f":refs/landed/{record['id']}"], cwd=self._repo(name),
                           capture_output=True, env=self._push_env())

    # -- landing ------------------------------------------------------------------------------------------------
    def land(self, targets: dict[str, str], *, urls: dict[str, str] | None = None, branch: str | None = None,
             deadline: float = 600, dry: bool = False, stop_after: str | None = None, holds: dict | None = None,
             drop_holds: list | None = None, third: dict | None = None, platform: dict | None = None,
             tag: str | None = None, only: list[str] | None = None, doctor_exempt: dict | None = None,
             doctor_unexempt: list | None = None, move_branch: bool = False, reroot: bool = False) -> dict:
        from wb_core import setfile
        # A real landing is a lander's, asked before anything is fetched, checked or pushed. A dry one is open to
        # anyone: one by a caller the landers list does not hold proves a landing for a lander to make (see _handoff).
        other = dry and not self.gate.allows()
        lander = None if other else self.authorize()
        if other:
            changes = [flag for flag, given in (("set=<ref>", SET in targets), ("--hold", holds),
                                                ("--drop-hold", drop_holds), ("--third", third),
                                                ("platform.<key>", platform), ("--doctor-exempt", doctor_exempt),
                                                ("--doctor-unexempt", doctor_unexempt)) if given]
            if changes:
                raise WorkspaceError(self._not_a_landers(changes[0]))
        if reroot:
            extra = [flag for flag, given in (("--add", urls), ("--branch", branch), ("--hold", holds),
                                              ("--drop-hold", drop_holds), ("--third", third),
                                              ("platform.<key>", platform), ("--tag", tag),
                                              ("--doctor-exempt", doctor_exempt),
                                              ("--doctor-unexempt", doctor_unexempt)) if given]
            if extra or SET in targets or not targets:
                raise WorkspaceError("--reroot moves project lines' commits and nothing else: "
                                     + (f"drop {', '.join(extra)}" if extra else
                                        "name each project as <project>=<ref> (the Set's own files never re-root)"))
        doctor_exempt, doctor_unexempt = dict(doctor_exempt or {}), list(doctor_unexempt or [])
        for flag, keys in (("--doctor-exempt", list(doctor_exempt)), ("--doctor-unexempt", doctor_unexempt)):
            for key in keys:
                try:
                    setfile.exempt_key(key)
                except setfile.SetError as error:
                    raise WorkspaceError(f"{flag} {error}") from None
        if only:
            unknown = sorted(set(only) - set(targets))
            if unknown:
                raise WorkspaceError(f"--only {', '.join(unknown)}: not in this landing (it lands "
                                     f"{', '.join(sorted(targets)) or 'no project'})")
            left = sorted(set(targets) - set(only))
            if left:
                self.say(f"--only: {', '.join(left)} left out")
            targets = {name: ref for name, ref in targets.items() if name in only}
        for name, url in (urls or {}).items():
            problem = setfile.url_problem(url)
            if problem:
                raise WorkspaceError(f"--add {name}: not a URL a public set may carry ({problem}); a repository that "
                                     "is not public lands with no url and is found by name under the workspace root")
        if tag:
            checked = subprocess.run(["git", "check-ref-format", f"refs/tags/{tag}"], capture_output=True)
            if checked.returncode != 0 or tag.startswith("-"):
                raise WorkspaceError(f"--tag {tag!r} is not a tag name git takes")
        self.fetch()
        if other:  # finishing an open landing is a lander's: say what is open instead
            open_ = self.open()
            if open_:
                self.say(f"open landing(s) {', '.join(open_)}: only {' or '.join(self.gate.landers)} may finish "
                         "them, which the next wb land does; this dry landing is judged against the Set's head as "
                         "it is")
        else:
            self.reconcile()
        revision, text = self.head()
        current = setfile.parse(text)
        wanted, skipped = {}, []
        for name, ref in targets.items():
            repo = self._repo(name)
            if self.remote in git(repo, "remote").split():
                git(repo, "fetch", "--quiet", self.remote, check=False)
            commit = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
            if name == SET:  # the Set's own files: the landing's Set commit goes on top of this one
                if commit == revision:
                    skipped.append(name)
                    continue
                if subprocess.run(["git", "merge-base", "--is-ancestor", revision, commit], cwd=repo,
                                  capture_output=True).returncode != 0:
                    raise WorkspaceError(f"the Set change {commit[:12]} does not descend from the head "
                                         f"{revision[:12]}: git rebase {revision[:12]}, then wb land set=<commit>")
                wanted[name] = {"commit": commit}
                continue
            line = setfile.line(current, name)
            if reroot:
                if line and line["commit"] == commit:
                    skipped.append(name)
                    continue
                self._rerootable(name, repo, line, commit)
                wanted[name] = {"commit": commit, "branch": line["branch"]}
                continue
            target = branch or (line or {}).get("branch") or self._default_branch(repo)
            retracked = bool(line and target != line["branch"])
            if line and line["commit"] == commit and not retracked:
                skipped.append(name)
                continue
            if retracked:
                self._retrack(name, repo, line["branch"], target, commit, move_branch)
            if line and subprocess.run(["git", "merge-base", "--is-ancestor", line["commit"], commit], cwd=repo,
                                       capture_output=True).returncode != 0:
                raise WorkspaceError(f"{name} {commit[:12]} does not descend from its line {line['commit'][:12]}: "
                                     f"git rebase {line['commit'][:12]} (or git revert <range> for a rollback), "
                                     "then wb land")
            if tag:  # a tag the remote already has on another commit would leave the publish unfinishable
                there = git(repo, "ls-remote", self.remote, f"refs/tags/{tag}", check=False).split()
                if there and there[0] != commit and git(repo, "rev-parse", "--verify", "-q", f"{there[0]}^{{commit}}",
                                                       check=False) != commit:
                    raise WorkspaceError(f"{name}'s remote has tag {tag} on {there[0][:12]} already, not on "
                                         f"{commit[:12]}: choose another --tag")
            item = {"commit": commit, "branch": target}
            if urls and name in urls:
                item["url"] = urls[name]
            wanted[name] = item
        self._scrub_first({name: item for name, item in wanted.items() if name != SET})
        self.export(revision, text, head=True)
        holds, drop_holds, third, platform = holds or {}, list(drop_holds or []), third or {}, platform or {}
        if not (wanted or holds or drop_holds or third or platform or doctor_exempt or doctor_unexempt):
            self.say(f"nothing moves: {', '.join(skipped) or 'no project'} already at its line")
            return {"state": "unchanged", "revision": revision}
        if tag and not [n for n in wanted if n != SET]:
            raise WorkspaceError("--tag tags the landed commit of a project, and this landing moves no project's line")
        for name, hold in holds.items():
            hold["artifacts"] = self._seed(name, hold)
        if reroot:
            result = self._land_reroot(wanted, revision, deadline, lander, dry, stop_after)
            return self._handoff(result, wanted, urls, branch, move_branch, tag, reroot) if other else result
        values = {"base": revision, "holds": holds, "drop_holds": drop_holds, "third": third, "platform": platform,
                  "doctor_exempt": doctor_exempt, "doctor_unexempt": doctor_unexempt}
        # Producers first: the Set's own change against the head; then each wave of landed projects, a project that
        # uses (or reads the files of) another one landing here running after it, against a would-be set that holds
        # the waves before it (and any hold, third entry or platform value this landing moves).
        if SET in wanted:
            self._check(SET, wanted[SET]["commit"], "", "its gate checks against the head")
        moves_set = bool(holds or drop_holds or third or platform or doctor_exempt or doctor_unexempt or SET in wanted)
        built = {SET: wanted[SET]} if SET in wanted else {}
        for index, wave in enumerate(self._waves({n: i for n, i in wanted.items() if n != SET})):
            candidate = self._reach(built, values)["candidate"] if index or moves_set else ""
            for name in wave:
                self._check(name, wanted[name]["commit"], candidate,
                            "its gate checks" + (f" against the would-be set {candidate}" if candidate else ""))
                built[name] = wanted[name]
        reach = self._reach(wanted, values)
        reached = reach.get("reached") or {}
        for note in reach.get("notes") or []:
            self.say(note)
        for warning in reach.get("warnings") or []:
            self.say(f"warning: {warning}")
        self._check_reached(reached, reach["candidate"])
        landing = time.strftime("l%Y%m%d%H%M%S") + secrets.token_hex(2)
        job = self._set_land({"landing": landing, "base": revision, "projects": wanted, "deadline": deadline,
                              "caller": lander or caller() or "", "holds": holds, "drop_holds": drop_holds,
                              "third": third, "platform": platform, "tag": tag or "", "doctor_exempt": doctor_exempt,
                              "doctor_unexempt": doctor_unexempt}, landing, dry)
        if dry:
            dried = self._dry(job, landing)
            result = {**dried, "reached": self._reached(dried, reached)}
            return self._handoff(result, wanted, urls, branch, move_branch, tag, reroot) if other else result
        record = self._prepared(job, landing)
        result = self.publish(record, stop_after=stop_after)
        return {**result, "reached": self._reached(record, reached)}

    def _set_land(self, params: dict, landing: str, dry: bool):
        """Submits set.land, the landing's plumbing (internal to wb land), dry when asked."""
        job = self.client.submit("set.land", {**params, **({"dry": True} if dry else {})}, verb="land")
        self.say(f"{job.id}  set.land {landing}{' (dry)' if dry else ''}  (wb job {job.id})")
        return job

    def _dry(self, job, landing: str) -> dict:
        """A dry set.land's answer: it validated and composed under lock set, wrote no landing record and gave the
        lock back as it ended, so there is nothing to publish, abandon or clean up."""
        envelope = job.wait(None)
        data = envelope.get("data") or {}
        if envelope.get("outcome") != "ok" or data.get("state") != "dry":
            raise WorkspaceError(f"set.land refused the landing: {envelope.get('summary')}; nothing was landed "
                                 f"(wb job {job.id})")
        return {"state": "dry", "landing": landing, "set_json": data.get("set_json") or "",
                "message": data.get("message") or "", "reached": data.get("reached") or {}}

    def _handoff(self, result: dict, wanted: dict, urls: dict | None, branch: str | None, move_branch: bool,
                 tag: str | None, reroot: bool) -> dict:
        """A non-lander's dry landing ends with the exact command a lander runs to make it: each project at the full
        commit this run validated, and the flags that shape the landing."""
        words = ["wb", "land", *(f"{name}={item['commit']}" for name, item in sorted(wanted.items()))]
        for name, url in sorted((urls or {}).items()):
            if name in wanted:
                words += ["--add", f"{name}={url}"]
        words += (["--branch", branch] if branch else []) + (["--move-branch"] if move_branch else [])
        words += (["--tag", tag] if tag else []) + (["--reroot"] if reroot else [])
        command = " ".join(words)
        self.say(f"validated. Hand it to {' or '.join(self.gate.landers)}: {command}")
        return {**result, "handoff": command}

    @staticmethod
    def _reached(record: dict, asked: dict) -> dict:
        """What the landing reached, as set.land judged it under the lock, with whether each pass stood beforehand."""
        return {name: {**item, **({"stands": asked[name]["stands"]} if name in asked else {})}
                for name, item in (record.get("reached") or {}).items()}

    def _submit_gate(self, name: str, commit: str, candidate: str) -> list:
        """Submits the gate checks of ``name`` at ``commit``, against the would-be set ``candidate`` when there is one:
        ci.run for the container's, and ci.host-run for the host checks the gate lists. A recorded pass stands in
        both. Answers the jobs. A commit whose jobs file is missing or does not load goes to ci.run alone, which says
        what is wrong; a host check left out that way has no pass record, so set.land refuses the landing."""
        from . import check
        project = self.workspace.projects().get(name)
        listed = check.gate(self.workspace, project, commit) if project else {"container": [], "host": []}
        against = {"set": candidate} if candidate else {}
        jobs = []
        if listed["container"] or not listed["host"]:
            jobs.append(self.client.submit("ci.run", {"project": name, "commit": commit, **against}))
        if listed["host"]:
            jobs.append(self.client.submit("ci.host-run", {"project": name, "commit": commit,
                                                           "checks": listed["host"], **against}))
        return jobs

    def _check(self, name: str, commit: str, candidate: str, what: str):
        self.say(f"checking {name} at {commit[:12]} ({what}; a recorded pass stands)")
        # All of them are waited for, so none is left running behind a refusal.
        for envelope in [job.wait(None) for job in self._submit_gate(name, commit, candidate)]:
            if envelope.get("outcome") != "ok":
                raise WorkspaceError(f"{name} {commit[:12]} did not pass its gate checks "
                                     f"({envelope.get('summary')}); nothing was landed: wb job {envelope.get('job')}")
        self._unrun(name, commit)

    def _unrun(self, name: str, commit: str):
        """Says which host checks outside the gate a landing commit has no pass for. The landing ran the host checks
        its gate lists; it does not wait for the others, so what it lands without is said, with the command that runs
        it, and nothing is refused. Asked of the host checks whose pass is for a whole tree; one keyed by its input
        files may stand on a pass another tree earned, and is not named."""
        from . import check
        try:
            project = self.workspace.projects().get(name)
            declared = check.host_by_tree(self.workspace, project, commit) if project else []
            gated = check.gate(self.workspace, project, commit)["host"] if declared else []
            declared = [one for one in declared if one not in gated]
            if not declared:
                return
            envelope = self.client.submit("ci.status", {"project": name, "commit": commit}).wait(None)
            passed = (envelope.get("data") or {}).get("passed")
            unrun = [one for one in declared if one not in passed] if isinstance(passed, list) else []
        except Exception as error:  # the gate passed, and this is only a note: whatever goes wrong here stops nothing
            self.say(f"note: {name}'s host checks could not be asked after ({error}); the landing goes on")
            return
        if unrun:
            self.say(f"note: {name} {commit[:12]} has no pass for {', '.join(unrun)}: a host check outside the gate "
                     f"list is not waited for (wb check {' '.join(unrun)})")

    def _reach(self, projects: dict, values: dict) -> dict:
        """set.reach for these projects and values: the would-be set's candidate name and what it reaches."""
        envelope = self.client.submit("set.reach", {**values, "projects": projects}, verb="land").wait(None)
        if envelope.get("outcome") != "ok":
            raise WorkspaceError(f"the landing cannot be composed: {envelope.get('summary')}; nothing was landed: "
                                 f"wb job {envelope.get('job')}")
        return dict(envelope.get("data") or {})

    def _check_reached(self, reached: dict, candidate: str):
        """Runs the gate checks of every reached consumer with no pass under its new key, against the would-be set,
        all submitted at once; a consumer whose pass stands is not run again."""
        if not reached:
            return
        jobs = {}
        for name, item in sorted(reached.items()):
            why = ", ".join(item.get("why") or [])
            if item.get("stands"):
                self.say(f"reached {name} at {item['commit'][:12]} ({why}): its pass stands")
                continue
            self.say(f"reached {name} at {item['commit'][:12]} ({why}): checking it against the would-be set")
            jobs[name] = self._submit_gate(name, item["commit"], candidate)
        failed = []
        for name, submitted in jobs.items():
            for job in submitted:
                envelope = job.wait(None)
                if envelope.get("outcome") != "ok":
                    failed.append(f"{name} {reached[name]['commit'][:12]} "
                                  f"({', '.join(reached[name].get('why') or [])}): {envelope.get('summary')} "
                                  f"(wb job {job.id})")
        if failed:
            raise WorkspaceError("the landing would break what it reaches, so nothing was landed: " + "; ".join(failed))

    def _waves(self, wanted: dict) -> list[list[str]]:
        """The landed projects in the order they build: a project whose [uses] names, or whose checks' tools read,
        another one landing here comes after it. A cycle is refused."""
        import tomllib
        edges = {}
        for name, item in wanted.items():
            text = git(self._repo(name), "show", f"{item['commit']}:project.toml", check=False)
            try:
                data = tomllib.loads(text) if text else {}
            except tomllib.TOMLDecodeError:
                data = {}
            needs = set(data.get("uses") or {})
            for check in (data.get("checks") or {}).values():
                needs |= {str(t).split(":")[0] for t in (check or {}).get("tools") or []}
            edges[name] = (needs & set(wanted)) - {name}
        waves, done = [], set()
        while len(done) < len(edges):
            wave = sorted(n for n, needs in edges.items() if n not in done and needs <= done)
            if not wave:
                raise WorkspaceError("these projects use each other, so none of them can build first: "
                                     + ", ".join(sorted(set(edges) - done)))
            waves.append(wave)
            done |= set(wave)
        return waves

    def _seed(self, name: str, hold: dict) -> dict:
        """Seeds a hold's file into the Store with its source and reason; returns its artifacts entry."""
        from wb_core import artifacts
        project, _, rest = name.partition(":")
        artifact = rest.split("@")[0] or project
        path = Path(hold.pop("file"))
        if not path.is_file():
            raise WorkspaceError(f"hold {name}: no file at {path}")
        note = artifacts.seed(self.store, path, f"{project}:{artifact}@{hold['commit']}", hold.get("source") or "",
                              hold["reason"], self.workspace.folder("pin_cache"))
        return {artifact: {"sha256": note["sha256"], "file": note["name"]}}

    def _retrack(self, name: str, repo: Path, tracked: str, target: str, commit: str, move_branch: bool):
        """A landing that changes the branch the Set tracks for a project: said for each such project, before any
        check runs. A move onto the remote's default branch goes on as asked; a move onto any other branch needs
        --move-branch, since --branch names the branch the landing moves and not the branch a commit comes from.
        The new branch takes the commit only as a fast-forward: one that holds commits the landed commit lacks is
        refused here, before any check runs (the push rehearsal still decides, after the checks)."""
        if target != self._default_branch(repo) and not move_branch:
            raise WorkspaceError(f"{name}: the Set tracks {name} on {tracked}, and --branch {target} would change "
                                 f"that to {target}. --branch names the branch the Set tracks for a project, which "
                                 "the landing moves, not the branch the commit comes from: drop --branch to land on "
                                 f"{tracked}, or add --move-branch to make {target} the tracked branch")
        self.say(f"{name}: the tracked branch changes from {tracked} to {target}")
        if self.remote not in git(repo, "remote").split():
            return
        there = git(repo, "ls-remote", self.remote, f"refs/heads/{target}", check=False).split()
        if not there:
            return  # a new branch on the remote: the push creates it at the commit
        holds = subprocess.run(["git", "merge-base", "--is-ancestor", there[0], commit], cwd=repo,
                               capture_output=True).returncode == 0
        if not holds:
            raise WorkspaceError(f"{name}: {target} on {self.remote} is at {there[0][:12]}, which has commits "
                                 f"{commit[:12]} lacks (or is not fetched here), so {target} cannot fast-forward to "
                                 f"it and nothing was landed: land a commit that descends from {self.remote}/"
                                 f"{target} (git fetch {self.remote}, then git merge or git rebase "
                                 f"{self.remote}/{target})")

    def _rerootable(self, name: str, repo: Path, line: dict | None, commit: str):
        """Refuses, before anything is submitted, a commit a re-root may not land: the project needs a line, the
        commit's tree must be the tree of the commit the line names, the commit must not descend from the line, and the remote's
        set-named branch must hold the commit already or fast-forward to it (a re-root never forces a branch: the
        branch is moved to the new history first, on the forge). set.land judges the trees and the history again."""
        def run(*args):
            return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
        if not line:
            raise WorkspaceError(f"{name} has no line in the Set, so there is nothing to re-root: land its first line "
                                 "without --reroot")
        old = line["commit"]
        if run("cat-file", "-e", f"{old}^{{commit}}").returncode != 0:
            raise WorkspaceError(f"{name}'s line {old[:12]} is not in its repository here, so its tree cannot be "
                                 "compared: fetch it, or restore it from the backup bundle, then wb land --reroot")
        before, after = git(repo, "rev-parse", f"{old}^{{tree}}"), git(repo, "rev-parse", f"{commit}^{{tree}}")
        if before != after:
            raise WorkspaceError(f"{name} {commit[:12]} has tree {after[:12]}, and its line {old[:12]} has "
                                 f"{before[:12]}: a re-root moves no file, so the trees must be equal and nothing "
                                 "was landed (land a change without --reroot, on the new history, once the re-root "
                                 "has landed)")
        descends = run("merge-base", "--is-ancestor", old, commit)
        if descends.returncode == 0:
            raise WorkspaceError(f"{name} {commit[:12]} descends from its line {old[:12]}: a re-root lands a "
                                 "rewritten history, and a commit on the line's own history lands without --reroot")
        if descends.returncode != 1:
            raise WorkspaceError(f"git cannot compare {name}'s {old[:12]} and {commit[:12]}: "
                                 f"{descends.stderr.strip()[-300:]}")
        if self.remote not in git(repo, "remote").split():
            return
        there = git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/{self.remote}/{line['branch']}^{{commit}}",
                    check=False)
        if there and there != commit and run("merge-base", "--is-ancestor", there, commit).returncode != 0:
            raise WorkspaceError(f"{name}: {line['branch']} on {self.remote} is at {there[:12]}, which {commit[:12]} "
                                 "does not descend from, and a re-root never forces a branch: move the branch to the "
                                 "new history on the forge first, then wb land --reroot")

    def _land_reroot(self, wanted: dict, revision: str, deadline: float, lander: str | None, dry: bool,
                     stop_after: str | None) -> dict:
        """A re-root's set.land and publish: no gate check, no set.reach, no consumer checked; the Set commit changes
        each line's commit and nothing else, and the branches move as any landing's do (fast-forward only)."""
        self.say(f"re-root of {', '.join(sorted(wanted))}: each tree is its line's, so no check runs and nothing is "
                 "reached")
        landing = time.strftime("l%Y%m%d%H%M%S") + secrets.token_hex(2)
        job = self._set_land({"landing": landing, "base": revision, "projects": wanted, "deadline": deadline,
                              "caller": lander or caller() or "", "reroot": True}, landing, dry)
        if dry:
            return {**self._dry(job, landing), "reached": {}}
        record = self._prepared(job, landing)
        return {**self.publish(record, stop_after=stop_after), "reached": {}}

    def _default_branch(self, repo: Path) -> str:
        ref = git(repo, "symbolic-ref", "--short", f"refs/remotes/{self.remote}/HEAD", check=False)
        return ref.split("/", 1)[1] if "/" in ref else "main"

    def _prepared(self, job, landing: str) -> dict:
        from wb_core import landing as landings
        told = None
        while True:
            record = landings.read(self.store, landing)
            if record and record.get("state") == "prepared":
                return record
            envelope = job.refresh()
            if envelope.state in ("settled", "cancelled", "interrupted"):
                raise WorkspaceError(f"set.land ended before publishing: {envelope.get('summary')} "
                                     f"(wb job {job.id})")
            reason = (envelope.get("waiting") or {}).get("reason") if isinstance(envelope.get("waiting"), dict) \
                else envelope.get("waiting")
            if reason and reason != told:
                self.say(f"waiting: {reason}")
                told = reason
            time.sleep(0.5)

    def _abandon(self, record: dict, why: str):
        from wb_core import landing as landings
        self._drop_refs(record)
        landings.move(self.store, record["id"], "abandoned", why=why, refs_dropped=True)

    # -- publishing ---------------------------------------------------------------------------------------------
    def publish(self, record: dict, stop_after: str | None = None) -> dict:
        from wb_core import landing as landings
        landing = record["id"]
        following = self.workspace.following()  # read before anything is pushed: a config error moves nothing
        for name, member in record["projects"].items():
            pushed = subprocess.run(["git", "push", "--quiet", self.remote, f"{member['commit']}:refs/landed/{landing}"],
                                    cwd=self._repo(name), capture_output=True, text=True, env=self._push_env())
            if pushed.returncode != 0:
                self._abandon(record, f"pushing {name}'s landing ref failed")
                raise WorkspaceError(f"could not push {name}'s commit to its remote (nothing moved): "
                                     f"{(pushed.stderr or pushed.stdout).strip()[-400:]}")
        record = landings.move(self.store, landing, "refs-pushed")
        if stop_after == "refs":
            return {"state": "refs-pushed", "landing": landing}
        refused = self._rehearse(record)
        if refused:
            self._abandon(record, "the push of " + ", ".join(sorted(refused)) + " would be refused")
            raise WorkspaceError("the push of a set-named branch would be refused, so nothing was landed (the Set "
                                 "and every branch are as they were): " + "; ".join(refused.values()))
        barred = self._forbidden(record)
        if barred:
            self._abandon(record, "the forge would refuse " + ", ".join(barred))
            raise WorkspaceError("the forge says the landing credential may not push " + ", ".join(barred) + ", so "
                                 "nothing was landed (the Set and every branch are as they were): its branch "
                                 "protection must let the landing account push"
                                 + ("" if self.gate.token_file else " ([modules.ci] landing_token_file names none, so "
                                    "this was your own credential)"))
        try:
            new = self._commit(record)
        except (WorkspaceError, subprocess.CalledProcessError) as error:
            self._abandon(record, "the Set commit could not be made")  # else set.land holds its lock to the deadline
            raise WorkspaceError(f"the Set commit could not be made, so nothing was landed: {error}") from None
        if self._remote():
            pushed = subprocess.run(["git", "push", "--quiet", self.remote, f"{new}:refs/heads/main"], cwd=self.home,
                                    capture_output=True, text=True, env=self._push_env())
            if pushed.returncode != 0:
                self._abandon(record, "the Set's remote moved")
                raise WorkspaceError("the Set's remote has moved (another machine landed): fetch it, then wb land "
                                     f"again: {(pushed.stderr or pushed.stdout).strip()[-300:]}")
        moved = subprocess.run(["git", "update-ref", "refs/heads/main", new, record["base"]], cwd=self.home,
                               capture_output=True, text=True)
        if moved.returncode != 0:
            self._abandon(record, "the Set moved under the landing")
            raise WorkspaceError("the Set moved while this landing was publishing; wb land again")
        self.export(new, record["set_json"], head=True)
        due = {"copy": {"state": "pending"}} if self._copies(record) else {}
        if self._public():
            due["public"] = {"state": "pending"}
        for name in following:
            due[landings.MIRROR + name] = {"state": "pending"}
        record = landings.move(self.store, landing, "set-pushed", revision=new, **due)
        self.say(f"set {new[:12]}: {record['message'].splitlines()[0]}")
        if stop_after == "set":
            return {"state": "set-pushed", "landing": landing, "revision": new}
        result = self.finish(record)
        copied = self.copy(landing)
        published = self.public(landing)
        mirrored = {}
        for name in landings.mirror_steps(landings.read(self.store, landing) or {}):
            mirrored.update({name: step for step in self.mirror(name) if step["landing"] == landing})
        return {**result, **({"copy": copied} if copied else {}), **({"public": published} if published else {}),
                **({"mirrors": mirrored} if mirrored else {})}

    # -- the mirrors that follow --------------------------------------------------------------------------------
    def _owed_mirrors(self) -> list[str]:
        """Every mirror some landing still owes a step, by name, whether or not it follows now."""
        from wb_core import landing as landings
        names = []
        for record in landings.mirrors_due(self.store):
            for name, step in landings.mirror_steps(record).items():
                if step.get("state") in landings.COPY_DUE and name not in names:
                    names.append(name)
        return names

    def mirror(self, name: str) -> list[dict]:
        """Runs each step still owed to mirror ``name`` by a landed landing, oldest first (wb mirror's pay): a failure
        never undoes a landing, and the next wb land runs it again. The pushes are wb mirror's own, with the mirror
        remote's credentials: the landing credential (self._push_env) is for the landing remote alone and never
        reaches them. A step owed to a mirror that no longer follows is dropped."""
        from . import mirror
        try:
            return mirror.pay(self.workspace, self.store, name, say=self.say)
        except Exception as error:  # a mirror that cannot be read leaves every landing standing
            self.say(f"warning: the steps owed to mirror {name} could not run ({error}); the landings stand, and the "
                     f"next wb land runs them again (or wb mirror {name})")
            return []

    # -- the public Set -----------------------------------------------------------------------------------------
    def _public(self) -> bool:
        """Whether this machine keeps a public Set ([workspace.public] repo), which each Set move brings up to date."""
        from . import public
        return public.settings(self.workspace) is not None

    def public(self, landing: str) -> dict | None:
        """Runs the landing's public step when it is due (wb public: the public Set brought to the Set's head) and
        records how it went; a failure never undoes the landing, and the next wb land runs it again. Once the machine
        keeps no public Set ([workspace.public] removed), a step still due is dropped, quietly, and never run."""
        from wb_core import landing as landings
        from . import public
        record = landings.read(self.store, landing) or {}
        due = record.get("public") or {}
        if due.get("state") not in landings.COPY_DUE:
            return None
        if not self._public():  # [workspace.public] was removed: there is no public Set to bring up to date
            summary = "no public Set is kept here any more ([workspace.public] repo names none)"
            landings.move(self.store, landing, record["state"],
                          public={**due, "state": "dropped", "summary": summary})
            return {"state": "dropped", "summary": summary}
        tries = int(due.get("tries") or 0) + 1
        try:
            done = public.Public(self.workspace, say=self.say).run()
            state, summary = "done", f"{done['state']} at {str(done.get('commit') or '')[:12]}"
            extra = {"commit": done.get("commit")}
        except Exception as error:  # the landing stands whatever happens here
            state, summary, extra = "failed", str(error) or type(error).__name__, {}
        current = landings.read(self.store, landing) or record
        landings.move(self.store, landing, current["state"],
                      public={"state": state, "tries": tries, "summary": summary, **extra})
        if state == "failed":
            self.say(f"warning: the public Set step of landing {landing} did not succeed ({summary}); the landing "
                     "stands, and the next wb land runs it again (or wb public)")
        return {"state": state, "summary": summary, **extra}

    # -- the store copy -----------------------------------------------------------------------------------------
    def _copies(self, record: dict) -> bool:
        """Whether this landing owes a store copy: one is configured and it moved a project's line."""
        release = (self.workspace.values.get("modules") or {}).get("release") or {}
        return bool((release.get("landing") or {}).get("channel")) and bool(set(record.get("projects") or {}) - {SET})

    def _copy_ready(self, record: dict) -> bool:
        """Whether a copy still due may run here: a failed one at once; a pending one once the landing's own job has
        ended, since the CLI that published it runs it next; a running one once its copy job has ended."""
        copy = record.get("copy") or {}
        if copy.get("state") == "pending":
            return self._ended(record)
        if copy.get("state") != "running" or not copy.get("job"):
            return True
        try:
            return self.client.job(copy["job"]).refresh().state in ("settled", "cancelled", "interrupted")
        except Exception:  # an unknown job is not running the copy
            return True

    def copy(self, landing: str) -> dict | None:
        """Runs the landing's store copy (release.land-copy) when it is due and records how it went; a copy that
        fails never undoes the landing, and the next wb land runs it again."""
        from wb_core import landing as landings
        record = landings.read(self.store, landing) or {}
        due = record.get("copy") or {}
        if due.get("state") not in landings.COPY_DUE:
            return None
        tries = int(due.get("tries") or 0) + 1
        job_id = None
        try:
            job = self.client.submit(LAND_COPY, {"landing": landing}, verb="land")
            job_id = job.id
            landings.move(self.store, landing, record["state"],
                          copy={**due, "state": "running", "job": job_id, "tries": tries})
            envelope = job.wait(None)
            outcome, summary = envelope.get("outcome"), str(envelope.get("summary") or "")
        except Exception as error:  # the landing stands whatever happens here
            outcome, summary = "environment", str(error) or type(error).__name__
        state = "done" if outcome == "ok" else "failed"
        current = landings.read(self.store, landing) or record
        landings.move(self.store, landing, current["state"],
                      copy={"state": state, "job": job_id, "tries": tries, "summary": summary})
        if state == "done":
            self.say(f"store copy: {summary}")
        else:
            self.say(f"warning: the store copy of landing {landing} did not succeed ({outcome}: {summary}); the "
                     "landing stands, and the next wb land runs the copy again"
                     + (f" (wb job {job_id})" if job_id else ""))
        return {"state": state, "job": job_id, "summary": summary}

    def _commit(self, record: dict) -> str:
        """The Set commit, made with plumbing in the bare home: the base's tree with set.json replaced, or, for a
        change to the Set's own files, that change's tree with set.json replaced, on top of the change."""
        parent = record.get("change") or record["base"]
        if record.get("change"):  # bring the change's objects into the bare home from the Set's checkout
            pushed = subprocess.run(["git", "push", "--quiet", "--no-verify", str(self.home),
                                     f"{record['change']}:refs/landing/{record['id']}"],
                                    cwd=self._repo(SET), capture_output=True, text=True)
            if pushed.returncode != 0:
                raise WorkspaceError(f"the Set change could not be brought into the Set's home: {pushed.stderr.strip()}")
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.home, input=record["set_json"],
                              capture_output=True, text=True, check=True).stdout.strip()
        names = (list(record["projects"]) or [h.split(":")[0].split("@")[0] for h in record.get("holds") or []]
                 or ([SET] if record.get("change") or record.get("third") or record.get("platform")
                     or record.get("doctor") else []))
        if not names:
            raise WorkspaceError("a landing that names no project or hold has no identity to commit with")
        # The Set need not be a project here: a landing of values alone then commits as the Set's home is configured.
        first = self.home if names[0] == SET and SET not in self.workspace.projects() else self._repo(names[0])
        identity = {}
        for key, variable in (("user.name", "NAME"), ("user.email", "EMAIL")):
            value = git(first, "config", key, check=False)
            if value:
                identity[f"GIT_AUTHOR_{variable}"] = identity[f"GIT_COMMITTER_{variable}"] = value
        with tempfile.TemporaryDirectory(prefix="wb-land-") as scratch:
            env = {**os.environ, **identity, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
            for args in (["read-tree", parent],
                         ["update-index", "--add", "--cacheinfo", f"100644,{blob},set.json"]):
                subprocess.run(["git", *args], cwd=self.home, env=env, check=True, capture_output=True)
            tree = subprocess.run(["git", "write-tree"], cwd=self.home, env=env, check=True, capture_output=True,
                                  text=True).stdout.strip()
            message = Path(scratch) / "message"
            message.write_text(record["message"], encoding="utf-8")
            made = subprocess.run(["git", "commit-tree", tree, "-p", parent, "-F", str(message)],
                                  cwd=self.home, env=env, capture_output=True, text=True)
        if record.get("change"):
            subprocess.run(["git", "update-ref", "-d", f"refs/landing/{record['id']}"], cwd=self.home,
                           capture_output=True)
        if made.returncode != 0:
            raise WorkspaceError(f"the Set commit could not be made: {made.stderr.strip()} (set user.name and "
                                 "user.email in the landed repository)")
        return made.stdout.strip()

    def _scrub_first(self, wanted: dict):
        """Refuses the landing before any check runs when this machine's scrub would refuse a branch push: the
        commits each set-named branch would gain, judged as the pre-push hook will judge them. The rehearsal is
        still what decides (it runs the hook itself, and asks the remote), but it comes after the checks and never
        in a dry landing; this answers at once, and a dry landing gets it too."""
        from . import hooks
        refused = []
        for name, item in wanted.items():
            repo = self._repo(name)
            if self.remote not in git(repo, "remote").split():
                continue  # nothing was fetched, so what the branch would gain is not known here
            there = git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/{self.remote}/{item['branch']}^{{commit}}",
                        check=False)
            found = hooks.push_would_find(repo, item["commit"], f"refs/heads/{item['branch']}", there or None)
            if found:
                refused.append(f"{name} {item['branch']}: " + "; ".join(found)[:REFUSAL])
        if refused:
            raise WorkspaceError("the scrub would refuse the push of a set-named branch, so nothing was checked or "
                                 "landed: " + " | ".join(refused) + ". The scrub reads every commit the branch "
                                 "would gain, so a later commit that removes a line does not clear an earlier one: "
                                 "rewrite the commits the remote does not have yet (git rebase) so that none "
                                 "carries it")

    def _rehearse(self, record: dict) -> dict[str, str]:
        """Each member whose set-named branch would not take its commit, with what git said: the push finish() makes,
        sent with --dry-run. The landing ref's push cannot stand in for it: a hook reads a new ref as the commits no
        remote branch holds, and a branch as the commits that branch gains, which may be more. The pre-push hook runs
        as it would, the remote answers whether the update is a fast-forward, and nothing is sent. The tag is not
        rehearsed: the gate takes one only on a commit the Set already names."""
        refused = {}
        for name, member in record["projects"].items():
            tried = subprocess.run(["git", "push", "--dry-run", "--quiet", self.remote,
                                    f"{member['commit']}:refs/heads/{member['branch']}"],
                                   cwd=self._repo(name), capture_output=True, text=True, env=self._push_env())
            if tried.returncode != 0:
                refused[name] = f"{name} {member['branch']}: {(tried.stderr or tried.stdout).strip()[-REFUSAL:]}"
        return refused

    def _forbidden(self, record: dict) -> list[str]:
        """Each set-named branch (and the Set's main) the forge says the landing credential may not push: git push
        --dry-run never asks the forge's branch protection, so a refusal there would otherwise come only after the
        Set moved. A remote that is not a Forgejo over http(s), or that does not answer, is left to the push itself."""
        from . import forge
        auth = self.gate.auth()
        barred = []
        places = [(name, self._repo(name), member["branch"]) for name, member in record["projects"].items()]
        if self._remote():
            places.append((SET, self.home, "main"))
        for name, repo, branch in places:
            if forge.can_push(repo, self.remote, branch, auth) is False:
                barred.append(f"{name} {branch}")
        return barred

    def _holds(self, repo: Path, branch: str, commit: str) -> bool:
        """Whether the remote's branch holds the commit already: it moved there by another route (a pull request
        merged the landed commit), so the line is on the branch and there is nothing left to push."""
        fetched = subprocess.run(["git", "fetch", "--quiet", "--no-write-fetch-head", self.remote,
                                  f"+refs/heads/{branch}:refs/remotes/{self.remote}/{branch}"], cwd=repo,
                                 capture_output=True, env={**os.environ, **GIT_ENV})
        return fetched.returncode == 0 and subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, f"refs/remotes/{self.remote}/{branch}"], cwd=repo,
            capture_output=True, env={**os.environ, **GIT_ENV}).returncode == 0

    def finish(self, record: dict) -> dict:
        """Fast-forwards each set-named branch to its line, puts the landing's tag (when it has one) on each landed
        commit, and deletes the landing refs. A branch that holds its line already counts as moved. Branches that
        still cannot move are written to the record by name (never with what the push said: a hook may quote what
        it caught), which lets the landing's job end and give lock set back."""
        from wb_core import landing as landings
        landing = record["id"]
        tag = record.get("tag")
        behind, names = [], []
        for name, member in record["projects"].items():
            repo = self._repo(name)
            pushed = subprocess.run(["git", "push", "--quiet", self.remote,
                                     f"{member['commit']}:refs/heads/{member['branch']}"],
                                    cwd=repo, capture_output=True, text=True, env=self._push_env())
            if pushed.returncode != 0 and not self._holds(repo, member["branch"], member["commit"]):
                behind.append(f"{name} {member['branch']}: {(pushed.stderr or pushed.stdout).strip()[-REFUSAL:]}")
                names.append(f"{name} {member['branch']}")
                continue
            if tag:  # a tag already there on this commit is fine; on another commit the push is refused
                pushed = subprocess.run(["git", "push", "--quiet", self.remote, f"{member['commit']}:refs/tags/{tag}"],
                                        cwd=repo, capture_output=True, text=True, env=self._push_env())
                if pushed.returncode != 0:
                    behind.append(f"{name} tag {tag}: {(pushed.stderr or pushed.stdout).strip()[-REFUSAL:]}")
                    names.append(f"{name} tag {tag}")
                    continue
            subprocess.run(["git", "push", "--quiet", self.remote, f":refs/landed/{landing}"], cwd=repo,
                           capture_output=True, env=self._push_env())
        if behind:
            landings.move(self.store, landing, "set-pushed", behind=names)
            self.say(f"landing {landing} landed, branch behind: the Set names the commit and the branch did not take "
                     "it. Each wb land (and wb work sync) pushes it again, and a branch that comes to hold the commit "
                     "by another route counts as moved; until then nothing built on that line can reach the branch "
                     "either. What the push said: " + "; ".join(behind))
            return {"state": "set-pushed", "landing": landing, "revision": record.get("revision"), "behind": behind}
        landings.move(self.store, landing, "landed", behind=[])
        for name, member in record["projects"].items():
            self.say(f"{name}: {member['branch']} at {member['commit'][:12]}")
        self._mark_pulls(record)
        return {"state": "landed", "landing": landing, "revision": record.get("revision")}

    def _mark_pulls(self, record: dict):
        """Marks merged the pull request each landed project's branch took when its head was rebased before it landed
        (see forge.mark_landed). It runs once the record says landed, so lock set is never held for the forge, and
        nothing it meets fails or undoes the landing: it says a warning that names the pull request."""
        from . import forge
        for name, member in record["projects"].items():
            if name == SET:  # the Set's own change lands in the Set's home, with no branch of a project's
                continue
            try:
                forge.mark_landed(self._repo(name), self.remote, member["branch"], member["commit"], self.say,
                                  auth=self.gate.auth())
            except Exception as error:  # mark_landed never raises; this guards the landing against a bug in it
                self.say(f"warning: the pull request for {member['commit'][:12]} could not be marked merged "
                         f"({type(error).__name__}); the landing stands")


def _targets(workspace: Workspace, given: list[str], here: Path | None = None) -> dict[str, str]:
    """Each <project>=<ref>, the ref read in the worktree you stand in when it belongs to that project (HEAD is your
    HEAD, not its home checkout's); with none given, HEAD of the worktree you stand in."""
    here = here or Path.cwd()
    try:
        mine, top = workspace.project_for(here)
    except WorkspaceError:
        mine, top = None, None
    if given:
        targets = {}
        for item in given:
            name, sep, ref = item.partition("=")
            if not sep or not name or not ref:
                raise WorkspaceError(f"{item!r}: name a project and a ref as <project>=<ref>")
            targets[name] = git(top, "rev-parse", "--verify", f"{ref}^{{commit}}") if mine and mine.name == name                 else ref
        return targets
    if mine is None:
        raise WorkspaceError("stand in a worktree to land its HEAD, or name what lands: <project>=<ref>")
    return {mine.name: git(top, "rev-parse", "HEAD")}


def report(workspace: Workspace, result: dict, as_json: bool, here: bool, say=_say) -> int:
    """What a landing prints once Lander.land answered, for wb land and wb set alike: what it reached, the folder's
    .set when the landing was made from it (``here``: no project was named), and the result or a dry landing's Set
    commit message. Answers the exit code."""
    reached = result.get("reached") or {}
    if result.get("state") in ("landed", "dry", "set-pushed"):
        say("reached: " + (", ".join(f"{n} at {i['commit'][:12]} ({', '.join(i.get('why') or [])})"
                                     for n, i in sorted(reached.items())) or "no other project"))
    if result.get("state") == "landed" and here:
        from . import setwork  # a landing from this folder moves this folder's .set
        try:
            found = setwork.find(Path.cwd())
            place = found[0].parent if found else setwork.home_of(workspace, Path.cwd())
            setwork.write(place, result["revision"])
            say(f"set {result['revision'][:7]} (head), written to {place / setwork.NAME}")
        except WorkspaceError as error:  # the landing stands: only this folder's revision was not moved
            say(f"landed; this folder's .set was not written ({error})")
    if as_json:
        print(json.dumps(result, indent=1))
    elif result.get("state") == "dry":
        print(result["message"])
    return 0 if result.get("state") in ("landed", "unchanged", "dry") else 1


def main(args) -> int:
    from .cli import _client
    try:
        workspace = Workspace()
        lander = Lander(workspace, _client())
        urls = {}
        for item in args.add or []:
            name, _, url = item.partition("=")
            urls[name] = url
        targets = _targets(workspace, list(args.targets or []))
        for name in urls:
            targets.setdefault(name, "HEAD")
        if args.move_branch and not args.branch:
            raise WorkspaceError("--move-branch confirms the branch --branch names: give --branch <branch> too")
        result = lander.land(targets, urls=urls, branch=args.branch, move_branch=args.move_branch, dry=args.dry,
                             tag=args.tag, only=list(args.only or []), reroot=args.reroot)
    except WorkspaceError as error:
        _say(str(error))
        return 2
    return report(workspace, result, args.json, not args.targets)
