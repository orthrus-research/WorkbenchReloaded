"""The forge side of a landing: a Forgejo (or Gitea) pull request whose commits a landing published is marked merged.

A landed commit reaches its set-named branch by a fast-forward push. Forgejo's "Autodetect manual merge" marks merged a
pull request whose head commit the branch now holds, and nothing else: when the commits were rebased before they
landed (wb land refuses a commit that does not descend from its line, so a branch behind it is rebased first), the
forge still holds the old head, which never reaches the branch, and the pull request would stay open. For each
set-named branch a landing moved, ``mark_landed`` therefore looks for the open pull request into that branch whose
head branch is a local branch at the landed commit, and, when its head on the forge is not already on the branch,
marks it merged as that commit (POST .../pulls/{index}/merge with Do "manually-merged" and MergeCommitID, which needs
the repository's "Allow manual merge" setting on). A pull request whose head the branch holds is left to autodetect.

Only a remote over http(s) whose host answers as Forgejo or Gitea (GET /api/v1/version) is asked; any other remote
(a path, ssh, GitHub) is left alone and nothing is said. The credential is the one git pushes with: git credential
fill for the remote's URL, never shown. Nothing here raises: whatever goes wrong is said as a warning that names the
pull request, and the landing stands."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .workspace import GIT_ENV

TIMEOUT = 10  # seconds for each forge request: a slow forge only delays the warning, never the landing
PAGE = 50
MANUAL = "manually-merged"


class ForgeError(Exception):
    pass


def _git(repo: Path, *args: str, input: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, **GIT_ENV, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}
    return subprocess.run(["git", *args], cwd=repo, input=input, capture_output=True, text=True, env=env, timeout=30)


def locate(repo: Path, remote: str) -> dict | None:
    """The forge of ``remote`` in ``repo``: its API root, owner, repository name, and the URL a credential is asked
    for. None for a remote that is not reached over http(s): a path, a file URL or ssh."""
    done = _git(repo, "remote", "get-url", remote)
    if done.returncode != 0:
        return None
    url = urllib.parse.urlsplit(done.stdout.strip())
    if url.scheme not in ("http", "https") or not url.hostname:
        return None
    parts = [part for part in url.path.split("/") if part]
    if len(parts) < 2:
        return None
    owner, name = parts[-2], parts[-1].removesuffix(".git")
    host = url.hostname + (f":{url.port}" if url.port else "")
    prefix = "/".join(parts[:-2])
    root = f"{url.scheme}://{host}" + (f"/{prefix}" if prefix else "")
    return {"api": f"{root}/api/v1", "owner": owner, "repo": name, "scheme": url.scheme, "host": host,
            "path": "/".join(parts), "user": urllib.parse.unquote(url.username or ""),
            "password": urllib.parse.unquote(url.password or "")}


def credential(repo: Path, forge: dict) -> str | None:
    """The Authorization header value git's own credential would give: from the remote's URL when it carries one,
    else from git credential fill (no prompt). None when git has none."""
    user, password = forge.get("user") or "", forge.get("password") or ""
    if not password:
        asked = f"protocol={forge['scheme']}\nhost={forge['host']}\npath={forge['path']}\n" + \
                (f"username={user}\n" if user else "") + "\n"
        try:
            done = _git(repo, "-c", "credential.interactive=false", "credential", "fill", input=asked)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        found = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        user, password = found.get("username") or user, found.get("password") or ""
    if not password:
        return None
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def request(method: str, url: str, auth: str | None, body: dict | None = None):
    """One forge API call: the decoded JSON answer (None for an empty one). A refusal raises ForgeError with the
    status and the forge's own message, never with the request's headers."""
    data = json.dumps(body).encode() if body is not None else None
    sent = urllib.request.Request(url, data=data, method=method)
    sent.add_header("Accept", "application/json")
    if data is not None:
        sent.add_header("Content-Type", "application/json")
    if auth:
        sent.add_header("Authorization", auth)
    try:
        with urllib.request.urlopen(sent, timeout=TIMEOUT) as answer:
            text = answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        try:
            said = json.loads(error.read().decode("utf-8", "replace")).get("message") or ""
        except (ValueError, AttributeError, OSError):
            said = ""
        raise ForgeError(f"HTTP {error.code}" + (f": {str(said)[:200]}" if said else "")) from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise ForgeError(str(getattr(error, "reason", None) or error) or type(error).__name__) from None
    try:
        return json.loads(text) if text.strip() else None
    except ValueError:
        raise ForgeError("the forge's answer is not JSON") from None


def _is_forgejo(forge: dict, auth: str | None) -> bool:
    try:
        answer = request("GET", f"{forge['api']}/version", auth)
    except ForgeError:
        return False
    return isinstance(answer, dict) and bool(answer.get("version"))


def _pulls(forge: dict, auth: str | None, base: str, state: str, pages: int = 20) -> list[dict]:
    """The pull requests into ``base`` in ``state`` (open, or closed: newest first, ``pages`` pages at most)."""
    pulls = []
    for page in range(1, pages + 1):
        query = urllib.parse.urlencode({"state": state, "base": base, "sort": "recentupdate", "limit": PAGE,
                                        "page": page})
        found = request("GET", f"{forge['api']}/repos/{forge['owner']}/{forge['repo']}/pulls?{query}", auth) or []
        pulls += [pull for pull in found if ((pull.get("base") or {}).get("ref") or base) == base]
        if len(found) < PAGE:
            break
    return pulls


def _branches_at(repo: Path, commit: str, base: str) -> set[str]:
    done = _git(repo, "for-each-ref", "--points-at", commit, "--format=%(refname:short)", "refs/heads")
    return {line.strip() for line in done.stdout.splitlines() if line.strip()} - {base}


def _holds(repo: Path, commit: str, head: str) -> bool:
    """Whether the landed commit holds the pull request's head, so the branch now holds it and autodetect marks it."""
    return bool(head) and (head == commit or _git(repo, "merge-base", "--is-ancestor", head, commit).returncode == 0)


def can_push(repo: Path, remote: str, branch: str, auth: str | None = None) -> bool | None:
    """Whether the forge lets the credential (``auth``, else the one git pushes with) push ``branch`` of ``remote``:
    Forgejo's user_can_push for the branch, which its branch protection decides. None when it cannot say: a remote
    that is not a Forgejo over http(s), a branch it does not have yet, or a forge that does not answer. Never
    raises."""
    try:
        forge = locate(repo, remote)
        if forge is None:
            return None
        auth = auth or credential(repo, forge)
        if not _is_forgejo(forge, auth):
            return None
        found = request("GET", f"{forge['api']}/repos/{forge['owner']}/{forge['repo']}/branches/"
                               f"{urllib.parse.quote(branch, safe='')}", auth) or {}
        value = found.get("user_can_push")
        return value if isinstance(value, bool) else None
    except Exception:  # the push itself still answers
        return None


def mark_landed(repo: Path, remote: str, base: str, commit: str, say, auth: str | None = None) -> dict:
    """Marks merged, as ``commit``, the open pull request into ``base`` on ``remote`` whose head branch is a local
    branch at ``commit``, once ``base`` holds ``commit``. ``auth`` is the Authorization header to use (a landing
    credential); without one, the credential git pushes with. Answers what was done, for the caller and for tests:
    {"state": "skipped" | "none" | "several" | "autodetect" | "marked" | "failed", "pull": index or None}. Never
    raises."""
    pull = None
    try:
        forge = locate(repo, remote)
        if forge is None:
            return {"state": "skipped", "pull": None}
        branches = _branches_at(repo, commit, base)
        if not branches:  # landed from no branch of its own (or from the set-named branch itself): no pull request
            return {"state": "skipped", "pull": None}
        auth = auth or credential(repo, forge)
        if not _is_forgejo(forge, auth):
            return {"state": "skipped", "pull": None}
        where = f"{forge['owner']}/{forge['repo']}"
        def mine(pulls):
            return [p for p in pulls if (p.get("head") or {}).get("ref") in branches]
        found = mine(_pulls(forge, auth, base, "open"))
        if not found:
            merged = [p for p in mine(_pulls(forge, auth, base, "closed", pages=1)) if p.get("merged")
                      and _holds(repo, commit, str((p.get("head") or {}).get("sha") or ""))]
            if merged:  # autodetect was quicker: the branch's push marked it already
                say(f"pull request {where}#{merged[0].get('number')} is merged")
                return {"state": "autodetect", "pull": merged[0].get("number")}
            say(f"warning: no open pull request into {base} on {where} from {', '.join(sorted(branches))}, so none "
                "was marked merged")
            return {"state": "none", "pull": None}
        if len(found) > 1:
            say(f"warning: {where} has several open pull requests into {base} from "
                f"{', '.join(sorted(branches))} ({', '.join('#' + str(p.get('number')) for p in found)}), so none "
                f"was marked merged: mark the one {commit[:12]} landed by hand")
            return {"state": "several", "pull": None}
        pull = found[0]
        number, head = pull.get("number"), str((pull.get("head") or {}).get("sha") or "")
        if _holds(repo, commit, head):
            say(f"pull request {where}#{number}: {base} now holds its head, which the forge marks merged when "
                "Autodetect manual merge is on")
            return {"state": "autodetect", "pull": number}
        address = f"{forge['api']}/repos/{forge['owner']}/{forge['repo']}/pulls/{number}"
        try:
            request("POST", f"{address}/merge", auth, {"Do": MANUAL, "MergeCommitID": commit})
        except ForgeError as error:
            try:  # autodetect, or another hand, may have marked it in the meantime
                if (request("GET", address, auth) or {}).get("merged"):
                    say(f"pull request {where}#{number} is merged")
                    return {"state": "marked", "pull": number}
            except ForgeError:
                pass
            hint = (" (the repository's \"Allow manual merge\" setting must be on)" if "405" in str(error) else "")
            say(f"warning: pull request {where}#{number} could not be marked merged as {commit[:12]}: {error}{hint}; "
                "the landing stands, so mark it merged by hand")
            return {"state": "failed", "pull": number}
        say(f"pull request {where}#{number} marked merged as {commit[:12]} (its head {head[:12]} was rebased)")
        return {"state": "marked", "pull": number}
    except Exception as error:  # the landing stands whatever happens here
        which = f"pull request #{pull.get('number')}" if isinstance(pull, dict) else "its pull request"
        say(f"warning: {which} for {commit[:12]} could not be marked merged ({type(error).__name__}: {error}); "
            "the landing stands")
        return {"state": "failed", "pull": pull.get("number") if isinstance(pull, dict) else None}
