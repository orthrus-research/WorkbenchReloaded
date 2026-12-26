"""``wb session``: a handle on the game sessions lab.run runs on this machine (a wb play's, or a host job's), by id.

    wb session [--all] [--json]          the sessions that run and the newest that ended: id, kind, instance, state,
                                         holder
    wb session show ID [--json]          its session.json in a few lines: what it plays, its world, a tour's
                                         progress, its failure, and how to reach it
    wb session console ID LINE           one line to the server's console (an open session)
    wb session send ID [--agent] ACTION [JSON] [--timeout S]
                                         one request to the client's fixture through the session's channel, or with
                                         --agent to its drive agent; prints the answer
    wb session close ID                  closes the game, as a person closing it would (an open session)
    wb session hold ID [--off]           keeps an open session's game open while nobody uses it, though another play
                                         waits for the graphics card; --off ends that
    wb session keep ID --reason R        keeps it, and what it names, from retention (lab.keep)

The session's commands file stays the transport underneath: ``console``, ``close`` and an open session's ``send``
append the lines lab.run already reads there (a console line, ``session close``, ``client <JSON object>``; ``hold``
appends ``session hold`` or ``session unhold``), each whole in one write, so lines from several programs at once never
mix, and the session sends its fixture's requests one at a time in the order their lines came. A tour's, a measure's or a driver's session has no commands file: ``send``
writes to its channel as lab.send does, where a request sent while another is unread waits its turn. ``--agent``
reaches the client's drive agent (``drive.send session=``) at ``<instance>/client/wb-inbox``; each request has its own
id there, so requests at once never mix.

Every verb that names a session counts as using it (``runs.touch``), and so does ``wb logs`` of its play: an open
session on the hidden desktop that nobody uses for two minutes closes its game and gives the graphics card to a play
that waits for it (``wb_lab.idle``). It warns a minute before, in its play's output and in ``show``, ``console`` and
``send``; after that they say who it went to.

A session's state is its session.json's, except that one that says running while its holder (the pid, start time and
host session.json names) is gone reads as ``lost``: its process ended without closing it.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

NEWEST = 10  # the ended sessions a bare 'wb session' lists, beside every running one
COMMANDS = "commands.txt"
POLL = 0.2


class Refused(Exception):
    """What the verb cannot do for this session, said with what to do instead (exit 2)."""


def say(text: str):
    print(f"wb: {text}", file=sys.stderr, flush=True)


# --- the parser -------------------------------------------------------------------------------------------------------


def add_parser(p):
    """The verb's words under ``wb session`` (``p`` is its parser, made by cli.build_parser)."""
    p.add_argument("--all", action="store_true", help="every session kept here, not only the running and the newest")
    actions = p.add_subparsers(dest="action", metavar="ACTION")
    show = actions.add_parser("show", help="a session's session.json in a few lines")
    show.add_argument("id", metavar="ID")
    show.add_argument("--json", action="store_true", help="the whole session.json, with its state as read now")
    console = actions.add_parser("console", help="one line to an open session's server console")
    console.add_argument("id", metavar="ID")
    console.add_argument("line", metavar="LINE")
    send = actions.add_parser("send", help="one request to the client's fixture, or its drive agent, and its answer")
    send.add_argument("id", metavar="ID")
    send.add_argument("request", metavar="ACTION")
    send.add_argument("values", nargs="?", metavar="JSON", help="the request's other fields, a JSON object")
    send.add_argument("--agent", action="store_true", help="to the client's drive agent (mods/drive-agent), not its "
                      "fixture")
    send.add_argument("--timeout", type=float, default=60.0, metavar="S", help="seconds to wait for the answer")
    send.add_argument("--json", action="store_true", help="the answer as JSON")
    close = actions.add_parser("close", help="close an open session's game, as a person closing it would")
    close.add_argument("id", metavar="ID")
    hold = actions.add_parser("hold", help="keep an open session's game open while nobody uses it")
    hold.add_argument("id", metavar="ID")
    hold.add_argument("--off", action="store_true", help="give up the graphics card again when nobody uses it")
    keep = actions.add_parser("keep", help="keep a session from retention, with what it names (lab.keep)")
    keep.add_argument("id", metavar="ID")
    keep.add_argument("--reason", required=True, help="why it is kept")
    return p


def main(args) -> int:
    action = getattr(args, "action", None) or "list"
    try:
        return {"list": listing, "show": show, "console": console, "send": send, "close": close,
                "hold": hold, "keep": keep}[action](args, Sessions())
    except Refused as error:
        say(f"refused: {error}")
        return 2


# --- finding sessions -------------------------------------------------------------------------------------------------


class Sessions:
    """This machine's sessions folder, and contexts to run the lab's and the drive module's handlers here."""

    def __init__(self, root: Path | None = None, host=None):
        self._host = host
        self._root = root
        from wb_core.service import REPO_ROOT
        for module in ("lab", "drive"):  # their handlers run here, as wb play runs lab.run
            folder = str(REPO_ROOT / "modules" / module)
            if folder not in sys.path:
                sys.path.insert(0, folder)

    @property
    def host(self):
        if self._host is None:
            from .play import Host
            self._host = Host()
        return self._host

    @property
    def root(self) -> Path:
        if self._root is None:
            from wb_lab import run as runs
            folder = Path(tempfile.mkdtemp(prefix="wb-session-"))
            try:
                self._root = runs.sessions_root(self.host.context("wb-session", "lab.run", {}, folder))
            finally:
                shutil.rmtree(folder, ignore_errors=True)
        return self._root

    def find(self, ident: str) -> tuple[Path, dict]:
        from wb_lab import run as runs
        if not runs.ID.match(ident or ""):
            raise Refused(f"{ident!r} is not a session id like 20261124-101500-a1b2c3 (wb session lists them)")
        path = self.root / ident / runs.SESSION
        try:
            return path.parent, json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise Refused(f"no session {ident} in {self.root} (wb session lists them)") from None
        except (OSError, ValueError) as error:
            raise Refused(f"session {ident}: {path} cannot be read: {error}") from None

    def every(self) -> list[tuple[Path, dict]]:
        """Every session here, newest first (an id begins with the time it started)."""
        from wb_lab import run as runs
        out = []
        for path in sorted(self.root.glob(f"*/{runs.SESSION}"), reverse=True) if self.root.is_dir() else []:
            if not runs.ID.match(path.parent.name):
                continue
            try:
                out.append((path.parent, json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError):
                continue
        return out

    def run(self, command: str, handler, **params):
        """A lab or drive handler run here, as wb play runs lab.run: its log lines and findings said as it goes.
        Returns the context and the handler's result."""
        job = "s_" + secrets.token_hex(6)
        folder = Path(tempfile.mkdtemp(prefix="wb-session-"))
        try:
            ctx = self.host.context(job, command, params, folder)  # the lab's settings: where its sessions are
            return ctx, handler(ctx, **params)
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def state_of(record: dict) -> str:
    """The session's state: session.json's, except ``lost`` for one that says running whose holder is gone (on this
    host, where that can be seen)."""
    from . import verbs
    state = str(record.get("state") or "unknown")
    holder = record.get("holder") or {}
    if state != "running" or not holder.get("pid"):
        return state
    if holder.get("host") and holder["host"] != socket.gethostname():
        return state
    return state if verbs._alive(holder["pid"], holder.get("started")) else "lost"


def holder_text(record: dict, state: str) -> str:
    holder = record.get("holder") or {}
    if not holder.get("pid"):
        return "-"
    where = "" if not holder.get("host") or holder["host"] == socket.gethostname() else f"{holder['host']}:"
    return f"{where}pid {holder['pid']}" + (" (gone)" if state == "lost" else "")


def _released(ident: str, record: dict) -> str | None:
    from wb_lab import idle
    text = idle.released_text(record, lost=state_of(record) == "lost")
    return text and f"session {ident}: {text}"


def _use(folder: Path, record: dict):
    """Notes that a verb uses the session, and says when that came after its warning."""
    from wb_lab import run as runs
    if record.get("kind") != "open" or state_of(record) != "running":
        return
    runs.touch(folder)
    warned = (record.get("idle") or {}).get("warned")
    if warned and not record.get("released"):
        say(f"session {folder.name} was about to give the graphics card to {', '.join(warned['for'])}: nobody had used "
            f"it. This keeps it for two minutes; wb session hold {folder.name} keeps it until --off")


def read_logs(folder: Path):
    """``wb logs`` read a play's consoles on this host: a use of its session, while it is open and running."""
    try:
        record = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    Sessions()  # puts the lab's code on the path
    _use(folder, record)


def _need_running(ident: str, record: dict, what: str):
    state = state_of(record)
    if state == "lost":  # first: one that ended while it gave up the card may not have kept its world
        raise Refused(f"session {ident} is lost: its holder ({holder_text(record, state)}) ended without closing it, "
                      f"so nothing reads {what}")
    if _released(ident, record):
        raise Refused(f"{_released(ident, record)}; nothing reads {what}")
    if state != "running":
        raise Refused(f"session {ident} is {state}, not running: nothing reads {what}")


def _commands(ident: str, folder: Path, record: dict, what: str) -> Path:
    """The commands file of a running open session, for ``what`` (a word of the verb)."""
    kind = record.get("kind")
    if kind != "open":
        job = record.get("job")
        raise Refused(f"session {ident} is a {kind} session, which reads no {what}: it ends by itself"
                      + (f" (wb cancel {job} stops it)" if job else ""))
    _need_running(ident, record, f"its {what}")
    path = folder / COMMANDS
    if not path.is_file():
        raise Refused(f"session {ident} has not opened its game yet (no {COMMANDS}); try again once its client runs")
    _use(folder, record)
    return path


def _still_reads(ident: str, folder: Path, what: str):
    """After a line was appended: refused when the session gave up the card in between, so nothing read it."""
    from wb_lab import run as runs
    try:
        record = json.loads((folder / runs.SESSION).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if record.get("released"):
        _need_running(ident, record, what)


def append(path: Path, line: str):
    """One line at the end of a commands file, in one write: lines several programs append at once never mix."""
    data = (line + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)


# --- the actions ------------------------------------------------------------------------------------------------------


def listing(args, sessions: Sessions) -> int:
    found = sessions.every()
    rows = []
    for folder, record in found:
        state = state_of(record)
        if args.all or state == "running" or len([r for r in rows if r["state"] != "running"]) < NEWEST:
            rows.append({"id": folder.name, "kind": record.get("kind"), "instance": (record.get("instance") or {})
                         .get("name"), "state": state, "holder": holder_text(record, state),
                         "started": record.get("started"), "folder": str(folder)})
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print(f"no sessions in {sessions.root}")
        return 0
    widths = [max(len(str(r[k] or "-")) for r in rows + [{"id": "ID", "kind": "KIND", "instance": "INSTANCE",
                                                            "state": "STATE"}]) for k in ("id", "kind", "instance",
                                                                                          "state")]
    print("  ".join(h.ljust(w) for h, w in zip(("ID", "KIND", "INSTANCE", "STATE"), widths)) + "  HOLDER")
    for row in rows:
        print("  ".join(str(row[k] or "-").ljust(w) for k, w in zip(("id", "kind", "instance", "state"), widths))
              + f"  {row['holder']}")
    hidden = len(found) - len(rows)
    if hidden:
        print(f"... and {hidden} older (wb session --all)")
    return 0


def show(args, sessions: Sessions) -> int:
    folder, record = sessions.find(args.id)
    state = state_of(record)
    if args.json:
        print(json.dumps({**record, "state_now": state}, indent=1, default=str))
        _use(folder, record)
        return 0
    _use(folder, record)
    for line in show_lines(folder, record, state):
        print(line)
    return 0


def show_lines(folder: Path, record: dict, state: str) -> list[str]:
    ident, kind = folder.name, record.get("kind")
    inputs = record.get("inputs") or {}
    instance, launch = record.get("instance") or {}, record.get("launch") or {}
    lines = [f"session   {ident}  ({kind}, {state}" + (", hidden desktop" if inputs.get("desktop") else "") + ")",
             f"instance  {instance.get('name')}  ({instance.get('path')})",
             f"launch    {launch.get('project')}:{launch.get('launch')} at {str(launch.get('commit') or '')[:12]}",
             f"started   {record.get('started')}" + (f"; ended {record['ended']}" if record.get("ended") else ""),
             f"holder    {holder_text(record, state)}" + (f"; job {record['job']}" if record.get("job") else ""),
             f"folder    {folder}"]
    if inputs.get("driver"):
        args = inputs.get("driver_args") or []
        lines.append(f"driver    {inputs['driver']}" + (" -- " + " ".join(args) if args else ""))
    world = record.get("world")
    if world:
        lines.append(f"world     {world.get('from')}" + (f" {world['label']}" if world.get("label") else "")
                     + (f"; written by {str(world.get('written_by'))[:12]}, this build is "
                        f"{str((world.get('writer') or {}).get('sha256'))[:12]}" if world.get("writer_mismatch")
                        else "")
                     + (f"; kept as {world['kept']}" if world.get("kept") else ""))
    tour = record.get("tour") or record.get("progress")
    if tour:
        lines.append(f"tour      {tour.get('captured')} of {tour.get('views')} views captured"
                     + (f" (last: {tour['last']})" if tour.get("last") and not record.get("tour") else "")
                     + (f": {tour['folder']}" if tour.get("folder") else ""))
    requests = (record.get("channel") or {}).get("requests") or []
    if requests:
        answered = sum(1 for r in requests if r.get("state") == "answered")
        lines.append(f"requests  {len(requests)} to the client's fixture, {answered} answered")
    if record.get("released"):
        lines.append(f"released  {_released(ident, record)}")
    elif state == "running" and record.get("idle"):
        idle = record["idle"]
        lines.append("card      " + ("held until wb session hold --off" if idle.get("held") else
                                     "given to a play that waits once nobody uses this session for two minutes"
                                     if idle.get("gives_up") else f"kept: {idle.get('why')}"))
    failure = record.get("failure")
    if failure:
        lines.append(f"FAILED    {failure.get('summary')}")
        for label, key in (("line", "line"), ("crash", "crash_report"), ("next", "next")):
            if failure.get(key):
                lines.append(f"  {label:<6}  {failure[key]}")
    if record.get("kept"):
        lines.append(f"kept      {record['kept'].get('reason')}")
    if state == "running":
        if kind == "open":
            lines.append(f"reach     wb session console {ident} \"<line>\" | send {ident} ACTION [JSON] | "
                         f"close {ident} | hold {ident}")
        else:
            lines.append(f"reach     wb session send {ident} ACTION [JSON]" + (f"; wb cancel {record['job']} stops it"
                                                                              if record.get("job") else ""))
    return lines


def console(args, sessions: Sessions) -> int:
    folder, record = sessions.find(args.id)
    line = args.line.strip()
    if not line or "\n" in line or "\r" in line:
        raise Refused("a console line is one line of text")
    head = line.split(" ", 1)[0]
    if head == "session":
        raise Refused(f"{line!r} is no console line: wb session close {args.id} closes the game")
    if head == "client":
        raise Refused(f"{line!r} is no console line: wb session send {args.id} ACTION [JSON] reaches the client")
    append(_commands(args.id, folder, record, "console lines"), line)
    _still_reads(args.id, folder, "console lines")
    print(f"sent to the server's console of {args.id}: {line}")
    return 0


def close(args, sessions: Sessions) -> int:
    folder, record = sessions.find(args.id)
    append(_commands(args.id, folder, record, "close"), "session close")
    print(f"asked session {args.id} to close: its game closes once the client's requests are answered "
          f"(wb session show {args.id})")
    return 0


def hold(args, sessions: Sessions) -> int:
    folder, record = sessions.find(args.id)
    append(_commands(args.id, folder, record, "hold"), "session unhold" if args.off else "session hold")
    _still_reads(args.id, folder, "hold")
    print(f"session {args.id} " + ("gives up the graphics card again when nobody uses it and a play waits" if args.off
                                   else f"keeps its game open, used or not (wb session hold {args.id} --off ends that)"))
    return 0


def keep(args, sessions: Sessions) -> int:
    from wb_core.module import ParamError
    from wb_lab import run as runs
    sessions.find(args.id)
    try:
        _, result = sessions.run("lab.keep", runs.keep, session=args.id, reason=args.reason)
    except ParamError as error:
        raise Refused(str(error)) from None
    print(f"session {args.id} kept: {result['kept']['reason']}")
    return 0


def send(args, sessions: Sessions) -> int:
    from wb_core.module import EnvironmentProblem, ParamError
    folder, record = sessions.find(args.id)
    try:
        values = json.loads(args.values) if args.values else {}
    except ValueError as error:
        raise Refused(f"{args.values!r} is not a JSON object: {error}") from None
    if not isinstance(values, dict):
        raise Refused(f"{args.values!r} is not a JSON object")
    if args.timeout <= 0:
        raise Refused("--timeout is a number of seconds above 0")
    try:
        if args.agent:
            from wb_drive import agent
            _need_running(args.id, record, "requests")
            ctx, result = sessions.run("drive.send", agent.send, session=args.id, action=args.request, args=values,
                                       timeout=args.timeout)
            answer = result.get("answer")
            return _answered(args, answer, None if answer is not None else (ctx.findings or ["no answer"])[0])
        if record.get("kind") == "open":
            return _through_commands(args, folder, record, values)
        from wb_lab import run as runs
        _need_running(args.id, record, "requests")
        _, result = sessions.run("lab.send", runs.send, session=args.id, action=args.request, values=values,
                                 timeout=args.timeout)
        return _answered(args, result["answer"], None)
    except ParamError as error:
        raise Refused(str(error)) from None
    except EnvironmentProblem as error:
        say(str(error))
        return 3


def _through_commands(args, folder: Path, record: dict, values: dict) -> int:
    """An open session's fixture request, as its ``client`` line in the commands file, with an id of its own: the
    session sends it in its turn and records its answer; this waits for that answer."""
    from wb_lab import channel as channels
    from wb_lab import run as runs
    commands = _commands(args.id, folder, record, "requests")
    try:
        request = channels.parse(json.dumps({**values, "action": args.request, "id": channels.new_id()}))
    except channels.ChannelError as error:
        raise Refused(str(error)) from None
    append(commands, "client " + json.dumps(request))
    channel = folder / channels.FOLDER
    deadline = time.monotonic() + args.timeout
    checked = 0.0
    while True:
        found = channels.answer(channel, request["id"])
        if found is not None:
            return _answered(args, found, None)
        if time.monotonic() - checked > 1.0:  # what the session made of it, and whether it still runs
            checked = time.monotonic()
            try:
                now = json.loads((folder / runs.SESSION).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                now = record
            mine = next((r for r in (now.get("channel") or {}).get("requests") or [] if r.get("id") == request["id"]),
                        None)
            if mine and mine.get("state") in ("refused", "timed_out", "unanswered"):
                return _answered(args, None, f"the session recorded the request {mine['state']}"
                                 + (f": {mine['error']}" if mine.get("error") else ""))
            state = state_of(now)
            if state != "lost" and _released(args.id, now):
                return _answered(args, None, f"{_released(args.id, now)}; it did not answer {args.request}")
            if state != "running":
                return _answered(args, None, f"session {args.id} is {state} and did not answer {args.request}")
        if time.monotonic() > deadline:
            say(f"no answer to {args.request} ({request['id']}) within {args.timeout:g} s; the session still has it "
                f"in turn, and its answer, if one comes, is {channel / channels.RESPONSES / (request['id'] + '.json')}")
            return 3
        time.sleep(POLL)


def _answered(args, answer: dict | None, problem: str | None) -> int:
    """Prints an answer (exit 0, or 1 when it is not ok) or why there is none (exit 1)."""
    if answer is None:
        say(f"FINDING: {problem}")
        return 1
    if getattr(args, "json", False):
        print(json.dumps(answer, indent=1))
    else:
        ok = bool(answer.get("ok"))
        print(f"{args.request}: {'ok' if ok else 'not ok'}"
              + (f": {answer.get('error')}" if not ok and answer.get("error") else ""))
        if answer.get("result") is not None:
            print(json.dumps(answer["result"], indent=1))
    return 0 if answer.get("ok") else 1
