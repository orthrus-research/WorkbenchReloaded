"""How the CLI serves an old name while it is being retired: an old verb, flag or form says what it is now and is
counted by the daemon (name, caller, day: ``POST /v1/shims``), so ``wb doctor --migration`` can say whether anything
on this machine still uses it before the cut. The daemon counts the former command names it serves itself
(``wb_core.service.Workbench.note_shim``). The cut after 0.1.0 removed every old name the CLI served; this is what the
next rename uses.

A count never fails the use it counts: a daemon that does not answer is passed over. ``WB_SHIM_COUNT=0`` counts
nothing (the test suites set it, so a run of them never counts into this machine's daemon)."""

from __future__ import annotations

import os
import sys


def counting() -> bool:
    return os.environ.get("WB_SHIM_COUNT", "1").strip().lower() not in ("0", "false", "no", "off")


def used(name: str, instead: str, say: str | None = None, client=None) -> None:
    """Says ``say`` on stderr when given, and counts one use of ``name``, which ``instead`` replaces."""
    if say:
        print(f"wb: {say}", file=sys.stderr)
    if not counting():
        return
    try:
        if client is None:
            from .cli import _client
            client = _client()
        client.shim_used(name, instead)
    except Exception:  # noqa: BLE001 - no daemon, no count; the old name still works
        pass
