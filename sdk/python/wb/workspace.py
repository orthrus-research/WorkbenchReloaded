"""The workspace as the host sees it: which registered project a folder belongs to, the tree a worktree would
commit (written by the host's own git, so line endings, file modes and excludes are the host's), and the jobs file
and run records a commit is judged by. Everything here runs on the host with no daemon.

A project is found by its repository, not by a folder: every linked worktree of a registered repository shares its
git common dir, so a parked main checkout stops mattering."""

from __future__ import annotations

import functools
import json
import os
import posixpath
import re
import shlex
import socket
import subprocess
import tempfile
import unicodedata
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from . import config as wbconfig

REPO = Path(__file__).resolve().parents[3]  # the Workbench checkout this CLI runs from
# Reading never refreshes anyone's index, and reads each commit itself, whatever refs/replace or a grafts file shows in
# its place: a push sends the commit itself. The grafts file named cannot exist, which git takes without a word.
GIT_ENV = {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_GRAFT_FILE": os.path.join(os.devnull, "none")}
REMOTE = "origin"  # the remote wb lands to and cuts work from when [workspace] remote names none


class WorkspaceError(Exception):
    """Something about the workspace a person can fix; the message names the fix."""


def git(cwd: Path, *args: str, env: dict | None = None, check: bool = True, text: bool = True):
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=text,
                          env={**os.environ, **GIT_ENV, **(env or {})})
    if check and done.returncode != 0:
        detail = (done.stderr if text else done.stderr.decode("utf-8", "replace")).strip()
        raise WorkspaceError(f"git {' '.join(args[:3])} failed in {cwd}: {detail[-300:]}")
    return done.stdout.strip() if text else done.stdout


def common_dir(path: Path) -> Path | None:
    """The git common dir of the repository ``path`` is in, or None outside any repository."""
    done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=path,
                          capture_output=True, text=True, env={**os.environ, **GIT_ENV})
    return Path(done.stdout.strip()).resolve() if done.returncode == 0 and done.stdout.strip() else None


def url_host(url: str | None) -> tuple[str, str] | None:
    """The host and port of a git remote URL as ``(host, port)``, the host in lower case and the port '' when the URL
    names none: http(s)://, ssh://, git:// and scp-like ``user@host:path`` forms. None for a local path, an empty
    URL, or one that cannot be read, which no forge rule takes."""
    url = (url or "").strip()
    if not url:
        return None
    if "://" in url:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme.lower() not in ("http", "https", "ssh", "git", "git+ssh", "ssh+git"):
            return None
        try:
            port = parts.port
        except ValueError:
            return None
        return (parts.hostname, str(port or "")) if parts.hostname else None
    # scp-like: [user@]host:path, where git takes it so only when no slash comes before the first colon
    head, colon, _ = url.partition(":")
    if not colon or "/" in head or "\\" in head:
        return None
    host = head.rpartition("@")[2].strip().lower()
    if not host or len(host) == 1:  # a one-letter host is a Windows drive letter
        return None
    return host, ""


def _forge_entry(entry: str) -> tuple[str, str] | None:
    """A [workspace] private_forges entry as ``(host, port)``: host:port, a host alone (any port), or a URL."""
    entry = str(entry).strip()
    if "://" in entry:
        return url_host(entry)
    host, colon, port = entry.rpartition(":")
    if colon and port.isdigit() and host:
        return host.lower(), port
    return (entry.lower(), "") if entry and "/" not in entry and "@" not in entry else None


def host_key(host: str) -> str:
    """One name for a host that has several: this machine (its loopback addresses and its own name) is ``localhost``,
    and GitHub's web and ssh hosts are ``github.com``. Any other host is itself, in lower case."""
    host = host.strip("[]").rstrip(".").lower()
    own = socket.gethostname().rstrip(".").lower()
    short = own.partition(".")[0]
    if host in ("localhost", "localhost.localdomain", "::1", "::", "0.0.0.0") or (
            own and host in (own, short, f"{short}.local")):
        return "localhost"
    if re.fullmatch(r"[0-9.]+", host):
        try:
            return "localhost" if socket.inet_aton(host)[0] == 127 else host
        except OSError:
            return host
    return "github.com" if host in ("www.github.com", "ssh.github.com") else host


@functools.lru_cache(maxsize=256)
def _ssh_host(command: str, target: str) -> str | None:
    """The host ssh itself connects to for ``target``, by its own configuration (``ssh -G`` prints it and connects to
    nothing); None when the ssh command cannot say."""
    try:
        done = subprocess.run([*shlex.split(command), "-G", target], capture_output=True, text=True, timeout=10,
                              stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    found = re.search(r"^hostname (\S+)$", done.stdout, re.MULTILINE) if done.returncode == 0 else None
    return found[1] if found else None


def _local_key(path: str, base: Path | None) -> str:
    """The repository a local path names, as the real path of its git common dir, looked for where git looks; the real
    path itself when there is no repository."""
    full = Path(base or Path.cwd()) / Path(path).expanduser()
    for found in (full / ".git", full, Path(f"{full}.git")):
        if (found / "HEAD").is_file() or (found.name == ".git" and found.is_file()):
            common = common_dir(found if found.is_dir() else found.parent)
            if common is not None:
                return str(common)
    return os.path.realpath(full).removesuffix(".git")


def local_url(url: str, base: Path) -> str:
    """``url`` with a relative local path made absolute from ``base``, the folder git ran in; any other as it is."""
    if "://" in url or "::" in url or url_host(url) is not None or not url.strip():
        return url
    return str(base / url)


def repository_key(url: str | None, repo: Path | None = None) -> tuple | None:
    """What tells one repository from another, however its URL is written: the host with its path, without the user,
    the port, a closing slash or .git. The host is the one git reaches from ``repo``: an ssh alias is resolved as ssh
    resolves it, and a host with several names has one (host_key). A local path is the repository it leads to, a
    relative one from ``repo``, and so is a file:// URL, whose host git does not look at. None for an empty URL."""
    url = re.sub(r"^[A-Za-z0-9+.-]+::", "", (url or "").strip())  # a named transport: https::https://host/path
    if not url:
        return None
    bracketed = re.fullmatch(r"(?:([^@/\[]+)@)?\[(?:([^@\]]+)@)?([^\]]+)\]:(.*)", url)  # [user@host:port]:path
    if bracketed:
        user, host, path = bracketed[1] or bracketed[2], bracketed[3], bracketed[4]
        host = host if host.count(":") > 1 else host.partition(":")[0]
        ssh = True
    elif (found := url_host(url)) is None:
        if url.lower().startswith("file://"):
            url = "/" + urllib.parse.unquote(url[7:].partition("/")[2])
        return "", _local_key(url, repo)
    elif "://" in url:
        parts = urllib.parse.urlsplit(url)
        user, host, path = parts.username, found[0], urllib.parse.unquote(parts.path)
        ssh = "ssh" in parts.scheme.lower()
    else:
        head, _, path = url.partition(":")
        user, host, ssh = head.rpartition("@")[0], found[0], True
    if ssh and not host.startswith("-"):
        command = (os.environ.get("GIT_SSH_COMMAND")
                   or (git(repo, "config", "core.sshCommand", check=False) if repo else "")
                   or (shlex.quote(os.environ["GIT_SSH"]) if os.environ.get("GIT_SSH") else "ssh"))
        host = _ssh_host(command, f"{user}@{host}" if user else host) or host
    return host_key(host), posixpath.normpath(f"/{path.strip('/')}").strip("/").removesuffix(".git").casefold()


def mirror_prefix(text: str) -> tuple[str, str] | None:
    """A [workspace.mirror.<name>] url as what repository_key says of the repositories below it: the host and the
    first part of the path ('': all of it). None when it is neither a host, a host with a path, nor such a web URL,
    or when it is one name alone, which is a remote's name more often than a host's."""
    found = re.fullmatch(r"(?:https?://)?([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)((?:/[^\s/:@*?#%]+)*)/?", text.lower())
    if found is None or {".", ".."} & set(found[2].split("/")):
        return None
    host, path = host_key(found[1]), found[2].strip("/").removesuffix(".git").casefold()
    return (host, path) if path or "." in host or host == "localhost" else None


# A snapshot's whole message by its form alone: what it is, its source, and whoever the source credits.
SNAPSHOT = re.compile(r"([^\n]+) at ([0-9a-f]{12})\n\nSource-Commit: ([0-9a-f]{40})\n(?:Co-authored-by: [^\n]+\n)*")
CREDIT = re.compile(r"[^<>]*[^<>\s]\s+<([^<>\s]+)>")  # "Name <address>", the address its one group


def credited(repo: Path, commit: str) -> list[str]:
    """Whom the message of ``commit`` itself credits, as "Name <address>": the values of its Co-authored-by trailers as
    git reads them, in their order, an address named again (compared without case) left out, and so is a value that is
    not a name and an address. Nothing of its ancestors is read."""
    found: dict[str, str] = {}
    for value in trailers(repo, commit, "Co-authored-by").decode("utf-8", errors="replace").split("\n"):
        value = value.strip()
        said = CREDIT.fullmatch(value)
        if said and not any(unwritable(c) for c in value):
            found.setdefault(said[1].casefold(), value)
    return list(found.values())


def unwritable(c: str) -> bool:
    """Whether a credit with ``c`` cannot stand in a snapshot: a control character or a line separator, or a Unicode
    noncharacter, which git commit-tree does not write as it is given."""
    point = ord(c)
    return unicodedata.category(c) in ("Cc", "Zl", "Zp") or 0xFDD0 <= point <= 0xFDEF or point & 0xFFFE == 0xFFFE


def trailers(repo: Path, commit: str, key: str) -> bytes:
    """The values of the ``key`` trailers of the message of ``commit``, one on each line, as git reads them where no
    configuration applies."""
    # The id of a snapshot must not depend on who makes it, and any trailer.* setting changes what git takes for a
    # trailer, which -c cannot undo. So git reads the checkout's objects from an empty repository of its own.
    # A shallow checkout's list of where its history stops goes with them, or git looks for parents it lacks.
    objects, shallow = (git(repo, "rev-parse", "--path-format=absolute", "--git-path", name)
                        for name in ("objects", "shallow"))
    with tempfile.TemporaryDirectory() as bare:
        env = {**os.environ, **GIT_ENV, "GIT_DIR": bare, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                     "GIT_WORK_TREE"):  # init --bare refuses with a work tree set
            env.pop(name, None)

        def run(*words: str, **more: str) -> bytes:
            done = subprocess.run(["git", *words], cwd=bare, capture_output=True, env={**env, **more})
            if done.returncode != 0:
                detail = done.stderr.decode("utf-8", "replace").strip()
                raise WorkspaceError(f"the trailers of {commit[:12]} could not be read: {detail[-300:]}")
            return done.stdout
        run("init", "-q", "--bare", "--template=", "--object-format=sha1")
        # Not show -s: it still makes a diff, which fails in a partial clone that lacks the trees or blobs.
        return run("log", "--no-walk", "--no-show-signature",
                   f"--format=%(trailers:key={key},valueonly=true,unfold=true)", commit,
                   GIT_OBJECT_DIRECTORY=objects, GIT_SHALLOW_FILE=shallow)


def snapshot_message(repo: Path, project: str, commit: str) -> str:
    """The message of the snapshot of ``commit``, which is in ``repo``: what it is, the landed commit it holds the files
    of, and a Co-authored-by line for each one that commit is credited to."""
    credits = "".join(f"Co-authored-by: {who}\n" for who in credited(repo, commit))
    return f"{project} at {commit[:12]}\n\nSource-Commit: {commit}\n{credits}"


@dataclass
class Project:
    name: str
    entry: dict          # its [modules.ci.projects.<name>] table
    repo: Path           # the registered checkout, as the host names it
    common: Path | None  # its git common dir
    remote: str = REMOTE  # the remote wb lands it to and cuts its work from ([workspace] remote)


class Workspace:
    def __init__(self, config=None):
        self.config = config or wbconfig.load()
        self.values = self.config.values
        ci = (self.values.get("modules") or {}).get("ci") or {}
        self.ci = ci
        self._projects: dict[str, Project] | None = None

    # -- paths ------------------------------------------------------------------------------------------------
    def host_path(self, value: str) -> Path:
        """A configured path as the host names it: a container path under a root is translated back."""
        for name, root in wbconfig.roots(self._config()).items():
            container = wbconfig.root_mount(name, root).rstrip("/")
            if container and (value == container or value.startswith(container + "/")):
                rest = value[len(container):].lstrip("/")
                return Path(str(root["host"])) / rest if rest else Path(str(root["host"]))
        return Path(value)

    def folder(self, key: str) -> Path | None:
        """A folder under [paths] out (``store``, ``records``, ``pin_cache``) as the host names it; None when the
        machine names no [paths] out."""
        value = wbconfig.folders(self._config(), container=False).get(key)
        return self.host_path(value) if value else None

    def _config(self) -> wbconfig.Config:
        """The machine config this workspace reads, with its [modules.ci] table as ``ci`` holds it."""
        config = getattr(self, "config", None)
        values = dict(getattr(self, "values", None) or {})
        values["modules"] = {**(values.get("modules") or {}), "ci": self.ci}
        return wbconfig.Config(getattr(config, "folder", None), values, getattr(config, "origins", {}))

    @property
    def remote(self) -> str:
        """The git remote wb lands to and cuts work from, by name: [workspace] remote, default origin. A name git would
        read as an option, a path or a URL is refused here rather than handed to git."""
        name = str((self.values.get("workspace") or {}).get("remote") or REMOTE).strip()
        if not name or name.startswith("-") or any(c in name for c in "/:\\ \t\n") or name in (".", ".."):
            raise WorkspaceError(f"[workspace] remote is {name!r}: give the name of a git remote, such as origin")
        return name

    def mirrors(self) -> list[str]:
        """The git remotes wb mirror may carry the Set's lines to, by name: [workspace] mirrors, then each remote a
        [workspace.mirror.<name>] table names (a table lists its mirror too), default none. Each name is refused as
        [workspace] remote's is, and so is the landing remote itself, which wb land publishes to already."""
        workspace = self.values.get("workspace") or {}
        listed = workspace.get("mirrors") or []
        if isinstance(listed, str):
            listed = [listed]
        names = []
        tables = self._mirror_tables()
        for entry, where in [*((e, "[workspace] mirrors lists") for e in listed),
                             *((e, "a [workspace.mirror.<name>] table names") for e in tables)]:
            name = str(entry).strip()
            if not name or name.startswith("-") or any(c in name for c in "/:\\ \t\n") or name in (".", ".."):
                raise WorkspaceError(f"{where} {name!r}: give the name of a git remote, such as github")
            if name == self.remote:
                raise WorkspaceError(f"{where} {name}, the remote wb land publishes to: a mirror is another remote")
            if name not in names:
                names.append(name)
        return names

    def _mirror_tables(self) -> dict[str, dict]:
        """[workspace.mirror.<name>] tables by name, each checked as the daemon checks it (follow, a bool, default
        false; history, a bool, default true; url, a string, default ''; no other key), and its url as a host with or
        without a path."""
        from wb_core import settings, types
        tables = (self.values.get("workspace") or {}).get("mirror") or {}
        if not isinstance(tables, dict):
            raise WorkspaceError("[workspace] mirror must be a table of [workspace.mirror.<name>] tables")
        fields = settings.WORKSPACE["mirror"]["entries"]["fields"]
        checked = {}
        for name, table in tables.items():
            if not isinstance(table, dict):
                raise WorkspaceError(f"[workspace.mirror.{name}] must be a table, such as follow = true")
            try:
                checked[name] = types.validate(fields, table, where="keys")
            except types.ValueError_ as error:
                raise WorkspaceError(f"[workspace.mirror.{name}] {error.field}: {error.detail}") from None
            url = checked[name]["url"]
            if url and mirror_prefix(url) is None:
                raise WorkspaceError(f"[workspace.mirror.{name}] url is {url!r}: give the mirror's host, or the host "
                                     "with the first part of the path, without a user or a port, such as github.com "
                                     "or github.com/my-org")
        return checked

    def following(self) -> list[str]:
        """The mirrors every landing owes a push of its branches and tag ([workspace.mirror.<name>] follow = true),
        by name; default none, so a mirror is reached only by wb mirror unless machine config says otherwise."""
        listed = self.mirrors()  # each name checked, the landing remote refused
        tables = self._mirror_tables()
        return [name for name in listed if (tables.get(name) or {}).get("follow") is True]

    def snapshot_mirrors(self) -> list[str]:
        """The mirrors that take snapshots and no history ([workspace.mirror.<name>] history = false), by name;
        default none."""
        listed = self.mirrors()
        tables = self._mirror_tables()
        return [name for name in listed if (tables.get(name) or {}).get("history") is False]

    def external(self) -> list[Path]:
        """The folders whose worktrees another tool made and manages, which wb work never moves or removes:
        [workspace] external, each with ~ expanded, default none. Only the config says so; nothing is guessed from the
        environment."""
        listed = (self.values.get("workspace") or {}).get("external") or []
        if isinstance(listed, str):
            listed = [listed]
        return [Path(str(entry).strip()).expanduser() for entry in listed if str(entry).strip()]

    def managed_by_another(self, path: Path) -> Path | None:
        """The [workspace] external folder ``path`` is at or under, as configured; None when it is under none."""
        here = path.resolve()
        for root in self.external():
            if here == root.resolve() or root.resolve() in here.parents:
                return root
        return None

    def private_forge(self, url: str | None) -> str | None:
        """The [workspace] private_forges entry the host of ``url`` matches, or None: the push is gated as anywhere.
        Only the URL decides, never the remote's name, since checkouts name the forge differently; this machine's own
        names and loopback addresses are one host. A URL that cannot be read, a local path and a host not listed are
        all None."""
        found = url_host(url)
        if found is None:
            return None
        listed = (self.values.get("workspace") or {}).get("private_forges") or []
        if isinstance(listed, str):
            listed = [listed]
        for entry in listed:
            rule = _forge_entry(entry)
            if rule and host_key(rule[0]) == host_key(found[0]) and rule[1] in ("", found[1]):
                return str(entry)
        return None

    def projects_root(self) -> str:
        """The folder project homes are under, as the host names it: [workspace] root, else the older
        [modules.ci] projects_root; "" when neither is set."""
        return str((self.values.get("workspace") or {}).get("root") or self.ci.get("projects_root") or "")

    def records(self, project: str) -> Path:
        folder = self.folder("records")
        if folder is None:
            raise WorkspaceError("[paths] out is not set, so the host cannot read CI's records (<out>/ci/records)")
        return folder / project

    # -- projects ---------------------------------------------------------------------------------------------
    def projects(self) -> dict[str, Project]:
        if self._projects is None:
            found = {}
            root = self.projects_root()
            for name, entry in (self.ci.get("projects") or {}).items():
                repo = str(entry.get("repo") or "")
                if not repo:
                    continue
                if root and not repo.startswith("/"):
                    repo = posixpath.join(root, repo)
                path = Path(repo)
                found[name] = Project(name, dict(entry), path, common_dir(path) if path.is_dir() else None,
                                      self.remote)
            self._projects = found
        return self._projects

    def project_for(self, folder: Path) -> tuple[Project, Path]:
        """The registered project ``folder`` belongs to, and the top of the worktree it is in."""
        common = common_dir(folder)
        if common is None:
            raise WorkspaceError(f"{folder} is not in a git repository")
        top = Path(git(folder, "rev-parse", "--show-toplevel"))
        for project in self.projects().values():
            if project.common == common:
                return project, top
        names = ", ".join(sorted(self.projects())) or "none"
        raise WorkspaceError(f"{top} is not a registered project (registered: {names}); register its repository "
                             "under [modules.ci.projects] in the organisation config")

    def find(self, folder: Path) -> Project | None:
        try:
            return self.project_for(folder)[0]
        except WorkspaceError:
            return None

    # -- trees ------------------------------------------------------------------------------------------------
    def would_be(self, worktree: Path) -> dict:
        """The commit a check of ``worktree`` should test: HEAD when it is clean, else a commit object holding the
        tree the host's git would commit now (staged and unstaged changes, untracked files not ignored), parented
        on HEAD. The object goes into the repository's object store and nothing else changes: no ref, no index,
        no file in the worktree. Its tree is what a pass vouches for, so the pass stands for the commit to come."""
        head = git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
        index = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        with tempfile.TemporaryDirectory(prefix="wb-tree-") as scratch:
            copy = Path(scratch) / "index"
            if index.is_file():
                written = index.stat()  # before the read: an index replaced in between only makes git read more
                copy.write_bytes(index.read_bytes())  # its stat data makes add --all read only what changed
                # Git reads a file no older than the index, in case it was edited in the same tick; a younger copy
                # would hide such an edit.
                os.utime(copy, ns=(written.st_atime_ns, written.st_mtime_ns))
            env = {"GIT_INDEX_FILE": str(copy)}
            git(worktree, "add", "--all", ".", env=env)
            tree = git(worktree, "write-tree", env=env)
        if tree == git(worktree, "rev-parse", f"{head}^{{tree}}"):
            return {"commit": head, "tree": tree, "dirty": False, "head": head}
        commit = git(worktree, "commit-tree", tree, "-p", head, "-m", "the working tree, as wb check tests it",
                     env={"GIT_AUTHOR_NAME": "wb", "GIT_AUTHOR_EMAIL": "wb@example.invalid",
                          "GIT_COMMITTER_NAME": "wb", "GIT_COMMITTER_EMAIL": "wb@example.invalid"})
        return {"commit": commit, "tree": tree, "dirty": True, "head": head}

    # -- the gate ---------------------------------------------------------------------------------------------
    def engine(self):
        from orthrus_tools import actions
        return actions

    def jobs_name(self, project: Project) -> str:
        return str(project.entry.get("config") or self.engine().PROJECT_FILE).replace("\\", "/")

    def config_at(self, project: Project, sha: str, scratch: Path):
        """The engine's config from the jobs file in commit ``sha``, with CI's records; None when it has none."""
        actions = self.engine()
        configured = (project.entry or {}).get("config")
        for name in [str(configured)] if configured else actions.config_names():
            shown = subprocess.run(["git", "show", f"{sha}:{name}"], cwd=project.repo,
                                   capture_output=True, env={**os.environ, **GIT_ENV})
            if shown.returncode == 0:
                break
        else:
            return None
        copy = scratch / f"jobs-{sha[:12]}" / Path(name).name
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(shown.stdout)
        config = actions.load(project.repo, copy)
        config.runs = self.records(project.name)
        return config

    # -- the Set ----------------------------------------------------------------------------------------------
    def set_home(self) -> Path | None:
        configured = str((self.values.get("workspace") or {}).get("set") or "")
        return Path(configured) if configured and (Path(configured) / "HEAD").is_file() else None

    def set_head(self) -> str | None:
        """The commit at the head of this machine's Set (its home's main), or None when there is no Set."""
        home = self.set_home()
        if home is None:
            return None
        return git(home, "rev-parse", "-q", "--verify", "refs/heads/main^{commit}", check=False) or None

    def set_line(self, name: str) -> dict | None:
        """The project's line at the head of this machine's Set, or None when it has none (or there is no Set)."""
        home = self.set_home()
        if home is None:
            return None
        shown = subprocess.run(["git", "show", "refs/heads/main:set.json"], cwd=home, capture_output=True,
                               text=True, encoding="utf-8", env={**os.environ, **GIT_ENV})
        if shown.returncode != 0:
            return None
        try:
            return (json.loads(shown.stdout).get("projects") or {}).get(name)
        except ValueError:
            return None

    def set_file(self) -> dict:
        """set.json at the head of this machine's Set; empty when there is no Set or it cannot be read."""
        home = self.set_home()
        if home is None:
            return {}
        shown = subprocess.run(["git", "show", "refs/heads/main:set.json"], cwd=home, capture_output=True,
                               text=True, encoding="utf-8", env={**os.environ, **GIT_ENV})
        try:
            return json.loads(shown.stdout) if shown.returncode == 0 else {}
        except ValueError:
            return {}

    def set_branch(self, project: Project, line: dict | None = None) -> tuple[str, str | None, str | None]:
        """The project's set-named branch and its tip as ``(branch, ref, commit)``: the branch its line names, else
        the ``[project] branch`` its main carries (default main). The tip is the published branch
        (``refs/remotes/<remote>/<branch>``, [workspace] remote) where the checkout has one, else its local branch; ref and commit are
        None when it has neither. Nothing is fetched."""
        line = line if line is not None else self.set_line(project.name)
        branch = str((line or {}).get("branch") or "main")
        if not project.repo.is_dir():
            return branch, None, None

        def tip(name: str):
            for ref in (f"refs/remotes/{project.remote}/{name}", f"refs/heads/{name}"):
                found = git(project.repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False)
                if found:
                    return ref, found
            return None, None

        ref, commit = tip(branch)
        if not line and commit:
            import tomllib
            shown = git(project.repo, "show", f"{commit}:project.toml", check=False)
            try:
                named = str((tomllib.loads(shown).get("project") or {}).get("branch") or "") if shown else ""
            except tomllib.TOMLDecodeError:
                named = ""
            if named and named != branch:
                branch = named
                ref, commit = tip(branch)
        return branch, ref, commit

    def store_root(self) -> Path | None:
        return self.folder("store")

    # -- mirrors without history --------------------------------------------------------------------------------
    def remote_urls(self, repo: Path, remote: str, push_only: bool = False) -> list[str]:
        """Every URL ``remote`` has in ``repo``, as git resolves them (the ones it pushes to alone with
        ``push_only``); empty when it has no such remote."""
        found = []
        for args in ((("--push",),) if push_only else (("--push",), ())):
            listed = git(repo, "remote", "get-url", "--all", *args, remote, check=False)
            found += [url for url in listed.splitlines() if url.strip() and url not in found]
        return found

    def history_free(self, repo: Path, remote: str | None, url: str | None) -> str | None:
        """The mirror a push from ``repo`` to ``remote`` at ``url`` reaches when it is one that takes snapshots only,
        else None. The mirror is known by the remote's name, by its URL (git names a push to a bare URL by that URL),
        or by the url its table gives, in a checkout that has no remote for it too. It is never the mirror when the
        URL is one the landing remote has in ``repo``, or its host is one of [workspace] private_forges: those keep
        the history, whatever a checkout calls them."""
        free = self.snapshot_mirrors()
        if not free:
            return None
        urls = [url] if url else (self.remote_urls(repo, remote, push_only=True) if remote else [])
        landing = self._keys(repo, self.remote)
        if any(self.private_forge(one) or repository_key(one, repo) in landing for one in urls):
            return None
        return self._free_mirror(repo, remote, urls)

    def _keys(self, repo: Path, remote: str) -> set[tuple | None]:
        """The repositories ``remote`` names in ``repo``."""
        return {repository_key(url, repo) for url in self.remote_urls(repo, remote)}

    def _free_mirror(self, repo: Path, remote: str | None, urls: list[str]) -> str | None:
        """The mirror that takes snapshots only which ``remote`` or one of ``urls`` names, or None."""
        free = self.snapshot_mirrors()
        if remote in free:
            return remote
        reached = {repository_key(one, repo) for one in urls}
        tables = self._mirror_tables()

        def below(prefix: tuple[str, str] | None) -> bool:
            return prefix is not None and any(key and key[0] == prefix[0] and (
                not prefix[1] or f"{key[1]}/".startswith(f"{prefix[1]}/")) for key in reached)
        return next((name for name in free
                     if below(mirror_prefix(tables[name]["url"])) or reached & self._keys(repo, name)), None)

    def shared_url(self, repo: Path, remote: str | None, url: str | None) -> str:
        """Why a push from ``repo`` to ``url`` is refused whatever it carries, or '': the landing remote and a mirror
        that takes snapshots only both name that repository there, so it is not known which of the two rules holds. A
        private forge's URL is never the mirror's. The URL is not printed, since one may hold a password."""
        if not url or not self.snapshot_mirrors() or self.private_forge(url):
            return ""
        mirror = self._free_mirror(repo, remote, [url])
        if mirror is None or repository_key(url, repo) not in self._keys(repo, self.remote):
            return ""
        return (f"{self.remote} and {mirror} share a URL in this repository: {self.remote} keeps the history and "
                f"{mirror} takes snapshots only, so neither rule can judge a push there. Give each its own (git remote "
                f"get-url --all --push {self.remote}, and the same for {mirror}, print them; "
                f"[workspace.mirror.{mirror}] url names what is the mirror's in every checkout), then push again")

    @staticmethod
    def _has(repo: Path, commit: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo, capture_output=True,
                              env={**os.environ, **GIT_ENV}).returncode == 0

    @staticmethod
    def _reaches(repo: Path, older: str, newer: str) -> bool:
        """Whether ``older`` is ``newer`` or an ancestor of it, both in ``repo``."""
        return subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=repo, capture_output=True,
                              env={**os.environ, **GIT_ENV}).returncode == 0

    def _snapshot(self, repo: Path, commit: str) -> dict | None:
        """What a snapshot says of itself (``project``, ``source``, ``parents``), when ``commit`` is one in every
        field: a commit of at most one parent, no other header (so no signature), one identity as author and
        committer, the exact message (its credits those of the source), and the tree and committer time of the source
        it names, which must be in ``repo``. None for anything else."""
        done = subprocess.run(["git", "cat-file", "commit", commit], cwd=repo, capture_output=True,
                              env={**os.environ, **GIT_ENV})
        if done.returncode != 0:
            return None
        head, _, body = done.stdout.partition(b"\n\n")
        head = head.decode("utf-8", errors="replace")
        said = SNAPSHOT.fullmatch(body.decode("utf-8", errors="replace"))
        fields = [line.partition(" ") for line in head.split("\n")]
        keys = [key for key, _, _ in fields]
        parents = [value for key, _, value in fields if key == "parent"]
        if said is None or len(parents) > 1 or keys != ["tree", *["parent"] * len(parents), "author", "committer"]:
            return None
        project, _, source = said.groups()
        tree, author, committer = fields[0][2], fields[-2][2], fields[-1][2]
        if author != committer or not self._has(repo, source):
            return None
        if body != snapshot_message(repo, project, source).encode("utf-8"):  # bytes: nothing decoding would forgive
            return None
        there = git(repo, "show", "-s", "--format=%T %ct", source, check=False).split()
        if there[:1] != [tree] or not author.endswith(f"> {there[1]} +0000"):
            return None
        return {"project": project, "source": source, "parents": parents}

    def snapshot_source(self, repo: Path, commit: str) -> str | None:
        """The landed commit ``commit`` is a verified snapshot of, or None when it is not one (or its source is not
        in ``repo``, so it cannot be verified)."""
        found = self._snapshot(repo, commit)
        return found["source"] if found else None

    @staticmethod
    def shallow(repo: Path) -> bool:
        """Whether ``repo`` may lack part of the history of a commit it has."""
        return git(repo, "rev-parse", "--is-shallow-repository", check=False) != "false"

    def _above_snapshot(self, repo: Path, commit: str, project: str) -> bool:
        """Whether a snapshot is among ``commit`` and what it reaches: one of ``project`` by its message alone, since
        its source may be a commit this repository never had, or a verified one of another. True too when the history
        cannot be read to its end (a shallow checkout, an error), since what is below is not known then."""
        listed = subprocess.run(["git", "rev-list", "--basic-regexp", "--grep=^Source-Commit: ", commit], cwd=repo,
                                capture_output=True, text=True, env={**os.environ, **GIT_ENV})
        if listed.returncode != 0 or self.shallow(repo):
            return True
        for one in listed.stdout.split():
            raw = git(repo, "cat-file", "commit", one, check=False, text=False).decode("utf-8", errors="replace")
            said = SNAPSHOT.fullmatch(raw.partition("\n\n")[2])
            if said and (said[1] == project or self._snapshot(repo, one)):
                return True
        return False

    def mirror_holds(self, project: Project, line: str, there: str | None) -> tuple[str, str | None]:
        """What a snapshot mirror's branch is at, as ``(kind, source)``: ``absent``; ``unknown`` (this repository
        lacks the commit); ``snapshot`` with the commit it was made of; ``history`` (the line ``line`` or an ancestor
        of it, so the landing remote's own history); or ``foreign``, anything else. A snapshot is asked for first: a
        branch cut from the mirror and landed makes its snapshots ancestors of the line. A commit that stands on one
        is foreign for the same reason, though the line holds it: it was made on the mirror's branch, after the
        history there was gone. In a shallow checkout the line's history is foreign too: what is below is not known."""
        if not there or set(there) == {"0"}:
            return "absent", None
        if not self._has(project.repo, there):
            return "unknown", None
        found = self._snapshot(project.repo, there)
        if found and found["project"] == project.name:
            return "snapshot", found["source"]
        if self._reaches(project.repo, there, line) and not self._above_snapshot(project.repo, there, project.name):
            return "history", None
        return "foreign", None

    @staticmethod
    def permit_ref(mirror: str, branch: str) -> str:
        """The ref wb mirror --replace-history puts on the tip it is about to replace, for the time of that push: the
        pre-push hook takes the forced push only when it names what the mirror holds."""
        return f"refs/wb/replaced/{mirror}/{branch}"

    @staticmethod
    def kept_ref(mirror: str, branch: str) -> str:
        """The ref that keeps the tip a replacement did replace. While it is there, no other history is replaced."""
        return f"refs/wb/kept/{mirror}/{branch}"

    def replaced_once(self, repo: Path, mirror: str, branch: str) -> str:
        """Why no history is replaced on the mirror's branch any more, or '' while none was."""
        ref = self.kept_ref(mirror, branch)
        kept = git(repo, "rev-parse", "-q", "--verify", ref, check=False)
        return (f"{mirror}'s {branch} was replaced once already ({ref} keeps {kept[:12]}), so someone put history back "
                f"there, or that push was cut short. Nothing is forced again: ask the owner which it should hold (git "
                f"update-ref -d {ref} in {repo} would allow one more)") if kept else ""

    def snapshot_rule(self, project: Project, commit: str, remote_ref: str, mirror: str, there: str | None,
                      pushed: set[str] | None = None, permit: str | None = None, url: str | None = None) -> str:
        """'' when a push of ``commit`` to ``remote_ref`` on ``mirror``, which takes snapshots only, is taken, else
        why not. ``there`` is what the ref is at (None or zeros: nothing), ``pushed`` the commits the same push puts
        on the project's branch, ``permit`` the tip a replacement may replace when it is not read from its ref (a
        rehearsal, which writes none), and ``url`` where the push goes when that is not the mirror's own URL.

        The set-named branch takes only the snapshot of the line the Set records now: with no parent on a branch the
        mirror lacks, on what the mirror holds when that is a snapshot of an earlier line, and with no parent over
        the landing remote's own history, once, when the permit names exactly that tip. A tag goes on a snapshot of a
        commit that is or was the line, which the mirror's branch holds (the mirror is asked) or takes in the same
        push, and never moves. Every other ref is refused, since it would
        carry commits of the landing remote."""
        from wb_core import landing as landings
        repo = project.repo
        if project.name == "set":
            return (f"the Set's own history never goes to {mirror}, which takes snapshots only: its public Set does "
                    f"(wb mirror {mirror} set)")
        line = self.set_line(project.name) or {}
        branch, now = str(line.get("branch") or "main"), str(line.get("commit") or "")
        held = there if there and set(there) != {"0"} else None
        if remote_ref.startswith("refs/tags/"):
            tag = remote_ref.removeprefix("refs/tags/")
            if held and held != commit:
                return f"{mirror} has tag {tag} on {held[:12]}, and nothing is forced"
            plain = git(repo, "cat-file", "-t", commit, check=False) == "commit"
            found = self._snapshot(repo, commit) if plain else None
            store = self.store_root()
            if found and found["project"] == project.name and (found["source"] == now or (
                    store is not None and landings.naming(store, project.name, found["source"],
                                                          ("set-pushed", "landed"), finished=True))):
                if commit in (pushed or ()):
                    return ""
                tip = git(repo, "ls-remote", url or mirror, f"refs/heads/{branch}", check=False).split()
                if tip and self._reaches(repo, commit, tip[0]):
                    return ""
            return (f"tag {tag} on {mirror} names only a snapshot on {branch} of a commit that is or was the line; "
                    f"{commit[:12]} is not one")
        if not now or remote_ref != f"refs/heads/{branch}":
            return (f"{mirror} takes snapshots only ([workspace.mirror.{mirror}] history = false): {remote_ref} would "
                    f"carry {self.remote}'s commits there. Push it to {self.remote}; wb mirror {mirror} carries "
                    f"{branch}")
        if not self._has(repo, now):
            return (f"the line {now[:12]} is not in this repository, so no snapshot of it can be verified: fetch it "
                    f"from {self.remote}")
        kind, source = self.mirror_holds(project, now, held)
        if kind == "unknown":
            return (f"{mirror}'s {branch} is at {held[:12]}, which this repository does not have: wb mirror {mirror} "
                    "fetches it first")
        if kind == "foreign":
            return (f"{mirror}'s {branch} is at {held[:12]}, neither a snapshot Workbench made nor only "
                    f"{self.remote}'s own history: someone moved it there. Nothing is forced: ask the owner "
                    "which it should hold" + (" (this checkout is shallow, so what is below that commit is not known: "
                                              "git fetch --unshallow first)" if self.shallow(repo) else ""))
        if kind == "history":
            if why := self.replaced_once(repo, mirror, branch):
                return why
            if permit is None:
                permit = git(repo, "rev-parse", "-q", "--verify", self.permit_ref(mirror, branch), check=False)
            if permit != held:
                return (f"{mirror}'s {branch} at {held[:12]} still holds {self.remote}'s history; only wb mirror "
                        f"{mirror} {project.name} --replace-history replaces it, once")
        if kind == "snapshot" and source != now and self._reaches(repo, now, source):
            return (f"{mirror}'s {branch} already holds a snapshot of {source[:12]}, at or past the line {now[:12]} "
                    "this machine's Set records: sync the Set; nothing is sent")
        found = self._snapshot(repo, commit)
        on = [held] if kind == "snapshot" else []
        if source == now:
            why = f"it holds that snapshot already, as {held[:12]}"
        elif found is None:
            why = "it is not a snapshot of a commit this repository has"
        elif found["project"] != project.name or found["source"] != now:
            why = f"it is a snapshot of {found['project']} {found['source'][:12]}"
        elif found["parents"] != on:
            why = f"its parent is not {held[:12]}, which {mirror} holds" if on else "it has a parent"
        else:
            return ""
        return (f"{mirror}'s {branch} takes only the snapshot wb mirror {mirror} makes of the line {now[:12]}; "
                f"{commit[:12]} is not it ({why})")

    @staticmethod
    def _mirror_deletion(mirror: str, ref: str, branch: str) -> str:
        """Why ``ref`` is not deleted on a mirror that takes snapshots only, or '': its set-named branch ``branch``
        and its tags are what it publishes, and a branch deleted there would start again as a new one."""
        if ref != branch and not ref.startswith("refs/tags/"):
            return ""
        return (f"{ref} is published on {mirror}, and nothing deletes it from here: if it must go, its owner deletes "
                f"it at {mirror} itself")

    def landing_rule(self, project: Project, commit: str, remote_ref: str, remote: str | None = None,
                     there: str | None = None) -> str | None:
        """For a push to a landing ref or to the project's set-named branch: '' when a publishing landing names the
        commit, else why not. None for any other ref, which the ordinary gate judges.

        ``remote`` is the name of the remote pushed to and ``there`` the commit its ref is at (None or zeros: it has
        none). When [workspace] mirrors lists the remote, the set-named branch (the Set's main, for the Set) also
        takes exactly the commit the Set records for it now, as a fast-forward: that is wb mirror carrying a landed
        commit, which passed its gate when it landed. A forced push that would rewind the mirror is refused there,
        and any other commit is judged as anywhere."""
        from wb_core import landing as landings
        mirror = bool(remote) and remote in self.mirrors()
        if project.name == "set" and remote_ref == "refs/heads/main":
            if mirror and commit == self.set_head():
                return self._forward(project, commit, there, remote_ref, remote)
            return (f"main is the Set's own branch, which moves only by landing: wb land set={commit[:12]} from the "
                    "Set's worktree")
        line = self.set_line(project.name)
        if mirror and line and remote_ref == f"refs/heads/{line.get('branch')}" and line.get("commit") == commit:
            return self._forward(project, commit, there, remote_ref, remote)
        store = self.store_root()
        if remote_ref.startswith("refs/tags/") and line:
            # A tag names a commit that is or was the project's line: the line now, or one a landing published.
            if line.get("commit") == commit or (store is not None and landings.naming(
                    store, project.name, commit, ("set-pushed", "landed"), finished=True)):
                return ""
            tag = remote_ref.removeprefix("refs/tags/")
            return (f"tag {tag} names {commit[:12]}, which has never been {project.name}'s line: a tag goes on a "
                    f"landed commit (wb land {project.name}={commit[:12]} --tag {tag})")
        if remote_ref.startswith("refs/landed/"):
            states = ("prepared", "refs-pushed", "set-pushed")
        elif line and remote_ref == f"refs/heads/{line.get('branch')}":
            states = ("refs-pushed", "set-pushed")
        else:
            return None
        if store is not None and landings.naming(store, project.name, commit, states):
            return ""
        what = remote_ref.removeprefix("refs/heads/")
        return (f"{what} is {project.name}'s set-named branch, which moves only by landing: wb land in a worktree "
                f"at {commit[:12]} (or wb land {project.name}={commit[:12]})")

    @staticmethod
    def _forward(project: Project, commit: str, there: str | None, remote_ref: str, remote: str | None) -> str:
        """'' when moving ``remote_ref`` from ``there`` to ``commit`` is a fast-forward (or creates it), else why not."""
        if not there or set(there) == {"0"} or there == commit:
            return ""
        done = subprocess.run(["git", "merge-base", "--is-ancestor", there, commit], cwd=project.repo,
                              capture_output=True, env={**os.environ, **GIT_ENV})
        if done.returncode == 0:
            return ""
        what = remote_ref.removeprefix("refs/heads/")
        return (f"{remote}'s {what} is at {there[:12]}, which {commit[:12]} does not descend from: on a mirror the "
                f"set-named branch moves only by landing and then wb mirror {remote}, forward, never by a forced push")

    def root_refusals(self, project: Project, lines: list[str], repo: Path | None = None,
                      remote: str | None = None, remote_url: str | None = None) -> list[dict]:
        """The pushed commits that are not on the project's history, when its [modules.ci.projects.<name>] root names
        where that history starts (the new root of a history that replaced an older one): a pushed commit must descend
        from that root and have no other root, so a branch, tag or landing ref cut from the old history (or a merge of
        it) cannot publish the old history again. Read from git alone, whatever the remote and whether or not the
        project is gated, and fail closed: a root this repository does not have refuses every push until the new
        history is fetched, and a root that is not a full 40-hex commit id refuses every push and says so. Empty when
        no root is set, and for a push to a mirror that takes snapshots only (``remote`` and ``remote_url`` say where
        it goes): a snapshot has its own root, and snapshot_rule takes nothing else there. Each refusal names its own
        fix (``own_fix``)."""
        given = project.entry.get("root")
        root = str(given or "").strip().lower()
        if not root:
            return []
        repo = repo or project.repo
        if self.history_free(project.repo, remote, remote_url):
            return []
        where = f"[modules.ci.projects.{project.name}] root"
        if not re.fullmatch(r"[0-9a-f]{40}", root):
            return [{"ref": fields[0], "commit": fields[1], "own_fix": True,
                     "reason": f"{where} is {given!r}, which is not a commit id: it must be the full 40-hex SHA of "
                               f"the first commit of {project.name}'s new history (git rev-list --max-parents=0 "
                               f"{project.remote}/<branch> prints it). Nothing is pushed for {project.name} until it "
                               "is set right"}
                    for fields in map(self.engine().push_line, lines) if fields and set(fields[1]) != {"0"}]
        refused = []
        present = subprocess.run(["git", "cat-file", "-e", f"{root}^{{commit}}"], cwd=repo, capture_output=True,
                                 env={**os.environ, **GIT_ENV}).returncode == 0
        for line in lines:
            fields = self.engine().push_line(line)
            if fields is None or set(fields[1]) == {"0"}:
                continue  # a deletion carries no commit, and the gate refuses a line that cannot be read
            ref, commit = fields[2], fields[1]
            if not present:
                refused.append({"ref": fields[0], "commit": commit, "own_fix": True,
                                "reason": f"{project.name}'s history starts at {root[:12]} ({where}), which this "
                                          f"repository does not have: fetch the new history (git fetch "
                                          f"{project.remote}), then push a branch cut from it"})
                continue
            listed = subprocess.run(["git", "rev-list", "--max-parents=0", commit], cwd=repo, capture_output=True,
                                    text=True, env={**os.environ, **GIT_ENV})
            roots = set(listed.stdout.split())
            if listed.returncode != 0 or roots == {root}:
                if listed.returncode != 0:
                    refused.append({"ref": fields[0], "commit": commit, "own_fix": True,
                                    "reason": f"git cannot read the history of {commit[:12]}, so it is not known to "
                                              f"descend from {project.name}'s root {root[:12]} ({where})"})
                continue
            if root not in roots:
                reason = (f"{ref} is on an old history of {project.name}: it does not descend from {root[:12]}, "
                          f"where {project.name}'s history starts now ({where}), and the old history is never "
                          f"published again. Cut the work again from {project.remote}'s new history (git rebase "
                          "--onto, or cherry-pick its own commits onto a branch from it) and push that")
            else:
                others = ", ".join(sorted(r[:12] for r in roots - {root}))
                reason = (f"{ref} brings history that does not start at {project.name}'s root {root[:12]} ({where}): "
                          f"it also reaches {others}, a merge of an old or unrelated history, which is never "
                          "published. Drop that merge (rebase the branch's own commits onto the new history) and "
                          "push again")
            refused.append({"ref": fields[0], "commit": commit, "own_fix": True, "reason": reason})
        return refused

    def gate(self, project: Project, lines: list[str], remote_url: str | None = None,
             remote: str | None = None) -> dict:
        """The push gate, answered on the host from git and the Store. A commit with a project.toml is taken when the
        Store holds the gate record of its tree (every gate check passed under one set identity), or when its gate
        is empty; for this release a tree with no gate record is still judged by CI's run summaries, with a note. A
        project whose named checks file is in the engine's own format is judged by that file and the trees it pins,
        over the run summaries. A project whose ``gate`` is false is not gated; a commit with no checks file (no
        project.toml) is refused. A refusal whose reason names its
        own fix (a landing, a missing jobs file) carries ``own_fix``: a pass from ``wb check`` would not take it.

        ``remote_url`` is the URL the push goes to. When its host is one of [workspace] private_forges, a working
        branch (any refs/heads/ branch but main and the set-named branch) is not gated there: it is listed in
        ``ungated``. The landing rules still hold for main, the set-named branch, landing refs and tags, and any other
        host, or no URL, is gated as before. ``remote`` is the remote's name, which the landing rules read for a
        mirror (wb mirror). A push to a mirror that takes snapshots only is judged by snapshot_rule alone, whether or
        not the project is gated: what it takes was made from a commit that passed its gate when it landed. Gated or
        not, a line of git's that cannot be read refuses the push, and so does a URL the landing remote shares with
        such a mirror."""
        from wb_core import passes
        actions = self.engine()
        read = [(line, actions.push_line(line)) for line in lines if line.strip()]
        unread = [actions.unread_line(line) for line, fields in read if fields is None]
        shared = self.shared_url(project.repo, remote, remote_url)
        if unread or shared:
            return {"refused": unread + [{"ref": fields[0], "commit": fields[1], "reason": shared, "own_fix": True}
                                         for _, fields in read if fields and shared],
                    "required": [], "gated": project.entry.get("gate") is not False, "notes": [], "ungated": []}
        if mirror := self.history_free(project.repo, remote, remote_url):
            ref = f"refs/heads/{(self.set_line(project.name) or {}).get('branch') or 'main'}"
            pushed = {fields[1] for _, fields in read if fields[2] == ref}
            judged = [(fields, self._mirror_deletion(mirror, fields[2], ref) if set(fields[1]) == {"0"} else
                       self.snapshot_rule(project, fields[1], fields[2], mirror, fields[3], pushed, url=remote_url))
                      for _, fields in read]
            return {"refused": [{"ref": fields[0], "commit": fields[1], "reason": why, "own_fix": True}
                                for fields, why in judged if why],
                    "required": [], "gated": project.entry.get("gate") is not False, "notes": [], "ungated": []}
        if project.entry.get("gate") is False:
            return {"refused": [], "required": [], "gated": False, "notes": [], "ungated": []}
        refused, required, notes, ungated = [], {}, [], []
        forge = self.private_forge(remote_url)
        kept: list[str] = []  # the branches that are not working branches: main and the set-named one
        store = self.store_root()
        with tempfile.TemporaryDirectory(prefix="wb-gate-") as scratch:
            for line, fields in read:
                if set(fields[1]) == {"0"}:
                    continue
                landed = self.landing_rule(project, fields[1], fields[2], remote, fields[3])
                if landed is not None:
                    if landed:
                        refused.append({"ref": fields[0], "commit": fields[1], "reason": landed, "own_fix": True})
                    continue
                if forge and fields[2].startswith("refs/heads/"):
                    if not kept:
                        kept = ["main", self.set_branch(project)[0]]
                    if fields[2].removeprefix("refs/heads/") not in kept:
                        ungated.append(fields[2])
                        continue
                config = self.config_at(project, fields[1], Path(scratch))
                if config is None:
                    refused.append({"ref": fields[0], "commit": fields[1], "own_fix": True,
                                    "reason": f"it has no {self.jobs_name(project)}, so Workbench has no checks to "
                                              "judge it by: merge the CI setup into this branch and push again, or ask "
                                              f"the owner whether {project.name} should be gated"})
                    continue
                required |= dict.fromkeys(config.required())
                if config.path.name == actions.PROJECT_FILE:
                    tree = git(project.repo, "rev-parse", f"{fields[1]}^{{tree}}")
                    if not config.required() or (store is not None and passes.read_gate(store, project.name, tree)):
                        continue
                    notes.append(f"{project.name} tree {tree[:12]} has no gate record in the Store, so it is judged "
                                 "by CI's run summaries for this release (wb check writes the record)")
                refused += actions.gate_check(config, config.names[0], [line])
        if ungated:
            names = ", ".join(ref.removeprefix("refs/heads/") for ref in ungated)
            notes.append(f"{names} of {project.name} goes to the private forge ({forge}), so it was scrubbed but "
                         "not gated; landing still needs a passed gate")
        return {"refused": refused, "required": list(required), "gated": True, "notes": notes, "ungated": ungated}
