"""The ``/v1`` HTTP API (spec 7): JSON on localhost, a bearer token, a Host header check, no CORS.

Standard library only (``http.server``, threaded). Long-poll with ``?wait=N``; events as server-sent
events, or as JSON batches with ``?format=json&after=N&wait=N`` for clients that cannot stream.
"""

from __future__ import annotations

import hmac
import sys
import json
import re
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, types
from .service import TERMINAL, BadRequest, Conflict, NotFound, Workbench

SHIM_NAME = re.compile(r"[ -~]{1,120}")  # an old name a client counts: printable ASCII

_ROUTES = []


def route(method: str, pattern: str):
    compiled = re.compile("^" + pattern + "$")

    def register(function):
        _ROUTES.append((method, compiled, function))
        return function
    return register


class ApiError(Exception):
    def __init__(self, status: int, message: str, body: dict | None = None):
        super().__init__(message)
        self.status, self.body = status, body or {}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, workbench: Workbench, token: str | None, *, host_check: bool = True,
                 extra_hosts: set[str] | None = None, max_wait: float = 60):
        self.workbench, self.token, self.host_check = workbench, token, host_check
        self.max_wait = max_wait
        super().__init__(address, Handler)
        port = self.server_address[1]
        self.allowed_hosts = set()  # replaced below; set first so handle_error can run early
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"} | (extra_hosts or set())

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.workbench.db.release()  # this thread ends with the connection it served


def _handle_error(self, request, client_address):
    """A client closing a kept-alive connection is normal (Java's and Node's clients do); anything else is logged."""
    kind = sys.exc_info()[0]
    if kind and issubclass(kind, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
        return
    self.workbench.hub.error(f"connection from {client_address[0]} failed: {sys.exc_info()[1]!r}")


Server.handle_error = _handle_error


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    server_version = f"wb/{__version__}"

    def log_message(self, fmt, *args):  # routed to the hub instead of stderr
        self.server.workbench.hub.debug(f"{self.address_string()} {fmt % args}", module="core")

    # -- plumbing --------------------------------------------------------------------------------
    def _send(self, status: int, body: dict | None = None, headers: dict | None = None):
        payload = json.dumps(body if body is not None else {}, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 4 * 1024 * 1024:
            raise ApiError(413, "request body too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            body = json.loads(raw)
        except ValueError:
            raise ApiError(400, "request body is not JSON") from None
        if not isinstance(body, dict):
            raise ApiError(400, "request body must be a JSON object")
        return body

    def _authorise(self):
        if self.server.host_check:
            host = (self.headers.get("Host") or "").lower()
            if host not in self.server.allowed_hosts:
                raise ApiError(421, f"Host {host!r} is not served here (local only)")
        if self.headers.get("Origin"):
            raise ApiError(403, "browser requests are refused")
        self.job = None  # the job whose token the request carries; None: the person's
        if self.server.token:
            given = self.headers.get("Authorization", "")
            expected = "Bearer " + self.server.token
            if not hmac.compare_digest(given.encode(), expected.encode()):
                token_job = getattr(self.server.workbench, "token_job", None)
                self.job = token_job(given[7:]) if token_job and given.startswith("Bearer ") else None
                if self.job is None:
                    raise ApiError(401, "missing or wrong bearer token (see ~/.config/wb/run/token)")

    def _dispatch(self, method: str):
        parsed = urllib.parse.urlsplit(self.path)
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        try:
            self._authorise()
            for verb, pattern, function in _ROUTES:
                match = pattern.match(parsed.path)
                if match and verb == method:
                    return function(self, query, *match.groups())
            raise ApiError(404, f"no route {method} {parsed.path}")
        except ApiError as error:
            self._send(error.status, dict(error.body, error=str(error)))
        except NotFound as error:
            self._send(404, {"error": str(error)})
        except Conflict as error:
            self._send(409, {"error": str(error), "envelope": error.envelope})
        except BadRequest as error:
            self._send(400, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:  # noqa: BLE001
            self.server.workbench.hub.error(f"API error on {method} {parsed.path}: {error!r}")
            try:
                self._send(500, {"error": f"internal error: {type(error).__name__}"})
            except OSError:
                pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_OPTIONS(self):
        self._send(405, {"error": "no CORS here"})


def _wait(server: Server, query: dict) -> float:
    try:
        return min(float(query.get("wait", 0)), server.max_wait)
    except ValueError:
        raise ApiError(400, "wait must be a number of seconds") from None


# -- routes --------------------------------------------------------------------------------------
@route("GET", r"/v1/health")
def health(h: Handler, query):
    wb = h.server.workbench
    host = None
    if wb.host is not None:
        try:
            host = wb.host.health()
        except Exception as error:  # noqa: BLE001
            host = {"error": str(error)}
    active = sum(1 for e in wb.registry.values() if e.activation.active)
    activities = wb.db.one("SELECT COUNT(*) AS n FROM activity WHERE state = 'running'")["n"]
    h._send(200, {"ok": True, "version": __version__, "commit": wb.commit, "draining": wb.draining,
                  "image": wb.image_digest, "install": wb.install_id, "uptime_s": round(time.time() - wb.started),
                  "modules": sorted(wb.modules), "commands": {"active": active, "total": len(wb.registry)},
                  "running": len(wb.running), "activities": activities, "stalled": wb.stalled,
                  "hooks_failed": {m: h for m, h in wb.hooks.items() if h.get("outcome") != "ok"}, "host": host,
                  "config_warnings": list(getattr(wb.settings, "warnings", []))})


@route("GET", r"/v1/commands")
def commands(h: Handler, query):
    """The commands a listing shows; ``?all=1`` adds the unlisted ones (plumbing, still runnable)."""
    items = h.server.workbench.describe_commands(all=_flag(query.get("all")))
    if query.get("module"):  # the owning module, or the prefix a command is filed under (store for store.verify)
        items = [c for c in items if query["module"] in (c["module"], c["name"].partition(".")[0])]
    h._send(200, {"commands": items})


@route("GET", r"/v1/commands/([\w.\-]+)")
def command(h: Handler, query, name):
    wb = h.server.workbench
    entry = wb.entry(name, via="mcp" if _from_mcp(h) else None)
    item = entry.command.describe()
    item["active"] = entry.activation.active
    item["reasons"] = [r.as_dict() for r in entry.activation.reasons]
    item["warnings"] = [r.as_dict() for r in entry.activation.warnings]
    h._send(200, item)


@route("POST", r"/v1/jobs")
def submit(h: Handler, query):
    body = h._body()
    if not body.get("command"):
        raise ApiError(400, "command is required")
    unknown = set(body) - {"command", "params", "out", "fresh", "path_style", "locks"}
    if unknown:
        raise ApiError(400, f"unknown fields {sorted(unknown)}")
    _same_code(h)
    envelope = h.server.workbench.submit(body["command"], body.get("params") or {}, out=body.get("out"),
                                         fresh=bool(body.get("fresh")),
                                         path_style=body.get("path_style", "posix"),
                                         idempotency_key=h.headers.get("Idempotency-Key"),
                                         parent=h.headers.get("X-Wb-Parent"), caller=h.headers.get("X-Wb-Caller"),
                                         locks=body.get("locks"), verb=h.headers.get("X-Wb-Verb"),
                                         via="mcp" if _from_mcp(h) else None)
    h._send(202, envelope, {"Location": f"/v1/jobs/{envelope['job']}"})


@route("GET", r"/v1/jobs")
def jobs(h: Handler, query):
    h._send(200, {"jobs": h.server.workbench.list_jobs(query.get("state"), query.get("command"),
                                                       query.get("since"), int(query.get("limit", 100)),
                                                       query.get("caller"))})


@route("GET", r"/v1/jobs/(j_\w+)")
def job(h: Handler, query, job_id):
    wait = _wait(h.server, query)
    wb = h.server.workbench
    h._send(200, wb.wait(job_id, wait) if wait else wb.envelope(job_id))


@route("POST", r"/v1/jobs/(j_\w+)/approve")
def approve(h: Handler, query, job_id):
    if h.job is not None:
        raise ApiError(403, f"{h.job} carries a job's token, and a job never approves a quote: the person approves "
                            f"with their own (wb approve {job_id} --quote <id>)")
    body = h._body()
    if not body.get("quote"):
        raise ApiError(400, "quote is required: approve one exact quote")
    h._send(200, h.server.workbench.approve(job_id, body["quote"], body.get("via", "direct")))


@route("POST", r"/v1/activities")
def activity_open(h: Handler, query):
    """Registers host-side work that is no job (a verb's keeper v_..., a play p_...) under the id its client made."""
    activity = h.server.workbench.open_activity(h._body())
    h._send(201, activity, {"Location": f"/v1/activities/{activity['id']}"})


@route("GET", r"/v1/activities")
def activity_list(h: Handler, query):
    try:
        limit = int(query.get("limit", 100))
    except ValueError:
        raise ApiError(400, "limit must be a number") from None
    h._send(200, {"activities": h.server.workbench.list_activities(query.get("state"), query.get("kind"),
                                                                   query.get("caller"), limit)})


@route("GET", r"/v1/activities/([vp]_\w+)")
def activity_show(h: Handler, query, activity):
    h._send(200, h.server.workbench.activity(activity))


@route("POST", r"/v1/activities/([vp]_\w+)/beat")
def activity_beat(h: Handler, query, activity):
    h._send(200, h.server.workbench.beat_activity(activity, h._body()))


@route("POST", r"/v1/activities/([vp]_\w+)/end")
def activity_end(h: Handler, query, activity):
    h._send(200, h.server.workbench.end_activity(activity, h._body()))


@route("POST", r"/v1/shims")
def shim_used(h: Handler, query):
    """Counts one use of an old name a client served (an old verb or flag: wb show, wb land --hold), by the caller
    (X-Wb-Caller); the daemon counts the command names it serves itself."""
    body = h._body()
    name, instead = body.get("name"), body.get("instead")
    if not isinstance(name, str) or not SHIM_NAME.fullmatch(name):
        raise ApiError(400, "name is the old name used, in printable ASCII, at most 120 characters")
    if instead is not None and not isinstance(instead, str):
        raise ApiError(400, "instead is what replaces the name, as text")
    h.server.workbench.note_shim(name, h.headers.get("X-Wb-Caller"), instead)
    h._send(200, {"counted": name})


@route("GET", r"/v1/shims")
def shim_uses(h: Handler, query):
    """The old names used in the last ``days`` days (default 30), each with its count, last caller and day."""
    try:
        days = int(query.get("days", 30))
    except ValueError:
        raise ApiError(400, "days must be a number") from None
    h._send(200, {"days": days, "uses": h.server.workbench.shim_uses(max(1, min(days, 366)))})


@route("POST", r"/v1/drain")
def drain(h: Handler, query):
    """A deploy's drain: with on, no new root job starts (a running job's descendants still do); returns what runs."""
    body = h._body()
    wb = h.server.workbench
    with wb.cond:
        wb.draining = bool(body.get("on", True))
        running = sorted(wb.running)
        wb.cond.notify_all()
    h._send(200, {"draining": wb.draining, "running": running})


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _same_code(h: Handler):
    """The version handshake: a CLI on other Workbench code than the daemon is refused, naming both and the fix. A
    job's own calls (X-Wb-Parent) and a CLI that sends no commit (an image, WB_DEV) pass. The fix depends on who
    asks: a terminal's CLI is cured by a deploy, while an MCP server (X-Wb-Via: mcp, or a caller named mcp) is a
    client left on the release it started from, cured by starting it again from the release in service."""
    from .identity import short
    wb = h.server.workbench
    theirs = h.headers.get("X-Wb-Commit")
    if not theirs or not wb.commit or theirs == wb.commit or h.headers.get("X-Wb-Parent"):
        return
    detail = f"this CLI runs Workbench {short(theirs)} and the daemon {short(wb.commit)}"
    if _from_mcp(h):
        raise ApiError(409, f"{detail}: the release changed; reconnect the wb MCP server",
                       {"reasons": [{"kind": "version", "name": "workbench", "detail": detail,
                                     "fix": "the release changed; reconnect the wb MCP server"}]})
    raise ApiError(409, f"{detail}: run wb deploy to bring them together, or wb dev <verb> (WB_DEV=1) to use this "
                        "working tree on purpose",
                   {"reasons": [{"kind": "version", "name": "workbench", "detail": detail,
                                 "fix": "wb deploy (or wb dev, WB_DEV=1, for a working tree on purpose)"}]})


def _from_mcp(h: Handler) -> bool:
    """Whether the request comes from the MCP server or a verb it runs: it says so (X-Wb-Via), or its caller is
    the server's own label (mcp, mcp:<client>), as servers that predate X-Wb-Via name themselves."""
    if (h.headers.get("X-Wb-Via") or "").strip().lower() == "mcp":
        return True
    caller = h.headers.get("X-Wb-Caller") or ""
    return caller == "mcp" or caller.startswith("mcp:")


@route("POST", r"/v1/jobs/(j_\w+)/call")
def call_inline(h: Handler, query, job_id):
    body = h._body()
    if not body.get("command"):
        raise ApiError(400, "command is required")
    unknown = set(body) - {"command", "params"}
    if unknown:
        raise ApiError(400, f"unknown fields {sorted(unknown)}")
    h._send(200, h.server.workbench.call_inline(job_id, body["command"], body.get("params") or {}))


@route("POST", r"/v1/jobs/(j_\w+)/cancel")
def cancel(h: Handler, query, job_id):
    h._send(200, h.server.workbench.cancel(job_id))


@route("GET", r"/v1/jobs/(j_\w+)/events")
def events(h: Handler, query, job_id):
    wb = h.server.workbench
    wb.envelope(job_id)  # 404 for an unknown job
    after = int(query.get("after") or h.headers.get("Last-Event-ID") or 0)
    if query.get("format") == "json":
        wait = _wait(h.server, query)
        batch = wb.wait_events(job_id, after, wait) if wait else wb.events(job_id, after)
        state = wb.envelope(job_id)["state"]
        h._send(200, {"events": batch, "state": state, "finished": state in TERMINAL})
        return
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Connection", "close")
    h.end_headers()
    h.close_connection = True
    last_beat = time.monotonic()
    while True:
        batch = wb.wait_events(job_id, after, 15)
        for event in batch:
            after = event["id"]
            payload = json.dumps(dict(event["data"], ts=event["ts"]), default=str)
            h.wfile.write(f"id: {event['id']}\nevent: {event['kind']}\ndata: {payload}\n\n".encode())
        if not batch and time.monotonic() - last_beat > 14:
            h.wfile.write(b": keep-alive\n\n")
            last_beat = time.monotonic()
        h.wfile.flush()
        if wb.envelope(job_id)["state"] in TERMINAL and not wb.events(job_id, after):
            return


@route("GET", r"/v1/jobs/(j_\w+)/artifacts/([^/]+)")
def artifact(h: Handler, query, job_id, name):
    path = h.server.workbench.artifact_path(job_id, urllib.parse.unquote(name))
    size = path.stat().st_size
    h.send_response(200)
    h.send_header("Content-Type", "application/octet-stream")
    h.send_header("Content-Length", str(size))
    h.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
    h.end_headers()
    with open(path, "rb") as handle:
        while block := handle.read(1 << 20):
            h.wfile.write(block)


@route("GET", r"/v1/config")
def config(h: Handler, query):
    settings = h.server.workbench.settings
    body = {"values": settings.config.values, "folder": str(settings.config.folder) if settings.config.folder else None}
    if query.get("origin"):
        body["origins"] = settings.config.origins
    h._send(200, body)


@route("GET", r"/v1/logs")
def logs(h: Handler, query):
    limit = max(1, min(int(query.get("limit", 200)), 5000))
    h._send(200, {"lines": h.server.workbench.hub.tail(query.get("module"), query.get("job"), limit)})


@route("GET", r"/v1/schema")
def schema(h: Handler, query):
    h._send(200, h.server.workbench.schema())


@route("POST", r"/v1/config/reload")
def config_reload(h: Handler, query):
    h._send(200, h.server.workbench.reload_config())


@route("GET", r"/v1/gc")
def gc_list(h: Handler, query):
    h._send(200, h.server.workbench.gc_list())


@route("POST", r"/v1/gc")
def gc_remove(h: Handler, query):
    body = h._body()
    wanted = body.get("remove")
    if not isinstance(wanted, list) or not all(isinstance(w, dict) for w in wanted):
        h._send(400, {"error": "remove must be a list of the items GET /v1/gc listed"})
        return
    h._send(200, h.server.workbench.gc_remove(wanted))


def serve(workbench: Workbench, listen: str, port: int, token: str | None, *, host_check: bool = True,
          max_wait: float = 60) -> Server:
    server = Server((listen, port), workbench, token, host_check=host_check, max_wait=max_wait)
    thread = threading.Thread(target=server.serve_forever, name="api", daemon=True)
    thread.start()
    return server


__all__ = ["serve", "Server", "types"]
