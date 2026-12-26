"""``wb rent``: rent a GPU machine for one tour of a launch, in one call, up to the quote.

    wb rent [project][@set|@head][:launch] --tour T --gpu "RTX 3060" --max-dph 0.30 [--cap 90m] [--disk N]

It resolves the launch as ``wb play`` does (the worktree you stand in, or the project named, at the folder's .set or
the head; a Work's other members and each --with stand in), then has the daemon make the rental bundle from the
launch file (``vast.bundle-launch``, on the host), check it (``vast.bundle-check``) and quote the rental
(``vast.rent gpu= max_dph=``), whose quote picks the card's cheapest fitting offer and pins that offer, its host and
its price. The verb stops there, at the quote, with exit code 6 and the line that approves it: the approval is the
person's, and nothing is rented before it. ``wb job <job> --wait`` follows the rental once approved. A run that finds
the pinned offer gone or dearer quotes again; the new quote is a new question.

The steps run on two machines (the bundle on the host, the rental in the container), which is why this is a verb
and not one command.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from .client import EXIT_AWAITING_APPROVAL

CAP = re.compile(r"^[0-9]+(?:\.[0-9]+)?[mh]$")


def say(text: str):
    print(f"wb: {text}", file=sys.stderr, flush=True)


def resolve(args) -> Path:
    """The launch file of the target, resolved as wb play resolves it."""
    from . import play
    host = play.Host()  # puts the lab module on the path
    from wb_lab import run as runs
    session = runs.new_id()
    launch, _ = play.resolve_launch(host, play.parse_target(args.target), f"rent-{session}",
                                    host.lab_home / "rent" / session, rebuild=True,
                                    given=getattr(args, "stand_in", None))
    return launch


def _settled(envelope, step: str) -> str | None:
    """Why a step's envelope stops the verb, or None when it passed."""
    if envelope.get("state") == "settled" and envelope.get("outcome") == "ok":
        return None
    return f"{step} {envelope.get('job')}: {envelope.get('outcome') or envelope.get('state')}: " \
           f"{envelope.get('summary') or ''} (wb job {envelope.get('job')})".rstrip()


def main(args, client=None, resolver=None) -> int:
    """``client`` and ``resolver`` stand in for the daemon's client and for the launch's resolution in tests."""
    from .cli import _client, envelope_lines
    if not args.tour:
        say("rent plays a tour: give --tour <file>")
        return 2
    if args.cap is not None and not CAP.match(args.cap):
        say(f"--cap {args.cap!r}: give the rental's longest time with its unit, such as 90m or 2h (it is destroyed "
            "then at the latest)")
        return 2
    if args.max_dph <= 0:
        say("--max-dph is the most an hour may cost, in USD: more than 0")
        return 2
    tour = Path(args.tour).resolve()
    if not tour.is_file():
        say(f"--tour {args.tour}: no such file")
        return 2
    try:
        launch = (resolver or resolve)(args)
    except (ValueError, OSError) as error:
        say(f"refused: {error}")
        return 2
    except Exception as error:  # noqa: BLE001 - a module's usage or environment problem, said as play says it
        from wb_core.module import EnvironmentProblem, ParamError
        if isinstance(error, (ParamError, EnvironmentProblem)):
            say(f"refused: {error}")
            return 2 if isinstance(error, ParamError) else 3
        raise
    say(f"launch {launch}")
    client = client or _client()

    def step(command: str, params: dict):
        job = client.submit(command, params, verb="rent")
        say(f"{job.id}  {command}  (wb job {job.id})")
        return job.wait(None)

    disk = {"disk": args.disk} if args.disk else {}
    made = step("vast.bundle-launch", {"launch": str(launch), "tour": str(tour), **disk})
    why = _settled(made, "vast.bundle-launch")
    if why is None and not (made.get("data") or {}).get("bundle"):
        why = f"vast.bundle-launch {made.get('job')} made no bundle: {(made.get('data') or {}).get('problems')}"
    if why:
        return _stop(args, made, why)
    bundle = made["data"]["bundle"]
    say(f"bundle {bundle}")
    checked = step("vast.bundle-check", {"bundle": bundle})
    why = _settled(checked, "vast.bundle-check")
    if why:
        return _stop(args, checked, why)
    say(checked.get("summary") or "bundle checked")
    params = {"gpu": args.gpu, "max_dph": args.max_dph, "bundle": bundle, **disk}
    if args.cap is not None:
        params["cap"] = args.cap
    quoted = step("vast.rent", params)
    if args.json:
        print(json.dumps(quoted, indent=1, default=str))
    else:
        print("\n".join(envelope_lines(quoted)))
    if quoted.get("state") == "awaiting_approval":
        say(f"nothing is rented before the person's yes to this quote; then wb job {quoted.get('job')} --wait "
            "follows it")
        return EXIT_AWAITING_APPROVAL
    return quoted.exit_code


def _stop(args, envelope, why: str) -> int:
    say(f"refused: {why}; nothing quoted, nothing rented")
    if args.json:
        print(json.dumps(envelope, indent=1, default=str))
    return envelope.exit_code if envelope.get("state") == "settled" and envelope.exit_code else 3
