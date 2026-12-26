"""The Workbench client: submit a command, get a promise (a job), wait for its envelope.

    import wb
    job = wb.run("frames.compare", reference="ref/", candidate="cand/", profile="near")
    result = job.result()          # waits; raises wb.ApprovalRequired for a command that spends

Standard library only. The endpoint and token come from WB_URL and WB_TOKEN (or WB_TOKEN_FILE), else
from the run folder ``wb up`` writes: ``~/.config/wb/run/endpoint.json`` and ``~/.config/wb/run/token``.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import config as wbconfig

SCHEMA = "wb/result/v1"
TERMINAL = {"settled", "cancelled", "interrupted"}
OUTCOME_CODES = {"ok": 0, "finding": 1, "usage": 2, "environment": 3}
EXIT_NOT_SETTLED, EXIT_PENDING, EXIT_AWAITING_APPROVAL = 4, 5, 6


class WbError(Exception):
    """The API refused a request or could not be reached."""

    def __init__(self, message: str, status: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status, self.body = status, body or {}


class ApprovalRequired(Exception):
    """A command that spends money is waiting for an explicit yes on one quote.

    ``prompt`` is a ready-made question with options, for a person or a program to show the user.
    Approve with ``job.approve(quote_id)`` (or ``wb approve JOB --quote Q``) only after that yes.
    """

    def __init__(self, job: "Job", envelope: "Envelope"):
        approval = envelope.get("approval") or {}
        self.job, self.envelope = job, envelope
        self.quote = approval.get("quote") or {}
        self.prompt = approval.get("prompt") or {}
        super().__init__(self.prompt.get("question") or f"job {job.id} is awaiting approval")


ALIKE_FETCH = 20  # how many jobs are asked for per row wanted, when rows of like jobs are folded


def idle(envelope: dict) -> bool:
    """A round that found nothing to do: settled ok with ``data.idle`` true, as a schedule's poller says when it asked
    and there was no work (a runner whose gate had no run for it)."""
    return (envelope.get("state") == "settled" and envelope.get("outcome") == "ok"
            and (envelope.get("data") or {}).get("idle") is True)


def quiet(listed: list) -> tuple[list, int]:
    """The jobs a person reads by default: every one but the idle rounds, and how many of those were left out."""
    kept = [envelope for envelope in listed if not idle(envelope)]
    return kept, len(listed) - len(kept)


def idle_note(count: int, switch: str) -> str:
    """The line under a job list that left idle rounds out."""
    return f"{count} idle round(s) not shown (a schedule that found nothing to do); {switch} shows them" if count else ""


def folded(listed: list) -> list[tuple[dict, int, str]]:
    """A job list, newest first, as rows: a run of settled jobs next to each other that have one command, outcome,
    summary and caller is one row, (the newest of them, how many, when the oldest was submitted). A schedule's
    rounds (a runner that asks its gate every two minutes) otherwise fill the list and bury what a person ran."""
    rows: list[list] = []
    for envelope in listed:
        key = tuple(envelope.get(name) for name in ("command", "state", "outcome", "summary", "caller"))
        if rows and envelope.get("state") == "settled" and rows[-1][3] == key:
            rows[-1][1] += 1
            rows[-1][2] = envelope
        else:
            rows.append([envelope, 1, envelope, key])
    return [(newest, count, str((oldest.get("timings") or {}).get("submitted") or "")[:16].replace("T", " "))
            for newest, count, oldest, _ in rows]


def _span(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, rest = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{rest:02d}s"
    return f"{minutes // 60}h{minutes % 60:02d}m"


def timed(envelope: dict, now: float | None = None) -> tuple[str, str]:
    """When a job was submitted, as its age (``40s``, ``12m``, ``3h``, ``2d``), and how long it ran: from its start
    to its end, or until now while it runs. Either is empty where the envelope does not say."""
    import datetime

    def stamp(name: str) -> float | None:
        try:
            text = str((envelope.get("timings") or {}).get(name) or "")
            return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() if text else None
        except ValueError:
            return None
    now = time.time() if now is None else now
    submitted, started, settled = stamp("submitted"), stamp("started"), stamp("settled")
    age = ""
    if submitted is not None:
        seconds = max(now - submitted, 0)
        age = next(f"{int(seconds // size)}{unit}" for size, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s"))
                   if seconds >= size or unit == "s")
    ended = settled if settled is not None else (now if envelope.get("state") == "running" else None)
    took = _span(max(ended - started, 0)) if started is not None and ended is not None else ""
    return age, took


def alike(count: int, since: str) -> str:
    """What a folded row says after its summary: how many jobs it stands for, and since when."""
    return f"  [{count} alike{f', since {since}Z' if since else ''}]" if count > 1 else ""


class Envelope(dict):
    """A ``wb/result/v1`` envelope. Keys read as attributes: ``env.outcome``, ``env.data``."""

    def __getattr__(self, name):
        try:
            value = self[name]
        except KeyError:
            raise AttributeError(name) from None
        return _wrap(value)

    @property
    def ok(self) -> bool:
        return self.get("outcome") == "ok"

    @property
    def settled(self) -> bool:
        return self.get("state") == "settled"

    @property
    def exit_code(self) -> int:
        state = self.get("state")
        if state == "settled":
            return int(self.get("code", 3))
        if state in ("cancelled", "interrupted"):
            return EXIT_NOT_SETTLED
        if state == "awaiting_approval":
            return EXIT_AWAITING_APPROVAL
        return EXIT_PENDING


class _Attr(dict):
    def __getattr__(self, name):
        try:
            return _wrap(self[name])
        except KeyError:
            raise AttributeError(name) from None


def _wrap(value):
    if isinstance(value, dict) and not isinstance(value, _Attr):
        return _Attr(value)
    return value


@dataclass
class Endpoint:
    url: str
    token: str | None


def run_folder() -> Path:
    try:
        return wbconfig.run_folder()
    except Exception:  # noqa: BLE001 - a config that does not load (any way) leaves the default; the client still runs
        return wbconfig.default_folder() / "run"


def discover() -> Endpoint:
    url = os.environ.get("WB_URL")
    token = os.environ.get("WB_TOKEN")
    token_file = os.environ.get("WB_TOKEN_FILE")
    folder = run_folder()
    if not url:
        endpoint = folder / "endpoint.json"
        if endpoint.is_file():
            url = json.loads(endpoint.read_text(encoding="utf-8")).get("url")
    if not token:
        path = Path(token_file) if token_file else folder / "token"
        if path.is_file():
            token = path.read_text(encoding="ascii").strip()
    return Endpoint(url=url or "http://127.0.0.1:7377", token=token)


class Client:
    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 90):
        found = discover() if url is None or token is None else None
        self.url = (url or found.url).rstrip("/")
        self.token = token if token is not None else found.token
        self.timeout = timeout
        self.path_style = "posix"

    # -- transport -------------------------------------------------------------------------------
    def request(self, method: str, path: str, body=None, headers: dict | None = None,
                timeout: float | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", "Bearer " + self.token)
        if os.environ.get("WB_VIA") == "mcp":
            request.add_header("X-Wb-Via", "mcp")  # the MCP server or a verb it runs: a refusal says it its way
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            try:
                raw = error.read()
            finally:
                error.close()  # a refusal read is done with: unclosed, it warns when collected (a 404 is routine)
            try:
                payload = json.loads(raw or b"{}")
            except ValueError:
                payload = {"error": raw.decode("utf-8", "replace")}
            raise WbError(payload.get("error") or f"HTTP {error.code}", error.code, payload) from None
        except (urllib.error.URLError, ConnectionError, TimeoutError) as error:
            raise WbError(f"Workbench is not reachable at {self.url}: {error}") from None
        return json.loads(raw or b"{}")

    # -- API -------------------------------------------------------------------------------------
    def health(self) -> dict:
        return self.request("GET", "/v1/health")

    def commands(self, all: bool = False) -> list[dict]:  # noqa: A002 - the listing's own word (wb ls --all)
        """The commands a listing shows; ``all`` adds the unlisted ones (plumbing, still runnable by name)."""
        return self.request("GET", "/v1/commands" + ("?all=1" if all else ""))["commands"]

    def command(self, name: str) -> dict:
        return self.request("GET", "/v1/commands/" + urllib.parse.quote(name))

    def submit(self, command: str, params: dict | None = None, *, out: str | None = None,
               fresh: bool = False, idempotency_key: str | None = None, locks: list[str] | None = None,
               verb: str | None = None) -> "Job":
        """Submits a job. ``locks`` names locks the job takes beside its command's own, all or none; ``verb`` names
        the wb verb that submits it (X-Wb-Verb), which a command internal to that verb needs."""
        body = {"command": command, "params": params or {}, "fresh": fresh, "path_style": self.path_style}
        if out:
            body["out"] = str(out)
        if locks:
            body["locks"] = list(locks)
        key = idempotency_key or uuid.uuid4().hex
        headers = {"Idempotency-Key": key}
        if os.environ.get("WB_JOB"):  # submitted from inside a job: the scheduler must not make it wait on us
            headers["X-Wb-Parent"] = os.environ["WB_JOB"]
        label = caller()
        if label:
            headers["X-Wb-Caller"] = label  # who submitted it, as the caller names itself
        if verb:
            headers["X-Wb-Verb"] = verb
        if not os.environ.get("WB_JOB") and not os.environ.get("WB_DEV"):
            commit = _cli_commit()
            if commit:
                headers["X-Wb-Commit"] = commit  # the daemon refuses a CLI on other code than its own
        envelope = Envelope(self.request("POST", "/v1/jobs", body, headers))
        return Job(self, envelope["job"], envelope)

    def call_inline(self, job_id: str, command: str, params: dict | None = None, timeout: float = 600) -> dict:
        """Runs an inline command for the running job ``job_id`` in that job's reservation, and returns
        {command, outcome, summary, data}. Only commands marked inline in their manifest can be called this way."""
        return self.request("POST", f"/v1/jobs/{job_id}/call", {"command": command, "params": params or {}},
                            timeout=timeout)

    def job(self, job_id: str) -> "Job":
        return Job(self, job_id, None)

    # Activities: host-side work that is no job (a verb's keeper v_..., a play p_...), known by its heartbeat. The
    # daemon's token changes at every wb up, so a client that beats for long makes a fresh Client per beat.
    def open_activity(self, activity_id: str, **fields) -> dict:
        return self.request("POST", "/v1/activities", dict(fields, id=activity_id))

    def beat_activity(self, activity_id: str, **fields) -> dict:
        return self.request("POST", f"/v1/activities/{activity_id}/beat", fields)

    def end_activity(self, activity_id: str, **fields) -> dict:
        return self.request("POST", f"/v1/activities/{activity_id}/end", fields)

    def activity(self, activity_id: str) -> dict:
        return self.request("GET", f"/v1/activities/{activity_id}")

    def activities(self, **filters) -> list[dict]:
        query = urllib.parse.urlencode({k: v for k, v in filters.items() if v})
        return self.request("GET", "/v1/activities" + (f"?{query}" if query else ""))["activities"]

    def jobs(self, **filters) -> list[Envelope]:
        query = urllib.parse.urlencode({k: v for k, v in filters.items() if v})
        return [Envelope(e) for e in self.request("GET", "/v1/jobs" + (f"?{query}" if query else ""))["jobs"]]

    def shim_used(self, name: str, instead: str = "") -> bool:
        """Counts one use of an old name this client served (an old verb or flag), against this caller, for wb doctor
        --migration. Never fails the use it counts: False when the daemon did not take it."""
        label = caller()
        try:
            self.request("POST", "/v1/shims", {"name": name, **({"instead": instead} if instead else {})},
                         {"X-Wb-Caller": label} if label else None, timeout=3)
        except (WbError, OSError, ValueError):
            return False
        return True

    def shim_uses(self, days: int = 30) -> list[dict]:
        """The old names used in the last ``days`` days: {name, uses, last_by, last_day, instead}."""
        return self.request("GET", f"/v1/shims?days={int(days)}")["uses"]

    def config(self, origin: bool = False) -> dict:
        return self.request("GET", "/v1/config" + ("?origin=1" if origin else ""))

    def reload_config(self) -> dict:
        """Has the daemon re-read its config folders (module config, schedules, budget); see Workbench.reload_config."""
        return self.request("POST", "/v1/config/reload", {})

    def schema(self) -> dict:
        return self.request("GET", "/v1/schema")

    def events(self, job_id: str, after: int = 0):
        """Yields stored and live events of a job until it reaches a terminal state."""
        request = urllib.request.Request(f"{self.url}/v1/jobs/{job_id}/events")
        request.add_header("Accept", "text/event-stream")
        if self.token:
            request.add_header("Authorization", "Bearer " + self.token)
        if after:
            request.add_header("Last-Event-ID", str(after))
        with urllib.request.urlopen(request, timeout=3600) as stream:
            event = {}
            for raw in stream:
                line = raw.decode("utf-8").rstrip("\n")
                if not line:
                    if event.get("data") is not None:
                        yield {"id": int(event.get("id", 0)), "kind": event.get("event", "message"),
                               "data": json.loads(event["data"])}
                    event = {}
                    continue
                if line.startswith(":"):
                    continue
                key, _, value = line.partition(":")
                event[key] = value[1:] if value.startswith(" ") else value

    def logs(self, module: str | None = None, job: str | None = None, limit: int = 200) -> list[dict]:
        query = urllib.parse.urlencode({k: v for k, v in {"module": module, "job": job, "limit": limit}.items() if v})
        return self.request("GET", "/v1/logs?" + query)["lines"]


class Job:
    """A promise of one result. ``result()`` waits for it and returns the settled envelope."""

    def __init__(self, client: Client, job_id: str, envelope: dict | None):
        self.client, self.id = client, job_id
        self.envelope = Envelope(envelope) if envelope else None

    def __repr__(self):
        state = self.envelope.get("state") if self.envelope else "?"
        return f"<wb.Job {self.id} {state}>"

    def refresh(self, wait: float = 0) -> Envelope:
        query = f"?wait={int(wait)}" if wait else ""
        self.envelope = Envelope(self.client.request("GET", f"/v1/jobs/{self.id}{query}",
                                                     timeout=max(self.client.timeout, wait + 30)))
        return self.envelope

    def wait(self, timeout: float | None = None, *, stop_at_approval: bool = True) -> Envelope:
        deadline = None if timeout is None else time.monotonic() + timeout
        envelope = self.envelope or self.refresh()
        while envelope.get("state") not in TERMINAL:
            if stop_at_approval and envelope.get("state") == "awaiting_approval":
                return envelope
            remaining = 60 if deadline is None else min(60, deadline - time.monotonic())
            if remaining <= 0:
                return envelope
            envelope = self.refresh(wait=max(1, remaining))
        return envelope

    def result(self, timeout: float | None = None) -> Envelope:
        envelope = self.wait(timeout)
        if envelope.get("state") == "awaiting_approval":
            raise ApprovalRequired(self, envelope)
        return envelope

    def approve(self, quote: str, via: str = "direct") -> Envelope:
        self.envelope = Envelope(self.client.request("POST", f"/v1/jobs/{self.id}/approve",
                                                     {"quote": quote, "via": via}))
        return self.envelope

    def cancel(self) -> Envelope:
        self.envelope = Envelope(self.client.request("POST", f"/v1/jobs/{self.id}/cancel", {}))
        return self.envelope

    def events(self):
        return self.client.events(self.id)


def caller() -> str | None:
    """Who submits, as jobs are labelled and ``--mine`` filters: WB_CALLER when it is set, else the worktree the
    process stands in (``<its parent folder>/<its folder>``, as a Work names a member), else the folder itself. A job
    submitted from inside a job has none of its own: its parent says whose it is."""
    named = os.environ.get("WB_CALLER")
    if named or os.environ.get("WB_JOB"):
        return _ascii(named) if named else None
    try:
        here = Path.cwd()
    except OSError:
        return None
    top = next((folder for folder in (here, *here.parents) if (folder / ".git").exists()), here)
    parts = [part for part in (top.parent.name, top.name) if part]
    return _ascii("/".join(parts)[-80:]) or None


def _ascii(label: str) -> str:
    """A label as a header carries it: any character outside ASCII written as its escape (Ł as \\u0141)."""
    return label.encode("ascii", "backslashreplace").decode("ascii")


_COMMIT: list = []
_COMMIT_SOURCE: list = []  # what names the caller's code: the wb CLI gives one (identify_as); a program, none


def identify_as(source) -> None:
    """Sends ``source()``'s answer, once per process, as the commit of the code this caller runs (X-Wb-Commit), so
    the daemon refuses a CLI on other code. The wb CLI calls it with its checkout's commit (wb.cli); a program that
    only uses this client names no commit, and this module needs nothing but the standard library."""
    _COMMIT_SOURCE[:] = [source]
    _COMMIT.clear()


def _cli_commit() -> str | None:
    """The commit identify_as named (None when nothing did, or it has no answer), once per process."""
    if not _COMMIT:
        try:
            _COMMIT.append(_COMMIT_SOURCE[0]() if _COMMIT_SOURCE else None)
        except Exception:  # noqa: BLE001 - no identity, no handshake
            _COMMIT.append(None)
    return _COMMIT[0]


_default: Client | None = None


def connect(url: str | None = None, token: str | None = None) -> Client:
    global _default
    _default = Client(url, token)
    return _default


def _client() -> Client:
    return _default or connect()


def run(command: str, *, out: str | None = None, fresh: bool = False, **params) -> Job:
    """Submit ``command`` with keyword parameters; returns the job (a promise)."""
    return _client().submit(command, params, out=out, fresh=fresh)
