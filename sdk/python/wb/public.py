"""wb public: the public Set, a derived copy of the Set that carries only its public lines, in a repository of its own.

    wb public            bring the public Set to the Set's head: one commit on its branch when what it holds changes
    wb public --dry      derive it and check it; write nothing
    wb public --reroot   start its history again, once: one commit with no parent, the same tree (--dry: check it only)

The Set (its home, [workspace] set) keeps every line and its whole history, and the pins that depend on it. The
public Set is another repository, [workspace.public] repo, whose branch takes one commit, on its previous one, each
time a Set move changes what it holds. Its tree is the Set's at its head, with:

- set.json carrying only the lines [workspace.public] lines names, with no holds, only the doctor.exempt entries of
  those projects (or of every project, '*'), and only the third entries those lines use: each line's project.toml at
  its commit names them, in [uses] or in a [launch.*] table's members, place or runtime.third (a line whose
  project.toml cannot be read refuses the run). A line takes the url ``urls`` names for it, and an entry the reason
  ``reasons`` names for its ``<project>:<glob>``; every other field (commits, artifacts and their SHA-256, the third
  entries it keeps, the platform) is the Set's. Only the keys schema, projects, third, platform and doctor (its
  exempt list alone) are carried: a key the Set gains later stays in the Set until this list names it.
- the paths ``own`` lists kept as the public Set's own: taken from its previous commit, never from the Set (on its
  first commit, from the Set).

Before the branch moves, the new commit is refused, and nothing is written to the branch, when its set.json names a
project ``lines`` does not, when a line carries a URL a public set may not, when a word ``forbid`` lists appears in
any case anywhere in its tree (a file's contents or its path), its message or its identity, or when the scrub (the
machine's rules) finds anything in its author, committer, message or what it adds. Its message names the lines that
moved by their new commits only: never the Set's revision, a line's earlier commit or anything the public Set does not
carry. It is made as the repository's own user.name and user.email (refused when it has none), and the branch moves by
compare-and-swap. When ``remote`` names a remote of that repository, the branch is then pushed there, fast-forward
only; empty, the public Set stays on this host.

wb land runs it once a landing has moved the Set (the landing record's ``public`` step: pending, done or failed), and
every wb land runs it again while it has not succeeded, so a failure never undoes a landing and is never forgotten
(once [workspace.public] is removed, a step still owed is marked dropped and never run). [workspace.public] repo may
start with ~ or name environment variables. It always derives from the Set's head, so one run after several landings
makes one commit, and a run that changes nothing (a move of a line it does not carry) makes none.

wb public --reroot replaces the branch's history with one commit that has its tree and no parent, checked as every
commit is, and keeps the old tip in the repository as refs/wb/rerooted. It is done once: a second one is refused,
since every set.pin made since the first would name a commit the branch no longer holds; one that stopped before it
moved the branch is finished by running it again. For the same reason the pins
that name the old commits must be landed again after it. It pushes nothing: wb mirror carries the result, and replaces
what the mirror held, the public Set from before the reroot too, only with --replace-history."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .workspace import GIT_ENV, Workspace, WorkspaceError, git

DEFAULTS = {"repo": "", "branch": "main", "remote": "", "lines": [], "urls": {}, "reasons": {}, "own": [],
            "forbid": []}
SET_FILE = "set.json"
REROOTED = "refs/wb/rerooted"  # the tip a reroot replaced, in the public Set's repository
CARRIED = ("schema", "projects", "third", "platform", "doctor")  # set.json's keys a public set carries; no other
MEMBER = re.compile(r"^([a-z0-9][a-z0-9._-]*)(?::[a-z0-9][a-z0-9._-]*)?@(?:both|client|server)$")


def _say(text: str):
    print(f"wb public: {text}", file=sys.stderr)


def settings(workspace: Workspace) -> dict | None:
    """[workspace.public] with its defaults; None when it names no repository (there is no public Set here)."""
    raw = (workspace.values.get("workspace") or {}).get("public") or {}
    values = {**DEFAULTS, **raw}
    return values if str(values["repo"] or "").strip() else None


def text_of(doc: dict) -> str:
    """The public set.json's text: the Set's canonical text, without the holds a public set never carries."""
    from wb_core import setfile
    ordered = json.loads(setfile.dump(doc))
    ordered.pop("holds", None)
    return json.dumps(ordered, indent=1, ensure_ascii=False) + "\n"


def used_names(manifest: dict) -> set[str]:
    """The names a project.toml builds or launches with: its [uses] keys, and in each [launch.*] table the projects
    and third entries its members, place keys and runtime.third name."""
    names = set((manifest.get("uses") or {}).keys())
    for table in (manifest.get("launch") or {}).values():
        if not isinstance(table, dict):
            continue
        place = table.get("place")
        for member in [*(table.get("members") or []), *(place.keys() if isinstance(place, dict) else [])]:
            found = MEMBER.match(str(member))
            if found:
                names.add(found.group(1))
        runtime = table.get("runtime")
        if isinstance(runtime, dict) and isinstance(runtime.get("third"), str):
            names.add(runtime["third"])
    return names


def derive(values: dict, text: str, used: set[str]) -> dict:
    """The public set from the Set's set.json text: only the listed lines (each with the url ``urls`` gives it), no
    holds, the doctor.exempt entries of those projects and of every project (each with the reason ``reasons`` gives
    it), the third entries named in ``used`` (what the listed lines use), and the platform and schema as they are;
    no key but those ``CARRIED`` names."""
    from wb_core import setfile
    doc = setfile.parse(text)
    lines = list(values.get("lines") or [])
    urls, reasons = dict(values.get("urls") or {}), dict(values.get("reasons") or {})
    out = {key: doc[key] for key in CARRIED if key in doc}
    if "third" in doc:
        out["third"] = {name: entry for name, entry in (doc.get("third") or {}).items() if name in used}
    projects = {}
    for name in lines:
        line = (doc.get("projects") or {}).get(name)
        if line is None:
            continue
        projects[name] = {**line, **({"url": urls[name]} if urls.get(name) else {})}
    out["projects"] = projects
    entries = []
    for entry in setfile.exempt_entries(doc):
        if entry["project"] not in (*lines, setfile.EVERY):
            continue
        reason = reasons.get(f"{entry['project']}:{entry['path']}")
        entries.append({**entry, "reason": " ".join(str(reason).split())} if reason else entry)
    if "doctor" in doc:
        out["doctor"] = {"exempt": setfile.exempt_list(entries)} if entries else {}
    return out


def problems(values: dict, doc: dict) -> list[str]:
    """What keeps a derived public set from being published: a project it names that ``lines`` does not, a key
    ``CARRIED`` does not name (holds among them), an exempt entry of another project, or a URL a public set may not
    carry (in a third entry's free text too)."""
    from wb_core import setfile
    lines = set(values.get("lines") or [])
    found = [f"set.json names {name}, which [workspace.public] lines does not list"
             for name in sorted(set(doc.get("projects") or {}) - lines)]
    found += [f"set.json carries {key}, which a public set does not" for key in sorted(set(doc) - set(CARRIED))]
    found += [f"doctor.exempt names {entry['project']}, which [workspace.public] lines does not list"
              for entry in setfile.exempt_entries(doc) if entry["project"] not in (*lines, setfile.EVERY)]
    return found + setfile.private_urls(doc)


class Public:
    def __init__(self, workspace: Workspace, say=_say):
        values = settings(workspace)
        if values is None:
            raise WorkspaceError("no public Set on this machine: [workspace.public] repo names none")
        self.values, self.say, self.workspace = values, say, workspace
        self.repo = Path(os.path.expandvars(str(values["repo"]).strip())).expanduser()
        if not (self.repo / "HEAD").is_file() and not (self.repo / ".git").exists():
            raise WorkspaceError(f"{self.repo} is not a git repository: [workspace.public] repo names the public "
                                 "Set's repository (git init --bare it first)")
        self.branch = str(values["branch"] or "main")
        if subprocess.run(["git", "check-ref-format", f"refs/heads/{self.branch}"],
                          capture_output=True).returncode != 0 or self.branch.startswith("-"):
            raise WorkspaceError(f"[workspace.public] branch {self.branch!r} is not a branch name git takes")
        if not values["lines"]:
            raise WorkspaceError("[workspace.public] lines names no project, so the public Set would carry nothing")
        home = workspace.set_home()
        if home is None:
            raise WorkspaceError("no Set on this machine: set [workspace] set to the Set's bare home")
        self.home = home

    def _git(self, *args: str, cwd: Path | None = None, check: bool = True, data: bytes | None = None,
             env: dict | None = None) -> subprocess.CompletedProcess:
        done = subprocess.run(["git", *args], cwd=cwd or self.repo, capture_output=True, input=data,
                              env={**os.environ, **GIT_ENV, **(env or {})})
        if check and done.returncode != 0:
            raise WorkspaceError(f"git {' '.join(args[:3])} failed: "
                                 f"{done.stderr.decode(errors='replace').strip()[-300:]}")
        return done

    def _entries(self, tree: str, cwd: Path) -> dict[str, tuple[str, str, str]]:
        """{path: (mode, type, object)} of every file in ``tree``."""
        listed = self._git("ls-tree", "-r", "-z", tree, cwd=cwd).stdout.decode("utf-8", errors="surrogateescape")
        found = {}
        for item in listed.split("\0"):
            if not item:
                continue
            meta, _, path = item.partition("\t")
            mode, kind, sha = meta.split()
            found[path] = (mode, kind, sha)
        return found

    def tip(self) -> str | None:
        """The commit the public Set's branch is at, or None when it has none."""
        return self._tip()

    def reroot(self, dry: bool = False) -> dict:
        """Puts one commit with no parent and the branch's tree in place of its history, once, and keeps the old tip
        as ``refs/wb/rerooted``. Nothing is pushed."""
        tip = self._tip()
        kept = self._git("rev-parse", "--verify", "-q", REROOTED, check=False).stdout.decode().strip()
        # A branch that descends from the kept tip was never replaced: a reroot stopped before it moved the branch.
        if kept and (tip is None or self._git("merge-base", "--is-ancestor", kept, tip, check=False).returncode != 0):
            raise WorkspaceError(f"the public Set was rerooted already (from {kept[:12]}, {REROOTED}); a second one "
                                 "would orphan every set.pin made since")
        if tip is None:
            raise WorkspaceError(f"the public Set's {self.branch} has no commit, so there is nothing to reroot: wb "
                                 "public makes the first one")
        if len(self._git("rev-list", "--parents", "-n", "1", tip).stdout.decode().split()) == 1:
            raise WorkspaceError(f"the public Set's {self.branch} starts at {tip[:12]}, which has no parent already")
        try:
            doc = json.loads(self._git("show", f"{tip}:{SET_FILE}").stdout.decode())
        except ValueError:
            raise WorkspaceError(f"the public Set's {SET_FILE} at {tip[:12]} cannot be read") from None
        commit = self._commit(self._entries(tip, self.repo), None, self._message({}, doc, [], first=True))
        self._judge(commit)
        if dry:
            self.say(f"would put {commit[:12]}, with no parent and the same tree, in place of {tip[:12]} (dry: "
                     f"{self.branch} did not move)")
            return {"state": "dry", "commit": commit, "replaced": tip}
        if kept != tip:
            made = self._git("update-ref", REROOTED, tip, kept or "0" * 40, check=False)
            if made.returncode != 0:
                raise WorkspaceError(f"{REROOTED} was made by another run meanwhile; nothing was moved")
        moved = self._git("update-ref", f"refs/heads/{self.branch}", commit, tip, check=False)
        if moved.returncode != 0:
            self._git("update-ref", "-d", REROOTED, tip, check=False)
            raise WorkspaceError(f"the public Set's {self.branch} moved while this commit was made; run it again")
        self.say(f"{self.branch} {tip[:12]} -> {commit[:12]}, with no parent; the old tip is kept as {REROOTED}. "
                 "Nothing was pushed: every set.pin that names an old commit must be landed again, and wb mirror "
                 "<remote> set --replace-history sends it to a mirror that holds other history")
        return {"state": "rerooted", "commit": commit, "replaced": tip}

    def _tip(self) -> str | None:
        done = self._git("rev-parse", "--verify", "-q", f"refs/heads/{self.branch}^{{commit}}", check=False)
        return done.stdout.decode().strip() or None

    def run(self, dry: bool = False) -> dict:
        """Brings the public Set to the Set's head: derives it, checks it, and (unless ``dry``) commits it on the
        branch when its tree changes, then pushes the branch to ``remote`` when one is named."""
        revision = git(self.home, "rev-parse", "--verify", "refs/heads/main^{commit}")
        text = git(self.home, "show", f"{revision}:{SET_FILE}") + "\n"
        doc = derive(self.values, text, self._used(json.loads(text)))
        found = problems(self.values, doc)
        if found:
            raise WorkspaceError("the public Set would carry what it may not, so nothing was written: "
                                 + "; ".join(found))
        text = text_of(doc).encode("utf-8")
        parent = self._tip()
        before = self._entries(parent, self.repo) if parent else {}
        theirs = self._entries(revision, self.home)
        wanted: dict[str, tuple[str, str, str]] = {}
        for path, entry in theirs.items():
            if entry[1] != "blob":
                raise WorkspaceError(f"the Set's {path} is a {entry[1]}, which the public Set cannot carry")
            wanted[path] = entry
        for path in self.values.get("own") or []:
            if path in before:
                wanted[path] = before[path]  # the public Set's own file, whatever the Set has
        blob = self._git("hash-object", *([] if dry else ["-w"]), "--stdin", data=text).stdout.decode().strip()
        wanted[SET_FILE] = ("100644", "blob", blob)
        changed = sorted(path for path in set(wanted) | set(before) if wanted.get(path) != before.get(path))
        try:
            previous = json.loads(self._git("show", f"{parent}:{SET_FILE}").stdout.decode()) if parent and \
                SET_FILE in before else {}
        except ValueError:
            previous = {}  # a set.json it cannot read says nothing of what moved; the message then says set.json
        message = self._message(previous, doc, changed, first=parent is None)
        if not changed:
            self.say(f"the public Set is at the Set's head already ({(parent or '')[:12]})")
            return {**self._push(parent, dry), "state": "current", "commit": parent, "set": revision}
        if dry:
            self.say(f"would commit on {self.branch}: {message.splitlines()[0]} (dry: nothing was written)")
            return {"state": "dry", "commit": None, "parent": parent, "set": revision, "changed": changed,
                    "set_json": text.decode(), "message": message}
        for path in changed:
            entry = wanted.get(path)
            if entry and self._git("cat-file", "-e", entry[2], check=False).returncode != 0:
                data = self._git("cat-file", "blob", entry[2], cwd=self.home).stdout
                made = self._git("hash-object", "-w", "--stdin", data=data).stdout.decode().strip()
                if made != entry[2]:
                    raise WorkspaceError(f"{path} was not copied whole into the public Set ({made[:12]} is not "
                                         f"{entry[2][:12]})")
        commit = self._commit(wanted, parent, message)
        self._judge(commit)
        moved = self._git("update-ref", f"refs/heads/{self.branch}", commit, parent or "0" * 40, check=False)
        if moved.returncode != 0:
            raise WorkspaceError(f"the public Set's {self.branch} moved while this commit was made; wb public again")
        self.say(f"{self.branch} {(parent or 'new')[:12]} -> {commit[:12]}: {message.splitlines()[0]}")
        return {**self._push(commit, dry), "state": "committed", "commit": commit, "parent": parent,
                "set": revision, "changed": changed}

    def _used(self, doc: dict) -> set[str]:
        """What the public lines use, from each one's project.toml at its commit in the Set; refused when one cannot
        be read, since a third entry it might not use must not go public by default."""
        import tomllib
        projects, used = self.workspace.projects(), set()
        for name in self.values["lines"]:
            line = (doc.get("projects") or {}).get(name)
            if line is None:
                continue
            project = projects.get(name)
            if project is None:
                raise WorkspaceError(f"{name} is not a project here ([modules.ci.projects.{name}]), so which third "
                                     "entries it uses is not known and nothing was written")
            shown = subprocess.run(["git", "show", f"{line['commit']}:project.toml"], cwd=project.repo,
                                   capture_output=True, env={**os.environ, **GIT_ENV})
            try:
                if shown.returncode != 0:
                    raise ValueError(shown.stderr.decode(errors="replace").strip()[-200:])
                used |= used_names(tomllib.loads(shown.stdout.decode("utf-8")))
            except ValueError as error:
                raise WorkspaceError(f"{name}'s project.toml at {line['commit'][:12]} cannot be read ({error}), so "
                                     "which third entries it uses is not known and nothing was written") from None
        return used

    def _message(self, before: dict, after: dict, changed: list[str], first: bool = False) -> str:
        """The subject names what moved (each moved line by its new commit only), and the body each line it carries
        now; nothing about the Set's own revision or history."""
        old, new = before.get("projects") or {}, after.get("projects") or {}
        parts = []
        for name in sorted(set(old) | set(new)):
            if name not in new:
                parts.append(f"{name} removed")
            elif (old.get(name) or {}).get("commit") != new[name].get("commit"):
                parts.append(f"{name} {new[name]['commit'][:8]}")
        for key, label in (("third", "third entries"), ("platform", "platform"), ("doctor", "doctor.exempt")):
            if before.get(key) != after.get(key) and before:
                parts.append(label)
        files = [path for path in changed if path != SET_FILE]
        if files:
            parts.append("files " + ", ".join(files) if len(files) <= 3 else f"{len(files)} files")
        if first:
            parts = ["public lines, third entries and platform"]
        body = [f"{name} at {line['commit']} on {line.get('branch') or 'main'}" for name, line in sorted(new.items())]
        return "The Set: " + ", ".join(parts or ["set.json"]) + "\n\n" + "\n".join(body) + "\n"

    def _commit(self, wanted: dict, parent: str | None, message: str) -> str:
        name = self._git("config", "user.name", check=False).stdout.decode().strip()
        email = self._git("config", "user.email", check=False).stdout.decode().strip()
        if not name or not email:
            raise WorkspaceError(f"the public Set's repository {self.repo} has no user.name and user.email: set the "
                                 "identity its commits are published as (git -C <repo> config user.name ...)")
        identity = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name,
                    "GIT_COMMITTER_EMAIL": email}
        with tempfile.TemporaryDirectory(prefix="wb-public-") as scratch:
            env = {**identity, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
            listing = "".join(f"{mode} {sha}\t{path}\0" for path, (mode, _, sha) in sorted(wanted.items()))
            self._git("update-index", "--add", "-z", "--index-info", data=listing.encode("utf-8", "surrogateescape"),
                      env=env)
            tree = self._git("write-tree", env=env).stdout.decode().strip()
            notes = Path(scratch) / "message"
            notes.write_text(message, encoding="utf-8")
            return self._git("commit-tree", tree, *(["-p", parent] if parent else []), "-F", str(notes),
                             env=env).stdout.decode().strip()

    def _judge(self, commit: str):
        """Refuses the commit before the branch moves: a forbidden word anywhere in its tree (a file's contents or its
        path), its message or its identity, or a scrub finding in what it carries."""
        words = [str(word) for word in self.values.get("forbid") or [] if str(word).strip()]
        shown = self._git("log", "-1", "--format=%an <%ae>%n%cn <%ce>%n%B", commit).stdout.decode(errors="replace")
        names = self._git("ls-tree", "-r", "-z", "--name-only", commit).stdout.decode(errors="replace").split("\0")
        names = [path for path in names if path]
        found = []
        for word in words:
            if word.lower() in shown.lower():
                found.append(f"its message or identity holds {word!r}")
            grep = self._git("grep", "-l", "-i", "-F", "-e", word, commit, check=False)
            if grep.returncode == 0:
                paths = [line.split(":", 1)[-1] for line in grep.stdout.decode(errors="replace").splitlines()]
                found.append(f"{', '.join(paths)} holds {word!r}")
            elif grep.returncode != 1:
                found.append(f"its tree could not be searched for {word!r}")
            named = [path for path in names if word.lower() in path.lower()]
            if named:
                found.append(f"the path {', '.join(named)} holds {word!r}")
        from orthrus_tools import scrub
        try:
            rules = scrub.Rules.load(self.repo)
            found += [str(finding) for finding in scrub.check_commit(self.repo, commit, rules)]
        except scrub.ToolError as error:
            found.append(f"the scrub could not run: {error.message if hasattr(error, 'message') else error}")
        if found:
            raise WorkspaceError(f"the public Set's commit {commit[:12]} was refused, and its branch did not move: "
                                 + "; ".join(found))

    def _push(self, commit: str | None, dry: bool) -> dict:
        """Pushes the branch to ``remote`` (fast-forward only) when one is named; {} when none is."""
        remote = str(self.values.get("remote") or "")
        if not remote or not commit:
            return {}
        if remote not in self._git("remote").stdout.decode().split():
            raise WorkspaceError(f"[workspace.public] remote {remote} is not a remote of {self.repo}")
        pushed = self._git("push", "--quiet", *(["--dry-run"] if dry else []), remote,
                           f"{commit}:refs/heads/{self.branch}", check=False)
        if pushed.returncode != 0:
            raise WorkspaceError(f"the public Set's {self.branch} could not be pushed to {remote} (nothing is "
                                 f"forced): {pushed.stderr.decode(errors='replace').strip()[-300:]}")
        return {"pushed": remote}


def main(args) -> int:
    from . import landers
    try:
        workspace = Workspace()
        landers.Gate(workspace.ci).check()  # it publishes what a landing publishes, so a lander runs it
        public = Public(workspace)
        result = public.reroot(dry=args.dry) if args.reroot else public.run(dry=args.dry)
    except WorkspaceError as error:
        _say(str(error))
        return 2
    if args.json:
        print(json.dumps(result, indent=1))
    return 0
