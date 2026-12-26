"""When an open session nobody uses gives up the GPU lease: the rule, apart from the session that follows it.

A session gives up the card when all of this holds, and holds the card whenever one part cannot be told:

- the play said it may (``waiting``): it is an open session on the hidden desktop whose play no terminal is attached
  to, so no person plays or watches it. The session adds what it knows itself: no debugger may be attached, and its
  world can be kept.
- its player is in the world, and nobody else is: a second player is somebody playing.
- nobody has touched it for ``GIVE_UP`` seconds, and it has warned for ``NOTICE`` of them. A touch is a line in its
  commands file, a request to its client's fixture or drive agent (as long as it runs), a ``wb session`` verb that
  names it and ``wb logs`` of its play on this host (``runs.touch``). Reading a file in its folder leaves no trace, so
  it is none; ``wb job`` is none either, because programs ask it again and again.
- another taker waits for the lease, at the warning and at the end.
- it was not told to hold (``session hold`` in its commands file, until ``session unhold``).
"""

from __future__ import annotations

import re
import time
from pathlib import Path

NOTICE = 60.0  # how long before it gives up the card a session says so; also how long it is idle before it says it
GIVE_UP = 120.0  # how long nobody touched it when it gives up the card
JOINED = re.compile(r": (\S+) joined the game")


def modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


class Idle:
    """What one session knows of its use. ``why`` says why it keeps the card whatever happens (None: it may give it
    up); ``waiting`` answers what the takers that wait for the lease run; ``traces`` are the files and folders a touch
    changes."""

    def __init__(self, waiting, traces: list[Path], player: str, why: str | None = None, wall=time.time,
                 steady=time.monotonic):
        self.waiting, self.traces, self.player, self.why = waiting, traces, player, why
        self.wall, self.steady = wall, steady
        self.joined = False
        self.held = False
        self.seen = wall()
        self.warned: float | None = None

    def console(self, text: str):
        """One line of the server's console."""
        match = JOINED.search(text)
        if not match:
            return
        if match[1] != self.player:
            self.why = self.why or f"{match[1]} joined the game: somebody else may be playing"
        elif not self.joined:
            self.joined = True
            self.touch()

    def touch(self):
        self.seen = self.wall()

    def touched(self) -> float:
        """When it was last touched. A request that may still run puts the time ahead of now (``runs.touch``)."""
        return max([self.seen, *(modified(path) for path in self.traces)])

    def look(self, busy: bool = False) -> tuple[str | None, list[str]]:
        """What to do now, and who waits: ``warn`` (once), ``keep`` (a warning no longer stands), ``give`` or None."""
        if busy:
            self.touch()
        idle = self.wall() - self.touched()
        waiting = []
        if self.why is None and self.joined and not self.held and idle >= NOTICE:
            waiting = self.waiting()
        if not waiting:
            stood, self.warned = self.warned is not None, None
            return ("keep" if stood else None), []
        if self.warned is None:
            self.warned = self.steady()
            return "warn", waiting
        # The steady clock stands still while the machine sleeps, so a woken machine still gives the whole notice.
        return ("give" if idle >= GIVE_UP and self.steady() - self.warned >= NOTICE else None), waiting


def released_text(record: dict, lost: bool = False) -> str | None:
    """What a session that gave up the card says to whoever reaches for it, from its session.json; ``lost`` when its
    play is known to have ended before it closed the session."""
    released = record.get("released")
    if not released:
        return None
    world = record.get("world") or {}
    kept = (f"its world is kept as {world['kept']}" if world.get("kept") else
            f"its world was not kept ({world['why']}) and is still in its instance" if world.get("why") else
            "its play ended before it closed the session, so whether its world was kept is not known" if lost else
            "its world is saved and kept as it closes")
    return (f"it gave up the graphics card at {released['at']}, after {released['idle_s']:.0f} s without use, to "
            f"{', '.join(released['for'])}; {kept}. Play it again with the same wb play line; wb session hold keeps "
            "a game open that nobody uses")
