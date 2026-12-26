---
name: play
description: Play and drive Minecraft game sessions with Workbench under the GPU lease - resolve a launch, build its instance, run a tour, a measurement or a driver, send requests to a running client, and keep a session. Use it when asked to launch the game, capture views, measure, or when a job waits for the GPU.
---

# Game sessions

A launch (`[launch.<name>]` in a project's `project.toml`) lists what a game is made of. Resolved once, by
SHA-256, it is a launch file; an instance is built from that file; a session is one run of an instance. Every
session runs under the GPU lease: one holder at a time on the machine, the rest wait in lanes.

## The GPU lease

`cli(args=["gpu"])` shows the holder, the waiters in the order they are served, and stuck lanes. A job whose
`waiting` reason names the GPU is in that line. Wait for it; do not cancel the holder, and do not start a game
or a GPU program outside the lease. After a game that ended in order the next one starts 2 seconds later; before a
measurement, and after a crash, a kill or a tour, the lease rests 15 seconds. A lane marked running whose holder is gone clears itself the next time the
lanes are read (`cleared lane <name>: its holder (pid N) is gone`): nothing to report. `["gpu", "stuck"]` lists what
needs a person (a holder alive but silent, a lease held past its limit); report it. A turn for a command of your own
is `wb gpu run --note "<what for>" -- <command>` in a terminal; `cli` does not run it.

## Playing

```
cli(args=["play", "<project>:<launch>", "--tour", "<tour file>"], cwd="<the worktree>")
```

A session often outlasts one call. When it does, the answer says `running` and names the verb (`v_...`), and
the session goes on, holding its GPU lane until it ends. Follow it with `job(job="v_...", wait=540)` until it
ends, as often as it takes. Do not play it again, and do not `gpu leave` its lane: the lane is the verb's, not
the call's. `cancel(job="v_...")` stops it as Ctrl+C would, and it releases the lease itself.

`play` resolves the launch at the folder's set revision, builds any member the Store lacks by running its
check, builds or reuses the instance, and plays the session. It prints the job id, the launch file, the
instance, the session's id and its folder at once, and on a failure the decisive line, the crash report and the next
command. Report those as printed.

## A session by its id

```
cli(args=["session"])                                   # running and newest sessions: id, kind, instance, state, holder
cli(args=["session", "show", "<id>"])                   # what it plays, its world, a tour's progress, its failure
cli(args=["session", "send", "<id>", "status"])         # one request to the client's fixture, and its answer
cli(args=["session", "send", "<id>", "--agent", "screenshot", "{\"name\": \"a.png\"}"])   # to its drive agent
cli(args=["session", "console", "<id>", "time set day"]) # an open session's server console
cli(args=["session", "close", "<id>"])                  # close an open session's game: it ends ok
cli(args=["session", "hold", "<id>"])                   # keep its game open while nobody uses it (--off ends that)
cli(args=["session", "keep", "<id>", "--reason", "<why>"])
```

A session whose state reads `lost` is one whose process ended without closing it: nothing reads its requests, so
play again rather than send to it. Requests sent at once take turns; none replaces another.

A session through `cli` must end on its own, so choose a kind that does:

| Form | Session |
|---|---|
| `--tour <file>` | plays a tour and files its captures as `tour/NN-<label>.png` |
| `--tour <file> --measure` | the tour as evidence: quiet, on a fresh copy of the template |
| `--driver <name>` | runs a driver the launch declares, for a project the machine trusts |

`--measure` and `--driver` (unless the launch declares the driver functional) get a quiet machine, as a measurement the
daemon runs does. After the build, the play
takes the GPU lease in its turn, then claims quiet from the daemon: no new job starts from then on, and the claim is
granted once the jobs running on the machine end (`waiting for a quiet machine: 2 jobs still running (j_...,
j_...)`). A running job that needs the lease gets it first, and the play takes it again after. Jobs submitted
meanwhile wait with the reason `quiet: play p_... is a measurement`; that is the play, not a fault. Other plays wait
for the lease from the time the measurement takes it. Without a daemon the play is refused (`cannot claim a quiet
machine: the daemon is not reachable (wb up)`): ask the person to start it. Quiet covers only what Workbench starts:
an IDE, a build by hand or another program on the machine is not held back.

An open session, where a person plays, lasts until they close the game: ask them to run `wb play` in a
terminal. `--desktop hidden` runs the client on a desktop of its own that no screen shows and that never takes
the person's input (it needs sway on the machine, and is refused without it); use it for sessions nobody watches.
Nobody can close the game there, so end such a session with `cli(args=["session", "close", "<id>"])`: the game is
closed and the session ends `ok`, its world kept. Do not send the server `stop` to end a session; a server that stops
under an open game is a failure.

An open hidden session nobody uses for two minutes closes its game, keeps its world and gives the graphics card to a
play that waits for it; it warns a minute before. Every `session` verb that names it, a console line, a request and
the play's `logs` count as use; reading its files and `job` do not. Close a session you are done with, and `hold` one
you will come back to later; a hold makes every other play wait, so end it with `--off`. After `gave up the graphics
card`, play again with the same line: the world is the one you left. A person's game, on their own desktop or from a
terminal, is never closed this way.

A driver whose game is meant to refuse to start declares `expect = "refused"` and `refusal`, the pattern of the
line it prints once the game refused. A driver that starts only a dedicated server and passes by its own result
line declares `expect = "server"` and `pass`, the pattern of that line:

```toml
[launch.lab.drivers.start-low]
command = ["{python}", "{root}/tools/start_low.py"]
expect = "server"
pass = "^START_LOW_RESULT PASS"
```

Run either with `--desktop hidden`: no window there and that line settle `ok`; a window, or no such line, is a
finding (`session.json` keeps the parts under `refusal` or `server_only`). A driver without them that shows no
window is a finding, as before. A driver session you cancel is recorded `cancelled`, not as a finding.

A driver that only passes or fails, with no timing and no time limit that a busy machine could break, declares
`functional = true` in its entry: its play then claims no quiet machine and does not wait for running jobs. Read the
driver's code before you declare it, for every argument it takes; a driver that says nothing is a measurement. One that
submits a Workbench job and waits for it stays undeclared: a quiet host job that waits for this play's graphics card
holds that job back, and neither goes on.

Arguments for one session of a driver go after `--`: `cli(args=["play", "<project>:<launch>", "--driver", "<name>",
"--", "<scenario>", "3"])`. They take the place of `{args}` in the driver's command (else they follow its last word),
and `session.json` records them under `inputs.driver_args`; they never change the template, so do not add a driver
entry only to vary them.

Two plays of one launch build one instance, so the second is refused at once, naming the play that holds it: wait
for that one to end, or pass `--name <another>` for an instance of its own.

Run through `cli`, an open or tour session prints only its `wb:` lines; the game's consoles are in the session
folder (`server-console.log`, `client-console.log`). The answer keeps the verb's first lines (job, launch, instance,
session) however long the output, and a running session's answer ends with the `session` calls that reach it.

A driver runs from the project's tree at the launch's commit: the worktree you stand in at that commit, else that
tree exported from the project's repository. So `--from <launch.json> --driver <name>` works from any folder. A
refusal because a checkout is off the line names only the routes that work from where you stand.

More options, as `describe("lab.run")` and the verb's help explain them: `@<ref>`, `@set` or `@head` after
the project, `--from <launch.json>` (replay a launch file's exact bytes), `--name`, `--param k=v`, `--jvm`,
`--view k=v`, `--window WxH`, `--edit side/file:key=value`, `--fresh-world` or `--keep-world`, `--no-rebuild`,
`--debug client|server|both`.

An open session plays the world of its key whatever build wrote it, so a rebuild keeps the world: it says `world:
reusing the one written by <sha> (this build is <sha>)`, and `session.json`'s `world.writer_mismatch` is true. A tour
or a measure plays only a world this build wrote, and a world another build wrote is set aside (`--keep-world` plays
on it).

## Evidence

- A measurement is evidence only as `--measure`. A session with `--debug` or with `--no-rebuild` after a refusal
  is not, and says so. Nor is a measure that a job overlapped or whose quiet claim was lost on the way: it ends as
  a finding, and `session.json` says why under `quiet` (`held`, `by`, `waited_s`, `overlapped`, and `lost`). A session with a stand-in (a Work's other member, or `--with`) is evidence of the stand-in's
  commit, never of its line: `launch.stand_ins` in session.json names each one's commit and tree, and a stand-in
  with uncommitted changes or without a passing check is refused.
- What a session chose goes into its `session.json`; the template is never changed.
- Retention removes old sessions. `cli(args=["session", "keep", "<id>", "--reason", "<why>"])` keeps one: its
  session, instance, template and launch file. Keep what a report cites.

## A running client

The drive agent, a small client mod a session adds, answers requests on the game's own thread. `cli(args=["session",
"send", "<id>", "--agent", "<action>"])` sends one and waits for its answer: `status`, `screenshot`, `chat`, `key`,
`move`, `click`, `press`, `type`, `close` or `quit` (`drive.send session=<id>` does the same as a job). In an open
screen, modded ones included, `move` and `click` take `x` and `y` in GUI-scaled pixels from the top left, `press` a
`key` by its LWJGL name (`R` over an item asks for its recipes) and `type` a `text`; each answers once the game has
taken the input and drawn a frame, with the screen then open as `after`. Only a game Workbench did not start is
reached by its inbox folder (`drive.send inbox=<game folder>/wb-inbox`).

## Without the game

Much needs no session and no GPU: what a JAR contains (`jar.*`), a world on disk (`world.*`), shader packs
(`render.validate`), frames already captured (`frames.*`), Mixin application (`mixin.*`). `commands()` lists
them. Reach for a session only when the question is about the running game.
