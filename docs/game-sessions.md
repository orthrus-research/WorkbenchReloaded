# Game sessions

## Without a launcher

`lab.assemble` turns a launcher instance (a Prism or MultiMC folder, or the .zip it exports) into a runtime: every
library by the target's rules, the natives, the client JAR and the assets, each fetched against the SHA-1 its
metadata names into a shared cache, and `runtime.json` naming the main class, arguments and class path.
`lab.install-server` installs a dedicated server with its loader's own installer, pinned by SHA-256. `lab.pack` gets
a release-exact modpack from its pack file, every file checked by the hash the pack names: a Modrinth pack
directly, a CurseForge pack through CurseForge's API with the machine's key. The game itself is built and played from
a launch file (below): `wb play`, `lab.build` and `lab.run`.

The drive agent (`mods/drive-agent`) is a small client mod a session adds: it captures views once they settle and
answers requests on the game's own thread (status, screenshot, chat, keys, and the pointer, clicks
and typing in an open screen), which `drive.send` writes.

## Instances

An instance is built from a launch file, not by a project's own launcher: Workbench ships no instance profile and
runs no launcher script. The profile-era commands (`lab.inputs`, `lab.checkouts`, `lab.ensure`, `lab.script`,
`lab.userdev`, `lab.session`, `lab.server-scenario`, `lab.queue`, `lab.snapshot`, `lab.reset`, `lab.remove`,
`lab.instances`, `lab.prune-instances`, `lab.store-gc`, `lab.dedupe`, `lab.migrate`, `lab.migrate-plan`) are
retired and answer with what replaces them, as do `lab.prepare` and `lab.play`, the template rental route's game
steps: a rental is a bundle made from a launch file (`vast.bundle-launch`), and here a launch is played by `wb play`.

A project that is launched defines its launches in its own `project.toml` (`[launch.<name>]`: members as
`project:artifact@side` or `third@side`, the runtime, typed params, JVM arguments, where a file's name matters the
name a member is placed under, the base it starts from, its configure script under `launch/`, the tour rules and its
drivers), and a member may add its own switches (`[launch.member]`). A base is another project's table without members
(`base = "cubature:standalone"` names Cubature's `[launch.standalone]`: the installer, the command lines, the player,
the JVM profile, the view keys and an overlay folder under `launch/`). `lab.resolve folder=<worktree>` resolves one
once into `launch.json`: every member by SHA-256 from the worktree's set revision (a line, a hold or a third entry),
the project itself from the Store by the tree CI built, with the mod ids each declares; the base's table at the
commit the set names for its project with its overlay folder's tree id, and the product's configure script and
`launch/` tree at its own commit. A base project whose commit has no such table, a member the set or the Store
lacks, or two builds of one mod id, is refused before anything is written. Once the set's platform names the runtime's own files
(`platform.cleanroom.{installer,universal,prism}`), the launch file carries them too, in `runtime.files`.

`lab.build launch=<launch.json> name=<name>` builds an instance from that file and nothing else: the server by the
runtime's installer on the launch's exact JDK from the Store, the client from the runtime's launcher instance (as
`lab.assemble` does), each runtime file by SHA-256 from the Store, a candidate folder or an allowed host; every member's
Store file hashed again and placed by side; the base's files, JVM profile and overlay folder (exported from the
base project's repository by the tree id the launch file names), then the product's configure script for its own
changes. Its `instance.json` names every file by SHA-256 relative to
`{instance}`, `{cache}` and `{jdk:N}`, with the launch file's SHA-256 and the server's and client's command lines. One
template is built per launch file, base and parameters, and each further instance is hard-linked from it in under a
second. `modules/lab/tools/compare_instances.py` compares such an instance with one the old route prepared, file by
file and command line by command line, and with `--host <instance> --container <instance or tar>` two instances of
one launch file built on two systems, naming each difference it can explain (natives, line endings, the files that
name their system). A configure script runs only for a project the machine's `[lab] trusted` names,
and `eula.txt` is written only where `[lab] eula = true` (or the request) accepts the Minecraft EULA. The server's
port is not part of a template: `{port}` stays in the client's command line for the session to fill.

`lab.run instance=<name> kind=open|tour|measure|driver` plays a session of such an instance from its receipt alone,
under the GPU lease. It first hashes every cache, JDK and member file against `instance.json`: a JDK of another build
is refused, the same build at another path (`jdk=`) is accepted. A tour is driven by the launch's tour rules
(`[launch.<name>.tour]`: the server's set-up commands, the client's capture switches and the line that says a view
was captured), view by view, and filed as `tour/NN-<label>.png`; `measure` is such a tour that is evidence: quiet, on
a fresh copy of the template, and only for the launch file it names. Run by the daemon, a measure or driver session
is quiet because the scheduler starts it on a quiet machine and starts nothing beside it; its `session.json` says so
under `quiet` (`"by": "scheduler"`). `driver` runs a trusted project's declared
driver (`[launch.<name>.drivers]`) with the turn token, the lease, the instance.json path and the runtime cache the
receipt's `{cache}` paths are under in `WB_TURN_TOKEN`, `WB_LEASE_FILE`, `WB_INSTANCE`, `WB_RUNTIME_CACHE` and the
names `[lab] env` adds. Its
`{root}` is the project's tree: `wb play --driver <name>` runs it from the worktree the launch was resolved from. A
driver whose game is meant to refuse to start declares `expect = "refused"` and `refusal` (the pattern of the line it
prints once the game refused); a driver that starts only a dedicated server and passes by its own result line
declares `expect = "server"` and `pass` (the pattern of that line). Either runs only with `desktop=hidden`: no window
of the client plus that line is `ok`, and a window, or no such line, is a finding; `session.json` records the parts
under `refusal` or `server_only`. A driver that passes or fails with no timing declares `functional = true`; its play
claims no quiet machine and starts while jobs run. Declare it only for a driver whose code holds no timing and no time
limit that a busy machine could break, whatever arguments it is given; one that says nothing is a measurement. Nor
declare one that submits a daemon job and waits for it: while a quiet host job waits for the GPU lease this play holds,
it holds the new job back, and neither goes on. A driver session that is cancelled (a cancel, or Ctrl+C) is recorded
`cancelled`, with no finding about the windows it did not get to draw. An instance is one build's or session's at a
time: lab.build
and lab.run hold its name (`.<name>.lock` beside the instances, an OS lock that a killed holder frees), and a second
is refused at once, naming the holder. What a session chooses (`port`, `jvm`, `window`,
`view`, `edits`, `debug`) goes into its `session.json`, beside the member hashes, the JDK build and the GPU and its
driver, and never into the template: edited files are put back when it ends. `debug=client|server|both` opens JDWP
on loopback, writes `attach/launch.json` (VS Code) and `attach/jdb.txt`, and marks the session as not evidence. A
stop waits at least 180 s for the server's own exit before the tree is killed; a failure names the decisive line
(the launch's `failures` first), the crash report and the next command. `lab.keep session=<id> reason=<text>` keeps
a session; what it names is a retention root (`kept.json`).

The old route's instances were kept as evidence by `lab.freeze` until 0.1.0, which the migration it was for no longer
needs; the worlds it imported are still found by their world key, and `wb gc` still lists a frozen instance that is
unchanged since its manifest.

`wb play [project][@set|@head][:launch]` does all of it from the folder you stand in: it resolves the launch at the
folder's `.set` (or the head where there is none) and says which (`set <rev> (<the .set file it read>, N behind)` or
`set <rev> (head)`), submits the producing check of any member the Store lacks first (`--no-rebuild` refuses instead,
naming it), builds or reuses the instance, and plays the session on this machine under the GPU lease in a lane of its
own. Between two holders the lease stays free for a cooldown: 2 seconds when the last game ended in order and the
card's video memory is back to what it was before that game, else 15 seconds. A measurement, or a driver not declared
functional, always waits the 15, and so does whatever follows a crash, a kill, a cancel, a failure or a tour (whose
client is stopped, not closed), or a card whose memory cannot be read. The result of `lab.run` says under `clean_exit`
whether the session ended in order.
A play holds the instance's name from the build to the session's end, so a second play of the same launch (and so
the same instance name) is refused at once, naming the play that holds it: play again once that ends, or pass
`--name` for an instance of its own. It prints the job id, launch file, instance and session folder at once and, on a
failure, the decisive line, the crash report and the next command. A `--measure` or `--driver` play (but not one of a
driver declared functional) gets the quiet machine the daemon gives its own measurements, in this order: once built, it
takes the GPU lease in its turn like any
play (claiming nothing, so jobs go on), then claims quiet from the daemon through its activity (`p_...`, now quiet and
waiting) and waits for the grant, saying `waiting for a quiet machine: 2 jobs still running (j_..., j_...)`. The game
starts once it holds both. A running job that waits for the lease itself gets it first (`the GPU lease goes to
workbench first`): the play lends it its place, stays ahead of every later play, and takes the lease again after it.
So a claim holds other jobs up only while the jobs that ran when it was made end and while the session plays, never
for another play's game. When another taker gets the lease after all, or the daemon does not answer for a minute, the
play hands quiet back (`quiet is handed back: ...`) and starts over at its old place in the queue. While a claim waits
or holds, no new root job starts on the machine (a running job's descendants still do, and each one that starts under
a granted claim is recorded as overlapping it); the waiting reason is `quiet: play p_... is a measurement`, and a
quiet job waits for a granted claim as for another measurement. One claim
holds at a time. A play started inside a daemon job (`WB_JOB`) names that job, which the scheduler leaves out with
its ancestors. `session.json` records `quiet: {held, by: "play", waited_s, overlapped}`; a measure that a job
overlapped, or whose claim was lost on the way (no beat for a minute), is a finding and not evidence. A claim nobody
ends (a play killed outright) holds the queue until it is marked lost, at most a minute. Without a daemon such a play
is refused: `cannot claim a quiet machine: the daemon is not reachable (wb up)`; other plays run, saying they are not
listed. Quiet covers only what Workbench starts: an IDE, a build by hand or any other program on the machine is not
held back. It streams both consoles to a terminal; an open
or tour session whose output is not a terminal (a verb run through `wb mcp`) leaves them in the session folder's
`server-console.log` and `client-console.log` and prints only its own `wb:` lines. `--from <launch.json>` replays a
launch file's exact bytes; with `--driver`, the driver runs from a worktree of the launch's project at the launch's
commit when you stand in one, else from the launch's tree exported from the project's repository (once per tree,
under the lab home's `driver-trees/`). Played outside the project's worktrees with its checkout off the line, it is
refused naming only routes that work there: a worktree at the line, `<project>@head:<launch>` when the checkout is at
the head's line, or `--from`. `--tour`, `--measure`, `--driver`, `--debug`, `--fresh-world`, `--param`, `--jvm`, `--view`,
`--window` and `--edit` pass through to the build and the session. Played from a Work, its other members (in place,
or linked with `wb work link`) stand in for their lines at their HEADs, and `--with <project>=<ref|folder>` stands
one in from anywhere: each stand-in's
checks run first (a recorded pass stands) and one that does not pass is refused, as is a member with uncommitted
changes; its members (and holds) then come from the Store by the tree CI built, and the launch file's `stand_ins` and
session.json's `launch.stand_ins` give each one's commit, tree and the line it replaced. A stand-in that uses another
(`[uses]` in its project.toml at its commit) is built against it: the one it uses is checked first, and the build
against it is kept in the Store under the tree and the other's key, where the launch reads it and the line's build
of the same tree is never answered by it; `launch.stand_ins` names what each was built `against`. Outside a Work
and without `--with`, every line is the set's.

`wb play --driver <name> -- <arg>...` gives the driver arguments of this session's own: they go where its command
line has the word `{args}`, else after its last word, each one word as given (no shell reads them, and nothing in
them is filled), and they are recorded in `session.json` under `inputs.driver_args`, never in the template, so a
scenario name or a count needs no driver entry of its own. A world is matched by kind: an open session plays the
world of its world key whatever build wrote it, so a rebuild keeps the world you were standing in; it says `world:
reusing the one written by <sha> (this build is <sha>)` and records `world.writer_mismatch: true`, and the world is
then this build's. A tour matches the key and the writer build, and a measure always does; a launch's `world = "key"`
or `"writer"` names the rule for its open and tour sessions. `--fresh-world` and `--keep-world` are as before.

A session is reached by its id, which the play prints first (`session <id> (<kind>; wb session show <id>)`), from any
folder: `wb session` lists the sessions that run and the newest that ended (id, kind, instance, state, holder),
`wb session show <id>` reads its `session.json` in a few lines (what it plays, its world, a tour's progress, its
failure), `wb session console <id> "<line>"` sends the server a console line, `wb session send <id> <action> [<JSON>]`
sends the client's fixture one request and prints its answer (`--agent`: the client's drive agent), `wb session close
<id>` closes the game as a person closing it would, and `wb session keep <id> --reason <why>` keeps it. Underneath,
the session's `commands.txt` stays the transport: those verbs append the lines lab.run reads there, each in one
write, so lines from several programs at once never mix, and the requests of one session take turns on its channel.

An open session that nobody uses gives up the graphics card when somebody else waits for it. After a minute without
use it warns, and after two it closes its game as `wb session close` does: the server saves and stops by itself, the
world is kept, and the session ends `ok`. The rule (`wb_lab.idle`) keeps the card whenever it cannot tell:

- Only an open session on the hidden desktop whose `wb play` has no terminal can give up the card. A game on the
  person's own desktop, or one started from a terminal, never does; nor does one with `--debug`, one whose world cannot
  be kept, one whose player has not joined yet, or one a second player joined.
- A use is a line in `commands.txt`, a request to the fixture or the drive agent (until it is answered or its timeout
  passes; of requests that overlap, until the latest timeout), any `wb session` verb that names the session, `show`
  included, and `wb logs` of its play on the machine it runs on. Reading a file in the session folder leaves no trace,
  so it is none, and `wb job` is none because programs ask it again and again.
- The warning is in the play's output, and the next `show`, `console`, `send` or `hold` says it too. A taker that comes
  to a session idle for an hour still waits the whole minute between the warning and the close.
- `wb session hold <id>` keeps the card, used or not, until `wb session hold <id> --off` or the session's limit.
- Once it gave up the card, `session.json` says when, after how long and to whom under `released`, and every verb that
  would reach the game is refused with that, the kept world, and how to play it again.
- A client that does not end when it is asked is not killed for this: the session goes on and keeps the card.

`lab.send session=` and `drive.send session=` reach a session the same way through the daemon (`drive.send inbox=`
for a game Workbench did not start). `session.json` names its holder (pid, start time, host), so a session whose
process ended without closing it reads as `lost`, not running.
