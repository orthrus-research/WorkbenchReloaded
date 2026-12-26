"""lab: host routines (run natively by wb-host): a turn of routines under one GPU lease, plumbing of plan.run
(``internal = "plan.run"``). No turn routine is left in lab: wb gpu shows the lease, and wb status the card.

The instance profile's routines (a project launcher's prepare and play, its inputs, checkouts, store, scripts and
lab move) are gone: a game is built from a launch file (lab.resolve, lab.build) and played in a session of it
(lab.run, wb play). A rental is a bundle made from a launch file (vast.bundle-launch)."""

from __future__ import annotations

from pathlib import Path

from wb_core.module import Context, ParamError


def turn(ctx: Context, steps: list, continue_on_finding: bool):
    """Runs several lab routines in this one process, so the lease wb-host took for this job is held from the
    first step to the last and nothing else can start between them."""
    from wb_core import types
    from wb_core.manifest import parse
    manifest = parse(Path(__file__).with_name("module.toml"), "wb_lab")
    routines = {c.full: c for c in manifest.commands if c.turn}  # module.toml marks them: turn = true
    done = []
    for index, step in enumerate(steps, start=1):
        ctx.check_cancel()
        name = step.get("command")
        if name not in routines:
            raise ParamError(f"turn step {index}: {name} is not a routine a turn can run ({', '.join(routines)})")
        command = routines[name]
        try:
            params = types.validate(command.params, step.get("params") or {})
        except types.ValueError_ as error:
            raise ParamError(f"turn step {index} ({name}): {error}") from None
        label = step.get("id") or f"step-{index}"
        ctx.progress(label, (index - 1) / len(steps), name)
        before = len(ctx.findings)
        result = globals()[command.handler.rpartition(":")[2]](ctx, **params)
        failed = len(ctx.findings) > before
        done.append({"id": label, "command": name, "result": result, "finding": failed})
        if failed and not continue_on_finding:
            ctx.log.warning(f"stopping at {label}: {ctx.findings[-1]}")
            break
    if ctx.outcome == "ok":
        ctx.summary(f"turn of {len(done)} step(s) finished under one lease")
    return {"steps": done}
