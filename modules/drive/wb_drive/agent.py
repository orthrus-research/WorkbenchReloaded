"""drive.send: one request to a running client's drive agent (``mods/drive-agent``) through its inbox, and its answer.

The agent reads JSON requests from its inbox folder (``wb.driver.inbox``) on the game's own thread and writes each
answer to its outbox (``wb.driver.outbox``) under the request's id. A request is written under another name and
renamed in, so the agent never reads half of one. An answer the agent marks ``ok: false`` is a finding, and so is no
answer within ``timeout`` (the request is then taken back, so it cannot run later by surprise).

A game a session of Workbench's runs is named by its session (``session=<id>``): its inbox is the session's client
folder's ``wb-inbox`` (``<instance>/client/wb-inbox``, as a tour's routes reach it), and the session must be running.
``inbox=`` names the folder of a game Workbench did not start. Each request has its own id and answer file, so
requests sent at once never mix.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from wb_core.module import Context, ParamError

ACTIONS = ("status", "screenshot", "chat", "key", "move", "click", "press", "type", "close", "quit")
INBOX = "wb-inbox"  # the agent's inbox in its game folder (-Dwb.driver.inbox's default)


def default_outbox(inbox: Path) -> Path:
    if "inbox" not in inbox.name:
        raise ParamError(f"outbox: name it; {inbox.name} does not say where the answers go")
    return inbox.with_name(inbox.name.replace("inbox", "outbox"))


def _take_back(request: Path, seconds: float = 2.0) -> bool:
    """Removes a request nobody answered. A client reading it at that moment holds it open, and Windows refuses to
    remove an open file: tried again for a little while. Whether it is gone."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            request.unlink(missing_ok=True)
            return True
        except PermissionError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


def session_inbox(ctx: Context, session: str) -> Path:
    """The drive agent's inbox of a running session's client: ``<instance>/client/wb-inbox``."""
    from wb_lab import run as runs
    from wb_lab.idle import released_text
    _, record = runs.find(ctx, session)
    if record.get("state") != "running" or record.get("released"):
        raise ParamError(f"session {session} " + (released_text(record) or f"is {record.get('state')}, not running")
                         + ": its client reads no requests")
    instance = (record.get("instance") or {}).get("path")
    if not instance:
        raise ParamError(f"session {session}: its session.json names no instance folder")
    return Path(instance) / "client" / INBOX


def send(ctx: Context, action: str, args: dict, timeout: float, inbox: str | None = None,
         outbox: str | None = None, session: str | None = None):
    if not session or inbox:
        return _send(ctx, action, args, timeout, inbox, outbox, session)
    from wb_lab import run as runs
    folder, _ = runs.find(ctx, session)
    with runs.in_use(folder, timeout):  # until its answer
        return _send(ctx, action, args, timeout, inbox, outbox, session)


def _send(ctx: Context, action: str, args: dict, timeout: float, inbox: str | None, outbox: str | None,
          session: str | None):
    if action not in ACTIONS:
        raise ParamError(f"action: {action!r} is none of {', '.join(ACTIONS)}")
    if "action" in args:
        raise ParamError("args: the action is given by action=, not inside args")
    if bool(inbox) == bool(session):
        raise ParamError("name the game: session=<id> for a session Workbench runs, or inbox=<folder> for one it "
                         "did not start (one of them)")
    inbox_path = Path(inbox) if inbox else session_inbox(ctx, session)
    outbox_path = Path(outbox) if outbox else default_outbox(inbox_path)
    inbox_path.mkdir(parents=True, exist_ok=True)
    rid = "wb-" + "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in ctx.job)
    part, request, answer = inbox_path / f"{rid}.part", inbox_path / f"{rid}.json", outbox_path / f"{rid}.json"
    answer.unlink(missing_ok=True)
    part.write_text(json.dumps({"action": action, **args}), encoding="utf-8")
    os.replace(part, request)
    ctx.progress("answer", msg=f"{action} sent to {ctx.host_path(inbox_path)}")
    deadline = time.monotonic() + timeout
    while not answer.is_file():
        ctx.check_cancel()
        if time.monotonic() >= deadline:
            left = "" if _take_back(request) else f"; the request is still in {ctx.host_path(inbox_path)}, held open"
            ctx.finding(f"no answer to {action} within {timeout:g} s: is the client running with -Dwb.driver=true, "
                        f"and its outbox {ctx.host_path(outbox_path)}?{left}")
            return {"answer": None}
        time.sleep(0.2)
    reply = json.loads(answer.read_text(encoding="utf-8"))
    answer.unlink(missing_ok=True)
    if not reply.get("ok"):
        ctx.finding(f"the agent refused {action}: {reply.get('error')}")
    else:
        ctx.summary(f"{action}: " + json.dumps(reply.get("result") or {})[:300])
    return {"answer": reply}
