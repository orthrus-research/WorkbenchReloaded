# Changelog

## Unreleased

- **A cancel is honoured at any moment of a job.** A cancel that came as a job's worker or host run was being started
  reached nobody: the job ran on until its grace period was over, or to its end. The core and the host runner now pass
  it on as soon as there is something to stop, start nothing for a job cancelled before that, and ask a host that did
  not take it again. A job cancelled as it was submitted, dispatched, quoted, quoted again or approved could also go
  on, or wait for a yes: it stays cancelled, and so does one cancelled as its inputs were digested when the daemon
  restarts. The children of a job quoted again end with it, and so does a child submitted as its parent ends. A result
  reported before a cancel cut the worker's clean-up short is kept, and so is one that is being recorded. A job
  cancelled as its inputs were digested could be started a second time and run to its end: a job now keeps its place
  until its end is recorded. A cancelled host run whose host goes away ends as cancelled, not as a lost host. The last
  event of a job is there as soon as the job reads as ended, so whoever follows it no longer misses that one.
- **A hidden desktop sees every window from its start.** A program that opened a window as soon as the desktop was
  there could stay unseen, for as long as the window was open: the compositor starts its X server for the first program
  that connects, and never looks for a window opened before it manages the display. A driver that expects no window
  could therefore pass although the game had drawn one. The desktop is now handed over once the compositor manages its
  X display, about 0.1 s later than before.
- **The test suites run side by side.** `tests/run_all.py`, and so the `core` and `modules` checks and `wb deploy`, runs
  8 suites at once (as many as the machine has cores, if fewer), the slowest started first. It runs the same suites and
  prints each one's output whole, in the same order as before. `--jobs N` sets the number; `--jobs 1` runs them one after
  another, as before.
- **The GPU lease rests 2 seconds after a clean end, not 15.** The next taker waits the short cooldown when the last
  holder said its game ended in order and the video memory is back to within 256 MiB of what the card held before that
  game. The wait stays 15 seconds before a measurement, a driver or a `wb gpu run --quiet`, after a crash, a kill, a
  cancel, a failure or a tour, and when the memory cannot be read or does not come back. A holder of an older release
  says nothing about its end, so 15 seconds follow it. A holder that died is now given the 15 seconds from the first
  look that found the lease free. Before, a waiter that came later took it at once, and one that was already waiting
  counted from its last look before the death, up to 5 seconds too early. This takes effect with the next deploy, which
  restarts the host runner.
- **An open session nobody uses gives up the graphics card.** An open session on the hidden desktop, played without a
  terminal, held the GPU lease until it was closed or reached its limit. When another play waits, it now warns after a
  minute without use and after two closes its game cleanly, with its world kept; `session.json` says to whom under
  `released`, and so does every later verb. A console line, a request until its answer, any `wb session` verb that names
  the session and `wb logs` of its play count as use. `wb session hold <id>` keeps it open, `--off` ends that. A game on
  the person's desktop or started from a terminal keeps the card as before, as does any session of which the rule cannot
  tell.
- **A driver may say it is functional, and then claims no quiet machine.** Every `--driver` play was treated as a
  measurement: it waited for the running jobs to end and held new ones back. A driver entry in `[launch.<name>.drivers]`
  with `functional = true` (it passes or fails, with no timing) now plays under the GPU lease alone, beside running
  jobs and without a daemon. A driver that says nothing claims quiet as before, and so does any driver the daemon runs.
- **A mirror can take the current files without the history.** With `[workspace.mirror.<name>] history = false`, `wb
  mirror` sends no landed commit: it makes one snapshot commit per moved line, with the line's files, the landed commit
  in a `Source-Commit` trailer, and the snapshot the mirror holds as its parent. The pre-push hook checks each snapshot
  against the landed commit it names and refuses every other branch, commit and tag there, for ungated projects too. A
  snapshot carries the `Co-authored-by` lines of the landed commit's own message, so who is credited there is credited
  on the mirror. The public Set goes first, in place of the Set, and a project whose `set.pin` names a public Set commit
  the mirror lacks is held back. `wb mirror <remote> --replace-history` (a lander's) replaces, once per branch, the
  history a mirror already holds, by a forced push with a lease on the exact commit it replaces; no other push is
  forced, and the old tip stays in the checkout under `refs/wb/kept`. A mirror that holds a landing ref, or exactly what
  the landing remote holds, is never forced, nor is one whose remote pushes to another URL than it is read from, a
  branch with a commit someone made on the public Set or on a snapshot, or anything from a shallow checkout; a push that
  failed counts as the one replacement unless the mirror shows that it did not arrive, and one run at a time replaces a
  branch. The hook deletes neither the branch nor a tag there. It knows the mirror by its remote's URLs, and with
  `[workspace.mirror.<name>] url` (its host, or the host with the first part of the path) also in a checkout that has no
  such remote. `wb public --reroot` starts the public Set's history again with one commit, once; every `set.pin` that
  names an older public commit must then be landed again. A GitHub release of a line targets the snapshot of its commit
  when the repository holds snapshots, and is refused when there is none. The default is `history = true`, and mirrors
  that keep their history work as before.
- **The push hook reads every source git can push.** A push whose source was typed with a space in it (`git push
  <remote> 'HEAD@{1 day ago}:refs/heads/x'`, `':/words:refs/heads/x'`) was neither scrubbed nor gated, on any remote.
  It is judged like any other now, and a line of git's that cannot be read refuses the push. The hook also reads the
  commits a push sends, whatever `refs/replace` or a grafts file shows in their place, and takes the names of this
  machine (its host name, `localhost`, `127.0.0.1`) for one host when it looks for a private forge.
- **A quiet play lends the GPU lease only to the jobs its claim waits for.** While `wb play --measure` or `--driver`
  waits for running jobs to end, it lets a lane inside one of those jobs take the lease first. It took a lane inside
  any host job for one of them, so a second quiet play inside another job could get the lease and claim a quiet
  machine while the first claim still stood, and an ordinary play there could play while the claim held new jobs up.
  The host runner now names the job on its worker's command line, and only a lane under a job the claim waits for is
  lent to. This takes effect with the next deploy, which restarts the host runner; the worker of an older one names no
  job, so a `wb gpu run` inside its job is not let go first.
- **A quiet play no longer holds every job up while it waits for the GPU lease.** `wb play --measure` and `--driver`
  claimed a quiet machine first and then waited for the lease behind other plays, so no new job started for as long as
  those played (over an hour and a half once). Such a play now takes the lease first, in its turn, and claims quiet
  only while it holds it: jobs wait for the jobs already running and for the session, never for another play's game. A
  running job that waits for the lease itself goes first, and the play keeps its place ahead of later plays; if
  another taker gets the lease or the daemon stops answering, the play hands quiet back and starts over at its old
  place. Other plays now wait while a measurement that holds the lease waits for running jobs to end. `wb gpu` shows
  a waiting lane that lets others go first. This takes effect with the next deploy, which restarts the host runner:
  one of an older release lets its job wait up to ten minutes for a lease lent to it.
- **The daemon no longer keeps a database connection for every thread that has ended.** Each API request, job and
  quote is served by its own thread, and each thread's SQLite connection stayed open until shutdown: after a day the
  daemon held 3.3 GB and 28,500 open files against a limit of 65536. A thread now closes its connection as it ends
  (`Database.release()`). A running daemon gets this with its next deploy.
- **The drive agent clicks and types in modded screens.** `drive.send` (and `wb session send --agent`) takes `move`
  (`x`, `y`), `press` (`key`, by its LWJGL name) and `type` (`text`) beside `click`, and the agent (`wbdrive` 0.3.0)
  gives all four to the game where its window's own events come in, so Forge's GUI input events fire and
  HadEnoughItems and ModularUI answer them. `click` keeps its fields and changes in three ways: it is a move, a press
  and a release instead of one call of the screen's own click method; it answers a few ticks later, with the screen
  open `after` it; and a point outside the screen is refused. On a Cleanroom without LWJGLY (0.6) `click` works as
  before and says `"direct": true`, and the other three are refused. `status` gives the open screen's `width` and
  `height`. A request whose input the game does not take within 10 seconds, or whose screen changes before it is
  through, ends with an error, and the rest of it is dropped.
- **`wb set show` reads a bare doctor.exempt glob.** set.json allows an entry that is only a path glob (every
  project's, with no reason) beside `{project, path, reason, since}` entries; the view took every entry for an object
  and stopped with an AttributeError at the first bare glob. It now reads them as the doctor and `wb land` do, and
  shows a bare glob as `evidence/**: every project's, with no reason`.
- **The cut after 0.1.0: the old names, flags and config keys are gone.** A name that was retired or a former name
  is now an unknown command like any other, answered with the names it is close to (`unknown command
  'ci.store-verify'. Did you mean store.verify? (wb ls ci lists the module)`); the answers that named a replacement
  are gone (`ci.hook`, `ci.actions`, `tools.actions`, `lab.gpu`, `lab.queue` and the other retired lab and vast
  commands). The `tools.*` aliases, `ci.store-*`, `ci.land` and `ci.reach` no longer run anything; job rows recorded
  under them are still found by the new name. `lab.freeze` and `lab.thaw` are removed with the old route's legacy
  code (`wb_lab.legacy`); `lab.turn` stays `internal` to `plan.run`. `wb show`, `wb wait` and `wb prune` are unknown
  verbs (`wb job`, `wb job --wait`, `wb gc`), `wb land` takes no old Set flags (`--hold`, `--drop-hold`, `--third`,
  `--doctor-exempt` and the platform forms: `wb set` edits the Set), `wb store <project>` is refused, naming its
  actions (`wb store show <project>`), and `ci.run` takes `checks=` alone (`workflow=` and `jobs=` are unknown
  parameters). The empty `tools` module stays as the home of the adapter other modules' commands run through, with
  no commands of its own. The machinery that counts an old name (`shim_use`, `/v1/shims`, `ctx.shim`, `wb doctor
  --migration`) stays for the next rename.
- **A retired config key is a load error.** A config that sets `[modules.ci]` `records`, `store` or `pin_cache`,
  `[modules.toolchain]` `pin_cache`, one of the ten retired `[modules.lab]` keys, `[modules.vast]` `templates` or
  `root`, or a project's `workflow` does not load: `wb` and the daemon refuse it with the file, the line, the key and
  what replaced it (`modules/ci.toml:1: modules.ci.records: this folder is <out>/ci/records, named once by [paths]
  out; remove the key`). `wb config show --local` still reads it, to list each such key, and exits 2. The old
  spellings of the out root (`[paths.roots.out]`) and a root's `container` are still read, with a warning.
- **The actions.toml route is gone.** A project's checks are its `project.toml`: a commit that carries only an
  `actions.toml` has no checks (the gate refuses it, `wb check` and `ci.run` answer that it has no project.toml), and
  `wb check` no longer answers that a commit predates the conversion. A project's `config` may still name a checks
  file in the engine's own format outright. `ci.run`, the gate, the reservation and the sandbox read `project.toml`
  alone.
- **`wb check` and the project runner see an edit made in the same tick as the index.** The tree they test is written
  from a copy of git's index, and the copy was younger than the index: a file edited to the same size within the tick
  in which git last wrote the index looked unchanged, and the check tested its old content. The copy now keeps the
  index's time.
- **A yes is never overwritten by the quote's expiry.** A quote approved in the moment it expired could be marked
  expired after the yes, and its job waited for ever. A yes to a quote already marked expired was refused and no new
  quote was made: it is now. A new quote takes the place of the approved one, so a restart does not take the old yes
  for the new price.
- **No job is left waiting for what will not come.** A yes is recorded whole or not at all; one that a stop had cut in
  half left its job waiting, and a restart takes it up now. A restart quotes a job again whose first quote was being
  made (or settles it as `environment` when its command is no longer active), interrupts one that was still being
  submitted (a retry with its idempotency key is a new job), and cancels the children of a cancelled child too. A job
  whose result cannot be stored settles as `environment` and says so, on a full disk once there is room again; it was
  left as running. A result the cache gave stays as it was given. A child that cannot be cancelled no longer keeps its
  parent from ending.
- **A worker that cannot be heard is stopped.** When what a worker said could not be taken in, its job ended and gave
  back its memory and locks while the worker went on. The worker is now stopped first. A log that cannot be written no
  longer fails a job, and neither does a file name that is not UTF-8.
- **A write that finds the database busy gives its lock back.** When another process held the database for longer than
  the wait, the daemon kept its own write lock, and every later write waited for ever.
- **The daemon outlives a full disk.** One failed write could end the loop that starts jobs, the one that makes
  scheduled jobs, or the one that expires quotes, until the daemon was restarted. Each goes on after a short wait now.
  A full disk could also stop the logs for good and keep a worker past its time from being killed. A job that gets no
  thread stays queued.
- **Two MCP sessions no longer share a caller.** Sessions whose names begin with the same 40 characters had one
  caller: a longer name is still cut to 40, and now ends in a digest of the whole. A client that gives no name, or
  none a caller can carry, was `mcp` with every other such client, even with `WB_SESSION` set: it is
  `mcp:client:<session>` now. A server without a session name was known by its process id alone, which a later server
  can be given again: its start time is added. Other callers stay as they were.
- **The scrub checks text it passed over.** A message, an author and a committer hold an address whatever its domain
  looks like (`Company.Com`, `company.zip`), and so does a file where the address stands in angle brackets. A coloured
  log or a Latin-1 text counted as binary and was skipped; both are read now. A drive path in its extended form (after
  two backslashes and a question mark) is a local path. The scrub stops with the reason when a setting is not a list
  of strings, which was read as its characters, or when the default rules file is there and cannot be read, which
  counted as no rules.

## 0.1.0

- **Primary names for the Store's and the Set's commands, duplicates retired, and every old name announces its end
  and is counted.** A manifest may file a command under another prefix with `primary = "store.verify"`: the
  registry, the listings and the job records use that name, and `<module>.<name>` becomes a former name that still
  runs it. `ci.store-verify`, `-refill`, `-export`, `-import` and `-platform` are now `store.verify`, `store.refill`,
  `store.export`, `store.import` and `store.platform`, and `ci.land` and `ci.reach` are `set.land` and `set.reach`
  (still `internal` to `wb land`); each stays a command of `ci`. A job submitted by a former name runs under the
  primary one and says `<old> is the old name of <new>: use <new>; this name is removed after 0.1.0` in its messages.
  What reads jobs by command name takes both names, so rows recorded before the rename are still found: `wb jobs
  --command`, a schedule's one-at-a-time check (a schedule may name a command by a former name too), the dispatcher,
  quotes after a restart; the host runner answers a routine by any of its names. `docs/commands.md` and the README
  list them in `store` and `set` sections that name the owning module, and the empty `tools` module has no row; `wb
  ls store` and the MCP `commands(module="store")` find them. Duplicates of another route retire: `ci.hook` answers
  `use wb setup --yes --repo <path>` (`ci.gate` still answers the stubs it wrote, and `wb setup --stubs` replaces
  them), `ci.actions` and `tools.actions` answer `use wb check`, and `lab.gpu` answers `use wb gpu`: `wb status` now
  names the card, its driver, memory and PCIe link and who holds the lease, as the host runner last saw them. `lab.turn`
  is `internal = "plan.run"`: a plan's turn still runs it, and a direct submit answers `use plan.run`. `lab.freeze`
  and `lab.thaw` are `listed = false` and still run by name. Every old name still served through 0.1.0 now ends its
  message `this name is removed after 0.1.0`: the retired command names, the former names (`tools.*`, `ci.store-*`,
  `ci.land`, `ci.reach`), `wb prune`, `wb show` and `wb wait` (now said on stderr), `wb land`'s old Set flags, `wb
  store <project>`, `ci.run`'s `workflow=` and `jobs=`, and the old config keys (`wb.config.deprecations`, which now
  also names the retired `[modules.lab]` and `[modules.vast]` keys and a project's `workflow`). The daemon counts each
  use by name, caller and day (core migration 10, table `shim_use`; `POST /v1/shims` for an old verb or flag the CLI
  served, `GET /v1/shims?days=30`; a module counts its own with `ctx.shim`), and `wb doctor --migration` lists each
  one used in the last 30 days, as `ci.store-refill: 3 uses, last by <caller> on <day>` with what replaces it: the
  cut after 0.1.0 waits until that is empty. Nothing is removed yet. `WB_SHIM_COUNT=0` counts nothing (the test
  suites set it). Hints that named `wb show <job>` now name `wb job <job>`.

- **A mirror can follow landings (built, off by default).** A mirror is declared to follow with
  `[workspace.mirror.<name>] follow = true` (the table lists the mirror as `[workspace] mirrors` does, and that list
  stays valid; the landing remote is still refused as a mirror). Every landing whose Set moves then owes that mirror a
  step `mirror:<name>` in its landing record, beside `copy` and `public`: once the landing's branches are on the
  landing remote, the lines of the projects it moved (as the Set records them then), its tag on each landed commit
  and the Set are carried there as `wb mirror` carries them (fast-forward only, scrubbed first, the Set held back
  while the mirror lacks a line), with the mirror remote's own credentials and never the landing token. A push the
  mirror refuses leaves the landing landed and the step owed: the next `wb land`, or a full `wb mirror <name>` (no
  project names, no `--dry`), runs it again, and a step owed to a mirror that no longer follows is dropped. `wb
  status` says `mirror <name>: N landings behind` (`mirrors_behind` in `--json`). No mirror follows by default, the
  example only comments the table with `follow = false`, and whether a mirror on a public forge follows is the
  owner's decision.
- **Sessions as a handle, a driver's own arguments, and an open session's world kept across rebuilds.** `wb
  session` is a new verb that reaches a game session by its id: `wb session` lists the running sessions and the
  newest ten that ended (id, kind, instance, state, holder; `--all` every one), `wb session show ID` reads its
  `session.json` in a few lines (what it plays, its world, a tour's progress, its failure), `wb session console ID
  "<line>"` sends the server a console line, `wb session send ID [--agent] ACTION [JSON]` sends the client's fixture
  (or with `--agent` its drive agent) one request and prints the answer, `wb session close ID` closes an open
  session's game as a person closing it would, and `wb session keep ID --reason R` keeps it (lab.keep). The session's
  `commands.txt` stays the transport: those verbs append the lines lab.run already reads there, each in one write,
  so lines from several programs at once never mix. A session's channel now links a request in instead of renaming
  it over, so of two senders that found it free one writes and the other waits its turn: requests from lab.send,
  `wb session send` and an open session's own lines take turns and never replace one another (before, two at once
  could lose one). `drive.send` takes `session=` (the session's client inbox, `<instance>/client/wb-inbox`) beside
  `inbox=`, which stays for a game Workbench did not start; `lab.send session=` already did. `session.json` names its
  `holder` (pid, start time, host), so a session whose process ended without closing it reads as `lost`, not running,
  and a tour records its `progress` view by view. `wb play` prints `session <id> (<kind>; wb session show <id>)` and
  the folder in place of the bare `commands` path, and an MCP `cli` answer for a running play names the `session`
  calls that reach it instead of a file to append to; `session` is a verb `cli` runs. `wb play --driver NAME -- ARG...`
  passes the words after `--` to `lab.run` as `driver_args`: they go where the driver's command has the word `{args}`,
  else after its last word, each one word as given (no shell, nothing in them filled), and are recorded under
  `inputs.driver_args`, never in the template's key; `lab.resolve` refuses `{args}` inside a longer word. An open
  session now matches its world by the world key alone: it plays a world of its key whatever build wrote it, says
  `world: reusing the one written by <sha> (this build is <sha>)` and records `world.writer_mismatch: true` (with
  `written_by` and `match`), and the world is then marked and kept as this build's. A tour still needs the key and
  the writer, and a measure always does; a launch's `world = "key" | "writer"` (inherited from its base launch) names
  the rule for its open and tour sessions. `--fresh-world` and `--keep-world` are unchanged. A `[launch.<name>]`
  that names `world` is refused by a release from before this one, which refuses unknown keys.

- **`wb set` edits the Set, and `wb store` names its action first.** `wb land` lands commits; the Set's other edits
  are a verb of their own, each one landing through the same Lander (lock `set`, the Set gate, the consumers it
  reaches checked, one Set commit): `wb set show` (also a bare `wb set`: the lines, holds, third entries, platform,
  `doctor.exempt` entries and open landings; `--json` gives the head's set.json), `wb set hold add
  <project>[:<artifact>][@<consumer>] <ref> --file --source --reason` (the ref read in the project's repository),
  `wb set hold drop <name>...`, `wb set third add <name> <file> --source --licence --reason [--mod-id]` or `wb set
  third add <name> <group:artifact:version> --repository <url> --sha256 KIND[:CLASSIFIER]=SHA256...`, `wb set
  platform <key>=<value>...` and `wb set doctor-exempt add|drop <project>:<glob>... [--reason]`. Each is a lander's
  where `[modules.ci] landers` is set, and `--dry` validates and publishes nothing; a caller the list does not hold is
  refused every edit, a dry one too, before anything is seeded (`a dry landing by a non-lander takes project targets
  only; wb set hold add changes the Store or the Set`). A third entry's JAR goes in by `wb store add`'s seeding step,
  with the reason given, then into its drop folder (`<out>/third/<name>/`), replacing a JAR there whose bytes the
  Store holds seeded and refusing one it does not; `set.land` keeps a seeding note already written instead of
  rewriting its reason. `wb land --hold`, `--drop-hold`, `--third`, `--doctor-exempt`, `--doctor-unexempt` and
  `platform.<key>=<value>` still work through 0.1.0, are left out of `wb land --help`, and each says on stderr what it
  is now (`wb land --hold is now: wb set hold add ...`). `wb store` takes `show [<project>] [<ref>]` (the default),
  `path <project> <ref> <artifact>` and `add <file> --as --source --reason`; another first word is still read as a
  project through 0.1.0, with `wb store <project> is now: wb store show <project>`, and a project named `add` or
  `path` is warned of and shown by `wb store show <name>`. `set` joins the verbs the MCP `cli` tool runs, and
  `tools/vocabulary.py` now checks the help of a verb's own verbs (`wb set hold add`) too.
- **`wb restart` drains.** `wb restart` is a deploy's drain and restart alone: it holds new root jobs, waits
  `--wait` (default 10m) for the running ones, then restarts the daemon and the host runner on the release already
  in service. No gate, no image build, no new release, and the hooks keep pointing where they did; a job still
  running after the wait stops it, and the drain is lifted. `wb restart --now` skips the drain and names the running
  jobs the restart cuts (it used to cut them silently). Each restart adds one line under `restarts` in the deploy
  record (`deploys.json`): the release, its commit, `--now`, the jobs cut and any problem. `wb config reload` now says
  a fixed key `changed, which needs wb restart (it drains running jobs first); nothing was reloaded`, and `wb config
  reload --restart` does that restart. The MCP server's `cli` still refuses `restart`, and `config reload --restart`
  with it. `wb restart` is no longer a retired word in `docs/vocabulary.md`.

- **The doctor in two reports, and hook stubs kept current.** `wb doctor` is a new verb that reports this machine's
  health alone, each finding with its fix: hook stubs Workbench wrote that are not the current stub, a stuck lane or
  a lease held past its turn (and a lease file the config cannot name), the machine's config not resolving and every
  old key it still sets, the daemon not answering, a host runner it cannot reach or that runs another commit, a
  stalled job and a module's failed start-up hook. It exits 1 only on one of those. `wb status --doctor` is the same
  report. The old-route sweep it used to give (pins, `WB_PIN_CACHE`, `sourceCommit`, refresh tasks and schedules, pin
  files, sibling commits, the old lease route) is `wb doctor --migration`, which needs no daemon. Sibling commits are
  no longer looked for in prose (`*.md`, `*.markdown`, `*.mdx`, `*.rst`, `*.adoc`), where a SHA cites and pins
  nothing; `--prose` looks there too. A project exempts its own paths in its `project.toml`, `[doctor] exempt = [{ glob
  = "...", reason = "..." }]`, read at the commit the sweep reads, so an exemption travels with the project's pull
  request instead of a Set landing; the Set's `doctor.exempt` stays, for entries every project shares (`'*'`) and
  those already landed. A `project.toml` with a `[doctor]` table is refused by a release from before this one, which
  refuses unknown keys: add one only once this release is in service. `wb setup --stubs` rewrites only the hook stubs
  Workbench wrote (wb setup's, and `ci.hook`'s pre-push) whose text is not the current stub, and touches nothing else:
  no other hook, no backup, no config. `wb deploy` runs it with the new release's CLI right after it points `wb.cli`
  at the release, and says `hooks: 3 stubs refreshed in <repo>, 1 in <repo>`; a release without `--stubs` (an undo to
  an older one) is said and does not fail the deploy.

- **Dry landings for anyone, and a landing's plumbing kept to `wb land`.** `wb land --dry` is open to anyone where
  `[modules.ci] landers` is set, since it moves no ref and publishes nothing; a real landing stays a lander's and
  fails closed. A dry landing by someone the list does not hold fetches, leaves any open landing to a lander and says
  it is open (it finishes nothing), reads no landing token, takes project targets only (`set=<ref>`, `--hold`,
  `--drop-hold`, `--third`, `platform.<key>`, `--doctor-exempt` and `--doctor-unexempt` are refused: `a dry landing
  by a non-lander takes project targets only; <flag> changes the Store or the Set`), runs the scrub, the checks and
  `set.reach`, and ends with the exact command to hand over: `validated. Hand it to <lander>: wb land
  <project>=<full sha> ...` (also `handoff` in `--json`). Every dry landing, a lander's too, now runs `set.land
  dry=true`, which answers the composed set.json, commit message and what it reached in its data, writes no landing
  record and gives lock `set` back as it ends; before, it wrote a record the client then moved to abandoned.
  `set.land` itself refuses a landing that is not dry when `[modules.ci] landers` is set and does not hold the caller
  `wb land` sends (`only <names> may land on this machine`): a second guard behind the client's, which trusts the
  name it is sent. `set.land`, `set.reach` and `release.land-copy` are `internal = "land"`: left out of the
  listings, and refused unless `wb land` submits them, so `wb run release.land-copy` by hand is refused too (a copy
  still due runs at the next `wb land`).
- **Works and worktrees another tool owns.** `[workspace] external` (machine config, `~` allowed, default none;
  nothing is read from the environment) lists folders whose worktrees another tool made and removes, such as
  `~/workspaces`. `wb work adopt` refuses a path under one, `<path> is under <root>, which another tool manages;
  use: wb work link <path>`, where it used to `git worktree move` it out from under that tool. `wb work link [--as
  NAME] PATH...` joins existing worktrees to a Work where they are: the Work you stand in (in place or linked), or the
  one `--as` names, made with its `.set` at the head when it is new. Every path is checked before anything is written
  (a registered project's linked worktree, not a main checkout nor a Work's own member, one per project per Work, not
  linked to another Work), and the machine needs a Set. Each linked worktree's `.set` becomes a reference, `{"work":
  "<the Work's folder>"}`, kept out of git status as any `.set` is, which `setwork.find()` follows to the Work's own
  `.set`; that file lists its linked members under `linked`, and `wb work sync` and a landing keep the list. A
  reference whose Work is gone, or no longer lists it, is refused with the fix (`wb work link --as <work> <path>`, or
  `wb work unlink <path>`), never passed over for a `.set` further up. `wb work unlink PATH` takes one out, its
  `.set` becoming one of its own at the Work's revision so nothing moves; the path of a worktree its tool has removed
  is dropped from the Work that lists it. One `setwork.members()` gives a Work's members in place and linked, for
  `wb work` and for the play's stand-ins, so a linked member stands in as one in place does; `wb work add` works from
  a linked worktree too. `wb work finish` and `sweep` name each linked member, `linked: <path> (remove it with the
  tool that made it)`, and leave it; the Work's folder stays while one is linked, and a linked worktree that is gone
  is dropped from the list at the next finish. Turning `external` on for this machine is a config step after landing.
- **Quiet plays, and lanes that clear themselves.** `wb play --measure` and `--driver` now get the quiet machine
  a daemon measurement gets. Once built, the play waits until the GPU lease looks free (claiming nothing), then
  claims quiet through its activity (a beat makes `p_...` quiet and waiting; `POST /v1/activities` and `.../beat`
  take `quiet` and `parent`) and waits for the grant, printing `waiting for a quiet machine: 2 jobs still running
  (j_..., j_...)`, and only then takes the lease, so it never holds the lease while it waits for quiet. The
  scheduler starts no new root job on this machine while a claim waits or holds (`quiet: play p_... is a
  measurement`; a running job's descendants still start), grants one claim at a time once no job runs here but the
  claim's parent job (`WB_JOB`) and that job's ancestors, holds quiet jobs back from a granted claim, and records in
  the claim's `overlapped` each job that starts under it; a claim that beats back from `lost` holds again and records
  what ran meanwhile, and its answer says `revived`. A waiting claim's answer names `waiting_on` (the jobs) and
  `held_by` (the claim that holds). Without a daemon such a play is refused: `cannot claim a quiet machine: the
  daemon is not reachable (wb up)`. `session.json` gains `quiet: {held, by, waited_s, overlapped}` (`by` is `play`
  or `scheduler`); a measure that a job overlapped or whose claim was lost is a finding and not evidence.
  `lease.acquire()` takes `quiet` and records it in the lane and the lease's owner, so `wb gpu` shows a quiet
  holder. Lanes record `pid_started`, the holder's start time; a lane marked running whose holder is gone (or whose
  pid is another process's now) is cleared whenever the lanes are read, with `cleared lane <name>: its holder (pid
  N) is gone` (a lane without `pid_started`, from an older release, only when its pid is not alive at all). `wb gpu
  stuck` keeps a holder alive but silent and a lease held past its limit. Quiet covers only what Workbench starts:
  an IDE or a build by hand is not held back.
- **The checks surface: check names, run-again flags, and which HEAD.** `ci.run` takes the checks to run as
  `checks=[...]` (empty: the gate list), as `ci.host-run` and `ci.sandbox-run` already did; `workflow=` and
  `jobs=` are its old names, accepted through 0.1.0 with a warning in the job's messages, and giving both forms at
  once is a usage error. `wb check` sends `checks`, and its help says "check names (default: the project's gate
  list)". `wb check --again` (`if_needed=false`), `--cold` and `--keep-going` go to both `ci.run` and
  `ci.host-run`. `ci.host-run` gains `cold`: the host route has caches to bypass (earlier passes and the engine's
  input cache, and the Gradle build cache the cold init script turns off), so a cold host run passes the engine
  `--no-cache`, sets `WB_COLD` for its steps and takes its GPU turn even for checks that passed before. `ci.status`
  takes `checkout=<folder>`, a linked worktree of the project's repository, and resolves `commit` (HEAD by default)
  there instead of in the registered checkout; its answer starts `HEAD of <folder> is <sha>`, naming the folder it
  read. `wb check --status` asks it for the worktree you stand in and runs nothing. The README's "Writing jobs for
  Workbench" is now "Writing checks for Workbench", around `project.toml`, checks, the gate list and `[uses]`;
  `WB_PIN_CACHE` is said once to be a retired name that the doctor reports. docs/vocabulary.md no longer keeps
  `workflow` or the jobs-file sense of `job` in `wb check`.
- **One job identity for jobs, verbs and plays.** A verb's keeper (`v_...`, `wb.verbs`) and a play (`p_...`, now
  printed and known) register with the daemon's activities when they start, beat every 10 s from a thread of their
  own (a fresh client each time, so a new token at `wb up` is no matter; a refused beat is tried again, and one the
  daemon has forgotten is registered again) and end with their exit code, `stopped` with why when cancelled or past
  a limit. The keeper's folder stays its working store. A play records its session, `gpu` and a note, and when the
  daemon does not answer it runs anyway and says once `the daemon is not reachable: this play is not listed in wb
  jobs`. `wb jobs` is one table with a `KIND` column (`job`, `verb`, `play`) and `--kind job|verb|play`; a job state
  lists only jobs, a verb's or play's (`waiting`, `ended`, `stopped`, `lost`) only those, and a lost row is listed
  for a day. `wb status` says `running: 2 jobs, 1 verb, 1 play`. `wb job [ID] [--wait DURATION]` is the one verb for
  any id (`--wait` alone waits until it ends); `wb show` and `wb wait` remain as its aliases, left out of `wb --help`,
  and every hint says `wb job`. `wb cancel v_.../p_...` signals the recorded pid after checking its start time,
  closing a play's open session through `session close` first; from another host, or once the pid is gone, nothing
  is signalled and the answer says where it can be stopped. `wb logs v_...` prints the keeper's output, `wb logs
  p_...` the session's consoles, and an unknown id is a usage error: `no job, verb or play has the id <id>`. The MCP
  tools `job`, `jobs`, `logs` and `cancel` read activities from the daemon (a verb's folder on this host still says
  first-hand how it stands, with no daemon too) and `jobs` takes `kind`. One list, `wb.mcp.CLI_VERBS`, is the verbs
  `cli` runs: the server's instructions, the tool's description and the start skill's generated section
  (`tools/command_tables.py`) name it, and `cli` now refuses every other verb, pointing at the tool that serves it
  (`jobs`, `job`, `logs`, ...) or saying why. A refused request's HTTP error is closed once read.
- **Renting in one call.** `vast.rent` takes `gpu=<card>` with `offer` now optional: its quote picks the card's
  cheapest offer at or below `max_dph` that fits the bundle (effective cores, memory, priced for its disk) and pins
  that offer, its host and its price, so an approval is of one exact thing. At run time an offer that is gone, no
  longer fits or is dearer than quoted is a new quote for the cheapest match then (`ctx.requote`, as a price rise
  already was); nothing is rented on a quote the person has not approved. `offer=` works as before, and with `gpu=`
  beside it the offer is looked up under that card. The host verb `wb rent [project][@set|@head][:launch] --tour T
  --gpu "RTX 3060" --max-dph 0.30 [--cap 90m] [--disk N] [--with P=REF]` resolves the launch as `wb play` does,
  then submits `vast.bundle-launch` (on the host), `vast.bundle-check` and `vast.rent gpu= max_dph=`, and stops at
  the quote with exit code 6 and the `wb approve` line; a step that does not pass stops it before anything is
  quoted, and a `--cap` without its unit is refused. `rent` is in `wb.mcp.CLI_VERBS`, so the MCP tool `cli` runs it, and the `spend`
  skill says how to use it.

- **Activities, plumbing kept out of the listings, and a nearest name for a typo.** The daemon keeps a record of
  host-side work that is no job (core migration 9, table `activity`): a verb's keeper (`v_...`) or a play (`p_...`)
  registers under the id it made (`POST /v1/activities`, 409 on a known id), beats
  (`POST /v1/activities/<id>/beat`, which may say `waiting` or `running` and a note, and answers with the row) and
  ends (`POST /v1/activities/<id>/end` with `code`, `why`, and `ended` or `stopped`). `GET /v1/activities` lists
  them by `state`, `kind` and `caller`, `GET /v1/activities/<id>` shows one, and `/v1/health` counts the running
  ones (`activities`). Liveness is the heartbeat alone: a waiting or running activity that has not beaten for 60 s is
  marked `lost`, and a beat brings it back. Nothing registers yet; the verbs and plays that will are to come. A
  manifest may mark a command `listed = false`: `wb ls`, `GET /v1/commands`, the MCP tool `commands` and the
  generated tables leave it out, it still runs by name, and `wb ls --all` (`commands(all=true)`, `?all=1`) shows it;
  docs/commands.md lists such commands in one Plumbing table at its end. Every `selftest.*` command, `ci.gate` (old
  hook stubs call it) and `github.runner` (a schedule calls it) are unlisted. `internal = "<owner>"` (a verb such
  as `land`, or a command such as `plan.run`) makes a command another's plumbing: unlisted, and a submit that comes
  neither from that verb (the client's `submit(verb=...)`, sent as `X-Wb-Verb`) nor from a job of that command is
  refused, naming what to use. An unknown command's refusal names the closest names and
  former names, and where to list the module: `unknown command 'ci.stats'. Did you mean ci.status? (wb ls ci lists
  the module)`, said as `commands(module="ci")` to an MCP client.

- **Release status in one call.** `release.status project=<name> version=<version>` reads the record
  `release.ship` keeps of that version (`<store>/releases/<project>/<version>.json`) and asks every channel in it, and
  every channel the project names, what it holds now: one row per channel with `channel`, `state` (`held`,
  `absent`, `unanswered`, `unknown`), `url`, `checked`, and what the record says (`done`, `publishing`, `failed`,
  `not attempted`), with the recorded files it still holds with their recorded bytes. A done channel that holds
  nothing, other bytes or fewer files now is a finding, and so is a channel that cannot be asked. With no record it
  answers `no release of <name> <version> is recorded; name channel= to ask one channel`; `channel=` narrows to one
  channel and stays valid without a record (a forgejo or github channel is then asked by the recorded release's
  tag when no `tag=` is given), and `channel=` alone answers as before, with its row added. `release.publish` is
  described as the one-channel manual form.

- **One release to every channel.** `release.ship project=<name> version=<version> [notes=<file>]` releases a
  version of a project to every channel `[modules.release.projects.<name>]` names, on one yes: the Store bytes the Set
  head's line names, each channel's artifacts and rules configured once. Before any quote it refuses a version that
  does not match the project's `version` pattern, a line whose files carry another version (naming it), files that
  break a channel's rules, and a version any channel holds (a Forgejo or GitHub release, a Forgejo tag without one at
  any commit, files or a `maven-metadata.xml` entry in the mirror or a Maven repository, a Central publication). One
  quote covers every channel's plan; after the yes each channel is asked again, published in order and read back,
  and the release's record (`<store>/releases/<project>/<version>.json`) keeps each channel's state. A release that
  stops is called again with the same version: it keeps the record's set revision, quotes only the channels not done
  and never publishes to a done one again. `release.publish`, `release.check` and `release.status` are unchanged.

- **Releases on Forgejo.** `release.publish` has a channel kind `forgejo`: a release on a Forgejo (or Gitea) server
  through `/api/v1`, made as a `github` one is (tag, name, notes, a prerelease for `beta` and `alpha`, a draft for
  `visibility = "draft"`, the tag made at `commit` or, with `set=`, at the line's commit), each file attached in the
  multipart field `attachment`. `base_url` is the server's root and the token goes only there, as
  `Authorization: token`. Forgejo keeps no digest of an attachment, so each file is read back by its uuid and hashed
  (`readback`, on by default), and the receipt and `release.status` compare by SHA-256. The pre-check refuses a
  version whose release exists, drafts included, or whose tag exists at another commit than the one given.
- **A tree built under two sets.** A build whose bytes depend on the set (a manifest naming the platform's digest)
  gives one tree other files under another set. The Store's index entry of a tree now keeps each build under the set
  identity it ran under (`builds`, with the set revisions it was seen under), beside the first build's `artifacts`,
  which stay as they were; two builds that differ under two identities are no `disagreements` entry, and under one
  they still are. `wb land` reads a landed line's files under the key the new set gives (producers before their
  consumers), the set `set.land` checks the pass records under, so a change to the Set's files that moves
  `platform.logic` no longer refuses a project landing with it because "the Store and the pass records disagree".
  `lab.resolve` takes a tree's build under the set it resolves against, `store.verify` rebuilds against the set the
  first build ran under while its export is kept and compares with the build under the rebuild's identity,
  `ci.store-export` and `ci.store-import` carry every build, and `wb store` lists another set's build. An index entry
  written before is read as it always was.
- **A history replaced by a new root.** `wb land --reroot <project>=<ref> ...` lands, in one Set commit, projects
  whose histories were squashed onto new roots, or rewritten above an unchanged root, holding the same trees: each
  commit's tree must equal its line's and must not descend from it (shared older history is accepted), no gate
  check, `set.reach` or pass is asked for, and only the lines' commit fields change (every artifact's SHA-256, file,
  glob and check stays). It never forces a branch, and nothing else lands with it.
  `[modules.ci.projects.<name>] root` names the new history's first commit, and the pre-push hook then refuses, to
  any remote, gated or not, every pushed commit that does not descend from it or that reaches another root, so a
  branch cut from the old history cannot publish it again; a repository without that root is refused until it
  fetches it, and a `root` that is not a full 40-hex commit id refuses every push of its project and says so.
- **The public Set.** `[workspace.public]` names a repository that carries a derived copy of the Set for a public
  host: only the lines it lists (with the urls it gives them), no holds, only those projects' `doctor.exempt` entries
  (with the reasons it gives them), only the third entries those lines' `project.toml` names, no top-level key but
  `schema`, `projects`, `third`, `platform` and `doctor`, and its own copies of the paths `own` lists. `wb land`
  brings it to the Set's head after each Set move, one commit on the previous one when what it carries changed,
  recorded on the landing and run again by the next landing when it fails; `wb public` does it by hand. A commit
  naming another project, a private URL (a third entry's free text included), a `forbid` word anywhere in its tree
  (contents or paths), message or identity, or a scrub finding is refused before its branch moves. With a public Set
  kept, `wb mirror` never carries the Set itself.
- **Job records leave the state database.** `wb gc` has two daemon classes, both unattended: `jobs.events` drops the
  event log of jobs that settled more than `[core.retention] days` ago, and `jobs.records` the whole record (the job,
  its events, quotes, approvals, artifact rows and cache entry) after `[core.retention] records` days (180 by
  default, never fewer than `days`). An item is one day of settled jobs. A job with a pinned artifact, one a module's
  table names (the ledger's), one whose parent or child has not ended and a spending job (one with a quote) stay: a
  spending job's quotes and approvals are kept forever, though its events still go after `days`. The listing reads
  what stays inside the removal's one transaction, so a pin or link made after the list stops that job's removal, and
  a removal reads the jobs once however many days it covers. `jobs.scratch` also lists a `state/jobs` folder no job
  record names, untouched for `days`. The dispatcher's index is `job_state` on (state, submitted), which its
  `state = 'queued'` query uses; the partial `job_active` it never used is gone.
- Listing jobs reads every envelope in a fixed number of queries, the state database has indexes for the jobs not
  yet ended, parents, listings and retention, and the dispatcher reads the queue and runs memory sizers outside its
  lock, deciding under it as before. Two submits racing on one idempotency key get one job.
- A deterministic command's cache key covers its toolchain: the worker interpreter's Python packages, the build of
  each JDK and the bytes of each binary the command requires. A change to any is a cache miss.
- `orthrus_tools` is a package of Workbench's distribution and reached through one list of import roots
  (`wb.platform.CODE_ROOTS`); no module edits `sys.path` for the tree. The vendored `orthrus-*` console scripts are
  retired; `python -m orthrus_tools` stays.
- **Untested deployments are refused unless a machine opts in.** `wb up` on rootless Docker, Podman or Docker Desktop,
  and `wb host install --yes` for a server's units and headless display, say which part has never run end to end and
  stop, unless `[core.deployment] untested = true`. `tests/test_linux_smoke.py` (the host check `smoke`) runs the
  tested path end to end: an instance of its own on Docker as root, the host runner, a self-test in each and the
  GPU lease.
- The Python client (`wb`, `wb.client`, `wb.types`, `wb.config`) uses the standard library only and runs from
  `sdk/python` alone; the CLI names its checkout's commit to it. A module manifest's `[module] uses` names the
  modules whose code it imports as a library, which decides no activation; every cross-module import is declared.
- **Each MCP session is its own caller.** Every session of one client submitted as `mcp:<client>`, so
  `jobs(mine=true)` and `job()` with no id read other sessions' jobs, and a Set label written through `cli` named
  the client alone. The caller is now `mcp:<client>:<session>`, the session being `WB_SESSION` when the
  client's environment sets it, else the variable `[mcp] session_env` in machine config names (none by default),
  else the server's process id (kept through a swap onto a new release); a server
  that takes over from a release with the shared caller gives it its session. The `jobs` and `job` tool text says
  what `mine` means, and `status()` names the caller.
- **`status()` names the MCP server's own release**, and whether a deploy has put another in service since. After
  the server swaps onto a new release, the first answer carries `wb: this server moved from release A to B after a
  deploy` as a content item of its own, and `status()` goes on saying it moved.
- **The by-hand approve answer no longer ends with `approve(job=..., quote=...)`.** When the client cannot ask the
  person, or answers by itself, the quoted envelope ends with the `wb approve JOB --quote Q` line the person runs.
- **Usage errors through MCP name the tools.** `run` refuses a parameter the command does not take before a job
  record is made, a `usage` answer's fix says `describe(command=...)` instead of `wb help ...`, and it no longer
  points at `logs`.
- **Shorter answers, and hints that point at the fix.** `wb gc` prints one line per class (how many items, their
  size, one example), then the digest and the line that removes the list; `wb gc --list` (or `--json`) gives every
  item and why it may go, where the default used to run to hundreds of lines. `jobs` (and `wb jobs`) leaves out a
  schedule's rounds that found nothing to do (settled `ok` with `data.idle`, as `github.runner` now says when the
  gate has no run for it) and counts them under the list; `all=true` (`--all`) or naming the command shows them.
  `wb store path` given an artifact name the Store does not hold at that commit lists the names it does hold, and
  says to run checks only when the commit has nothing in the Store. `wb status --doctor` names a finding the landed
  commit and the tip both carry once, naming both; in Workbench's own tree it no longer reads `WB_PIN_CACHE` and
  `sourceCommit`, which are Workbench's own names there; and it names each repository whose Workbench hook stubs an
  older `wb setup` wrote, as `wb setup --report` now does too (`wb setup --yes` rewrites them): those older stubs
  still say to commit with `--no-verify`. The `orthrus-tools actions gate` hook and its docs no longer say it skips
  the hook: they say to fix what the gate names or ask the owner. `wb land --help` says `--dry` is for handing a
  branch to someone else to land, or when asked, and not a step before every landing. The push notes no longer read
  "Workbench: workbench: ..." for Workbench's own pushes: they say "every pushed commit of <project> has passed ..."
  and "<branch> of <project> goes to the private forge ...".
- **A driver can start only a dedicated server.** `[launch.<name>.drivers.<driver>]` takes `expect = "server"` with
  `pass`, the pattern of the result line the driver prints when it passed; like `expect = "refused"`, it runs only
  with `desktop=hidden`. No window of the client and that line settle `ok`; a window, or no such line, is a finding,
  and `session.json` records both under `server_only`. lab.resolve refuses `expect = "server"` without `pass` (and
  `pass` without it), and a `pass` that is not a regular expression.
- **Two plays of one launch no longer race on its instance.** lab.build and lab.run hold the instance's name (an OS
  lock, `.<name>.lock` beside the instances, freed when its holder dies), and `wb play` holds it from before the build
  to the session's end. A second play of the same instance is refused at once, naming the play that holds it and
  saying to play again once it ends or to pass `--name`, where it used to end in a traceback (`StoreError: ... already
  exists`) or run on an instance the other play rebuilt.
- `wb play` through `wb mcp` stays readable. An open or tour session whose output is not a terminal leaves the game's
  consoles in the session folder (`server-console.log`, `client-console.log`) and prints only its `wb:` lines; a
  terminal still sees them streamed. A verb's answer keeps its first lines (a play's job, launch, instance, session
  and commands file) beside the end of a long output, and a running open session's answer ends with the
  `commands.txt` to append `session close` to.
- A play waiting for the GPU says the lease's cooldown once per hand-over, not once a second.
- `wb play --from <launch.json> --driver <name>` runs the driver from the launch's tree exported from the project's
  repository (once per tree, under the lab home's `driver-trees/`) when no worktree at the launch's commit is where
  you stand, so the `--from` that a refusal suggests now works for drivers. A play outside the project's worktrees
  with its checkout off the line is refused naming only the routes that work there: a worktree at the line,
  `<project>@head:<launch>` only when the checkout is at the head's line, and `--from`.
- The set line names the `.set` file it read: `set <rev> (<file>, N behind)` in `wb play`, and `read from <file>` in
  the line every verb prints, where it said "this folder" of a file found elsewhere.
- A driver session that is cancelled (a cancel, or Ctrl+C) is recorded `cancelled`, not `failed`, and no finding is
  made about the windows it did not get to draw.
- **Machine config can name who lands, and the credential a landing pushes with.** With `[modules.ci] landers`
  set, `wb land` (a dry one too) runs `[modules.ci] lander_command` and goes on only for a name the list holds; a
  command that is missing, fails, times out or prints nothing refuses it, before anything is fetched, checked or
  pushed, and says to open a pull request and hand the landing to a lander. `wb work sync` finishes or cleans up an
  open landing only for a lander, and tells anyone else which landings are open. With
  `[modules.ci] landing_token_file` (and `landing_user`) set, every push a landing makes to the landing remote
  (landing refs, the rehearsal, the Set's main, set-named branches, tags, ref deletions) and the forge calls that
  mark its pull requests merged authenticate as that account: the token goes to git as an HTTP header in its
  environment with every credential helper cleared, so a refused token never falls back to the caller's own
  credential, and a named file that is missing or empty refuses the landing. Before the Set moves, a landing asks
  a Forgejo remote whether its credential may push each set-named branch and the Set's main (Forgejo's
  `user_can_push`), since `git push --dry-run` never meets branch protection; a branch it may not push ends the
  landing with nothing moved. Unset, nothing changes: anyone lands, with their own credential.
- **`wb mirror <remote>` carries landed commits to a mirror, switched off until machine config lists one.** For each
  project the Set has a line for, it fast-forwards the mirror's set-named branch to exactly the commit the Set
  records, then the Set's own main (from its home, else its registered checkout), after scrubbing every commit the
  push would carry, whether or not a hook scrubs that checkout's pushes. It never forces, never sends another commit,
  and sends a tag only with `--tag`, where the landing remote has that tag on the landed commit. A mirror branch ahead
  of its line or diverged from it is refused and left as it is, and the Set is held back until the mirror holds the
  line of every project whose checkout has that remote (a project whose checkout has none is not on the mirror: it
  is skipped and holds nothing back); `--dry` scrubs and rehearses and sends nothing; project names limit it. `[workspace] mirrors` lists the remotes it may carry to, by
  name; the default and the example list none, the landing remote is refused as a mirror, and an unlisted remote is
  refused with nothing sent. The pre-push hook takes the Set-recorded commit on a set-named branch (the Set's head on
  its main) when git pushes to a listed mirror as a fast-forward, so the push needs no `--no-verify`; a forced push
  of it that would rewind the mirror, any other commit there, and that commit on an unlisted remote are refused.
- The MCP server follows a deploy. Once the daemon refuses its jobs as another release's, it starts the release in
  service's `wb mcp` in its own place on the same pipes, and the new code makes the refused calls once more and
  answers them under their own ids; a client that opened with `initialize` stays open, and nothing it sent meanwhile
  is lost. A `cli` verb is not made twice: the server swaps before it runs one, and a call that only waits on a job
  or a running verb is taken up by the new release under the same id while the verb goes on under its keeper. The daemon's refusal now tells an MCP
  server, and the verbs it runs, "the release changed; reconnect the wb MCP server" (the server says `X-Wb-Via:
  mcp`; one that predates it is known by its caller), and keeps "run wb deploy" for a terminal. A process started
  through `<releases>/current` names the commit it was started from, not the one a deploy put there since, and the
  MCP server's refusal of `restart` no longer says to run `wb deploy`. The README no longer says `wb restart` brings an unparked module
  back: the next daemon start does, by `wb deploy`.
- **Long verbs through MCP outlive the call.** The client ends a tool call at 600 s, and a `play`, `land` or
  `check` that ran longer through `cli` came back with nothing; worse, the cancelled call killed the verb outright,
  so a `play` left its GPU lane marked running with no heartbeat until someone ran `gpu leave`. A verb `cli` starts
  now runs under a keeper process of its own (`wb.verbs`), with its output in a folder of its own: when it is still
  going as the call nears the client's limit (540 s, a minute under it, or under `MCP_TOOL_TIMEOUT` when the
  server's environment sets it), the answer says `running` and names it (`v_...`), `job(job="v_...", wait=...)`
  follows it as a job is followed, and `jobs` lists it while it runs. Neither the call ending nor the server going
  stops it. Its `timeout` (now the verb's own limit, default an hour) and `cancel(job="v_...")` stop it as Ctrl+C
  would, so `wb play` stops its game server, releases the lease and closes its lane itself; what still runs 300 s
  later is killed with its process group. A pid is taken for the verb's only while the process holding it started
  when the verb's did, so nothing else is signalled after a restart. `run`, `job` and `approve` cut a
  `wait` to the same 540 s, so a `run lab.server` with a long wait answers with its job id instead of timing out.
  The play, land and checks skills say to follow with `job` where they said to give a long timeout.
- A driver can expect the game to refuse. `[launch.<name>.drivers.<driver>]` takes `expect = "refused"` with
  `refusal`, the pattern of the line the driver prints once the game refused; such a driver runs only with
  `desktop=hidden`. No window of the client on that desktop and the refusal line settle `ok`; a window, or no such
  line, is a finding, and `session.json` records both under `refusal`. A refusal test no longer ends as "no window
  of the client was seen".
- `wb play` refuses a target written launch before revision (`cubature:ids@head`) with the order it takes: did you
  mean `cubature@head:ids`.
- The hooks say what to fix, or to ask the owner, and never suggest `--no-verify`. A push refused for a commit with
  no jobs file is no longer told to run `wb check`, which cannot take that refusal; nor is `wb work sync`.
- The land skill lands without a dry run first: `land` refuses what `--dry` would find before anything moves.
  `--dry` is for a worker who will not land, or when asked to validate.
- The MCP server's instructions name `skill://start/SKILL.md` first, and the start skill gives one example call per
  tool with its argument names.
- **A release plan's quote stays open for a day.** A command whose quote is a plan at no cost, checked again when
  it runs, declares `quote_kind = "plan"` (`release.publish` does), and its quote expires after `[quotes] plan_ttl`
  (default `24h`, at most `7d`) instead of `[quotes] ttl`. A quote with a price (`vast.rent`, `vast.probe`), or a
  plan that names one, keeps `ttl` (default `5m`, at most `30m`). No setting approves: the plan is still built
  again when the job runs and quoted again if anything differs.
- **`approve` over MCP gives the person the line to run when the client answers without them.** A client that
  declares it can ask and then answers with a decline, a cancel or no answer (a bot session does at once, unseen)
  now gets `wb approve <job> --quote <id>` and the quote, as a client that cannot ask does, with how long after the
  question the client answered. Only an explicit no is reported as the person's no; only a yes approves.

- **The gate stands at the edges.** A working branch pushed to the private forge is scrubbed but no longer gated:
  `[workspace] private_forges` lists the forge's hosts (`host:port`, or a host for any port), and the pre-push hook
  reads the host from the URL git hands it, never the remote's name, so a checkout whose forge is `origin` and one
  whose forge is `forgejo` are judged alike. The hook says which branches went ungated, and its log line counts them
  (`ungated=N`). main and the set-named branch still move only by landing there, landing refs and tags are judged as
  before, a landing still needs a passed gate, and a push to any other host (GitHub), or with no forge listed, is
  gated as before. The scrub runs on every push. The stubs `wb setup` wrote call the release in service, so a deploy
  and the config line are all a machine needs. `ci.hook`'s gate-only hook does not read the URL and gates every
  push. The README no longer says the hooks refuse a commit: pre-commit only scrubs.
- A launch member found in the Store's index by its `[artifacts]` glob is matched on the path the build left the file
  at, so a glob whose folder tells the file apart (`build/publication/mod/*.jar`) takes that file alone in a tree that
  builds several JARs. The glob's file name was also matched against every file's name, so such a member was refused
  as having several files. An index entry that keeps no path (recorded before the index kept one) is still found by
  its name, and only when no entry's path matches; a path written with backslashes is matched as a path.
- `wb land` marks a Forgejo pull request merged when its branch was rebased before it landed. Autodetect manual merge
  marks merged only a pull request whose head reaches the branch, and a rebased head never does, so such a pull
  request stayed open. Once a landing is landed, the open pull request into each set-named branch whose head branch is
  a local branch at the landed commit is marked merged as that commit (manually merged, which needs the repository's
  "Allow manual merge" setting); one whose head the branch holds is left to autodetect. None or several is a warning,
  and a forge that refuses or cannot be reached is a warning naming the pull request: the landing stands either way.
  Only a remote over http(s) that answers as Forgejo or Gitea is asked, with the credential git pushes with.
- A driver always gets the runtime cache the receipt's `{cache}` paths are under in `WB_RUNTIME_CACHE`, as it gets
  the instance in `WB_INSTANCE`. It was given only under a name `[lab] env` named, so a driver on a machine whose
  config named none could not find the cache its instance was verified against (Cubature's lab driver stopped
  with "no runtime cache holds the receipt's asset index").
- A rental's `run.sh` no longer takes a display socket that stood before its Xvfb started for the display it
  started: such a socket is another server's, which Xvfb cannot take, so the session stops with its RUN line as
  when Xvfb does not start. It played on, against a display that was not its own, wherever `:1` was taken.
- **Breaking: Workbench runs on Linux only.** Windows and WSL are no longer supported: their branches left the
  deployment, the host runner, the nightly runs and the sandbox, and `engine = "docker-wsl"` is refused (a config
  that names it no longer loads; name `docker`, `docker-rootless`, `docker-desktop`, `podman`, `podman-rootless`
  or `auto`). A server is installed as systemd units (`wb host install`: the core, a headless display and the
  host runner), `wb deploy` restarts the host runner through systemctl, and the nightly `wb gc` and `wb backup`
  are systemd timers. What a config leaves empty now comes from the deployment: a workstation's lab home is
  `~/.local/share/wb/lab` (it was `../Lab` beside the checkout; a lab that already stands there is kept, so an
  update never moves one), the host token is `host.token` in the config folder's `run/`, and `XDG_CONFIG_HOME`
  names the config folder's parent. The container always carries `WB_INSTANCE` and the label
  `cc.orthrus.wb.deployment` (it was `cc.orthrus.wb.profile`); the compose project, volume and ports are unchanged.
  `auto`, `docker` and `podman` ask the engine whether it runs rootless.
- `--desktop hidden` works on Linux. `wb play --desktop hidden` and `lab.run desktop=hidden` start the client on a
  desktop of its own: a compositor started for the session (sway on its headless backend, with Xwayland) whose one
  output no monitor shows and which has no keyboard or mouse, the GPU drawing the game as on the person's display.
  A process started there is given the desktop's displays in place of the person's and never beside them, so
  nothing falls back to the person's desktop. What a driver gets is unchanged (`WB_DESKTOP`, `WB_DESKTOP_LAUNCHER`,
  `{desktop}`, `{desktop_launcher}`, `wb_lab.desktop.start_on`). `session.json` records the desktop's displays, its
  output and each window seen on it (its process, that process's session, and `xwayland` or `xdg_shell`); a session
  whose client showed no window there is a finding, as is a desktop that had an input device. The output is the
  size of the session's window. A machine without sway is refused with what to install, and `wb play` refuses
  before anything is built or the GPU is taken. It was a Windows desktop object, refused everywhere else.
- An open session can be closed without anybody at the game. The line `session close` in its `commands.txt` closes
  the client once the client's requests are answered: on a hidden desktop its windows are asked to close, as a
  person closing the game would, and anywhere else (or when that does not end it) its processes are asked to end;
  a client that outlives both for 30 s each is killed. The server then stops as after any closed game, the session
  ends `ok` with its world kept, and `session.json` records how the game ended (`close.how`: `window`, `signal` or
  `killed`). A hidden desktop has no one to close the game, so such a session could only run to its limit, be
  cancelled, or have its server stopped under it, which is a failure. Any other line that starts with `session `
  is not sent to the server.
- A gate may list a host check. `gate = [...]` in project.toml takes an `on = "host"` check (one with `gpu = true` is
  still refused: a push cannot wait for the GPU). Its pass is needed wherever a container check's is: the push hook,
  `ci.gate` and `ci.status`, a landing (before the lock and again under it) and a deploy. `ci.host-run` now writes
  each host check's pass record into the Store under its key, as `ci.run` does for a container check, and the tree's
  gate record once every gate check has one, so a gate that lists both kinds needs both runs. `wb check` with no
  names runs both halves (`ci.run` and `ci.host-run`) and says which ran where; `wb land` runs the host checks of a
  landing commit's gate, and of each consumer it reaches, on this machine, and refuses with the trust reason for a
  project `[lab] trusted` does not list. A sandboxed run (`ci.sandbox-run`, the `/wb check` comment) still runs
  nothing natively: it answers a gate's host check from the pass a host run recorded for the very same tree, and
  reports it as not passed, with where to run it, when there is none. A host run whose pass the Store could not take
  ends as an environment problem naming the Store, where it was a reason on an `ok` run. A release from before this
  change refuses a project.toml whose gate lists a host check.
- `wb check` advises a command this machine can run for a project whose setup is a PowerShell script:
  `pwsh ./<name> setup`. It advised `.\<name> setup`, a Windows prompt's form.
- A step's environment no longer starts from Windows variable names. `TEMP`, `TMP`, `SYSTEMROOT`, `USERPROFILE`,
  `APPDATA` and the like (fifteen names for every step, fourteen more for a host check's) passed through whenever
  the worker had them set; a step now starts from the names a Linux process reads, and `TMPDIR` stays. A recorded
  pass changes only for a project that names one of them in `identity_env` or an input pattern.
- Stopping a profile sampler ends what its tool started. The tool runs in a session of its own and a stop signals
  the whole group, so a wrapper script on `PATH` no longer leaves the real tool running: only the one process was
  ended.
- `wb work finish` says a branch was deleted here only when it was. Once a remote branch holds a member's branch
  it is deleted outright: `git branch -d` asked the main checkout's own branch, refused whenever that was behind
  its remote, and `finish` still said "deleted here". A branch that stays is reported as kept, in git's words.
- `wb work sweep` lists every Work under the work root, one line each: finished (every member merged, nothing
  unsaved) or what keeps it. `wb work sweep --yes` finishes the finished ones as `wb work finish` would in each.
  A folder a finished Work left empty (nothing in it, or only its `.set`) is counted and goes with `--yes` too.
  It removes nothing without `--yes`, never deletes a remote branch, passes over the Work you stand in, fetches
  each repository once, and counts whatever else is there (a file, a folder of notes) without touching it. A
  member's unsaved file is named whole: the first one lost its first letter when its status began with a space,
  and such a file under a build folder counted as unsaved work.
- A check's step can keep a pin it fetched. Steps run as a user of their own, the pin cache was closed to them, and
  `pins fetch` failed with a permission error on the first pin the cache lacked: a project built in the container
  only where a host run had cached the file first. A run's steps now get a view of the cache, a folder of the run's
  with a link to each cached file, where a tool adds what it fetched. At the run's end Workbench takes in each added
  file whose bytes are its name's SHA-256 and passes over the rest (a forged name, a link, a pipe). The cache itself
  stays Workbench's.
- The Set gate reads a launch member's mod id from its classes when the JAR has no `mcmod.info` and its project
  declares no `mod_id`: the `@Mod` annotation says it. Such a member drew "declares no mod id" on every landing
  that moved its launch, and a second build of it in the same launch went unseen. A `mod_id` written by hand is
  needed only for a JAR whose classes say nothing either.
- `wb work start` and `wb work finish` take a project that has no remote. Both refused it with "has no
  origin/HEAD" and a `git remote set-head` command that cannot work without a remote. Such a project is worked in
  its own repository: a member is cut from the branch its checkout is on, and `finish` deletes the member's branch
  once another branch there holds it. A checkout on no branch is refused, with that as the reason.
- `wb land` says which host checks of a landing commit have no pass. A host check is never in the gate, so a
  landing does not wait for one, and a commit whose host suites were never run landed with nothing said about it.
  The note names the checks and the command that runs them; it refuses nothing. A host check with `inputs` is
  not named: its pass may stand from an earlier tree.
- `wb work finish` no longer keeps a member for a tool's cache. A linter's, a type checker's or a test runner's
  cache folder counted as unsaved work, so one run of such a tool in a member made `finish` refuse until the
  folder was removed by hand. A folder that marks itself as a cache (a `CACHEDIR.TAG`) is scratch now, as build
  output is.
- `wb jobs` and the `jobs` tool say when each job was submitted and how long it ran (`3m ago   4m01s`): the list
  had no time in it, so a job could not be placed without opening it.
- A landing is told only the Set gate's warnings about what it moves. A warning about one project's launch (a
  member that declares no mod id) was repeated by every landing of every project; it now goes to a landing that
  moves that launch's project or the member, and to the job's log always. Refusals are unchanged.
- A landing that moves no project (a third entry, a platform value, a `doctor.exempt` entry) lands on a machine
  where the Set is not a registered project. It failed while making the Set commit, after `set.land` had prepared,
  and left that job holding its lock until its deadline; it now commits as the Set's home is configured, and any
  failure to make the Set commit abandons the landing at once.
- The code that only ran with Workbench itself on Windows is gone from the SDK, the core, the host runner and
  the modules: junction links for the release in service, `cmd.exe` hook commands, drive-letter project roots,
  `msvcrt` file locks, `taskkill`, `.exe`/`.bat` launcher names, the `py` launcher in `ci.matrix`, the WMI
  GPU query, and the tests of each. Nothing changes on Linux. What describes other machines stays: the Set's
  Windows JDK entries, instances and packs built for Windows, the client SDKs.
- `wb land` scrubs the commits each set-named branch would gain before any check runs. The rehearsal finds a
  push the hook would refuse, but only after the checks, and a dry landing never reached it, so `wb land --dry`
  could pass a landing whose push was sure to be refused. Where pushes are scrubbed (the hook `wb setup` writes),
  the same commits are now scrubbed at the start, and a finding ends the landing, dry or not, with nothing checked.
- `wb work finish --remote` also deletes each merged branch on its remote. `wb work finish` printed a git
  command for every such branch and left them to be removed by hand. The remote's copy goes only when the branch
  that holds the work holds that copy too (it may have commits the local branch never had), only while the remote
  is still at it, and never when it is a default or set-named branch.
- A landing rehearses each branch push before the Set moves. The publish pushed each commit to a landing ref
  first, which a pre-push hook reads as the commits no remote branch holds yet; the push of the set-named branch
  itself adds every commit that branch lacks, which may be more (a commit that reached the remote on a work branch
  long ago). A hook could so take the landing ref and refuse the branch after the Set had moved, which left the
  line ahead of its branch and every later landing of the project refused the same way. `wb land` now sends the
  branch push with `git push --dry-run` before the Set commit is made: the hook judges the same commits, the
  remote says whether the update is a fast-forward, and a refusal ends the landing with the Set and every branch
  as they were and with what the push said.
- A landing whose branch stays behind says so and no longer waits. Its job gave lock `set` back only at its
  deadline; it now ends as soon as its publisher has tried every branch, and the record names the branches that
  did not move (never what a hook said about them). The next `wb land` reported such a landing as finished when
  its push was refused again; it now says "still behind" with the push's words. A branch that already holds its
  line by another route (a pull request merged the landed commit) counts as moved, so the landing is finished.
- A job that lacks a JDK says what brings one. "JDK 26 is not available (have: none)" named no fix, and the
  requirement check named the image's policy even on the host. The words now fit the side that lacks it: the
  image's `image/jdks.toml` in the container; on the host the folders its JDKs are found in and `[runner] jdks`.
  The host runner also looks for JDKs again at each job, so one installed since it started needs no restart
  (it read them again only when a config file changed).
- `wb jobs` and the `jobs` tool show a run of jobs that ended alike as one row with its count and since when.
  A schedule's rounds (a runner that asks its gate every two minutes) filled the list, so the jobs a person ran
  were not on it. `--all` (`all` for the tool) lists every job on its own row, and `--json` is unchanged.
- `wb work adopt` takes a worktree from inside it, and answers "in its Work already" for one that is. It refused
  the folder you stood in, for a platform that could not move a folder in use, and reported a worktree already in
  its Work as "exists already". A move git refuses is reported with git's own words.
- A job's end counts only the processes that still ran. "stopped 406 process(es) the job left running" counted
  detached processes that had ended on their own and waited to be reaped (git's background maintenance after each
  commit leaves one), and counted a process again on each sweep until it was gone. They are now reaped without a
  word, and each process that still ran is counted once.
- `wb work start` and `wb work add` cut a member from the project's line in the Set while its branch is behind
  that line (a landing whose branch has not moved yet). A member cut from the branch could not land ("does not
  descend from its line") until it was rebased by hand.
- Host checks find the JDKs a Linux distribution installs. JDKs were looked for in `[core.jdks] root`, `WB_JDKS` and
  `~/.jdks` only, so a machine whose JDKs came from its packages (`/usr/lib/jvm/java-26-temurin`) had none, and
  every host check stopped at "JDK 26 is not available". `/usr/lib/jvm` is now searched after the machine's own
  folders; its aliases (`default`) and runtime-only packages are left out, its folders are read by their major
  (`java-21-openjdk-amd64`, Java 8's `java-1.8.0-openjdk-...`), and Temurin still takes a major first.
- `profile.jfr` splits a recording's ticks into stages in time near their number. Each tick read every stage span
  of its thread, so the split grew with the square of the ticks: a 1.5 s recording of 62,000 traced ticks took
  three minutes, and an hour of a game's ticks would have taken far longer. Each thread's spans are now indexed by
  start and reach, and a tick reads only those that can overlap it (`stages.StageSpans`).
- The profile tests' demo no longer starves its main thread. Its worker took the shared lock again at once in a
  tight loop, and an unfair monitor stays with the thread that just left it, so main waited on the lock for most
  of the recording and often had no execution sample at all; `test_profile_of_a_real_recording` failed when it had
  none. The worker now holds the lock briefly between spins of its own.
- A test holds what Workbench ships to deciding nothing for the person who runs it: the example config and the
  code's defaults accept no EULA, trust no project, name no share key and run no schedule.
- The gate posts one `wb/gate` check run for a head. A push and the comment that authorises it reach the gate as
  two deliveries at once; each saw no head and posted a check run, the gate completed the first, and GitHub showed
  the second, queued for good, so a pull request the gate had passed stayed blocked. The head's row is now claimed
  before the check run is posted, and a delivery that finds it claimed waits for that check run.
- `ci.store-refill` (`store.refill`) fetches into the Store each third-party Maven file the Set names and the
  Store lacks, by the SHA-256 the Set gives, and leaves the Set alone. A new machine's Store began without them
  (only the landing that added an entry fetched it), so a check that needed one failed there for no reason of its
  own. An entry with no coordinate that is absent is a finding that names where the file came from.
- `wb work finish` judges a branch by the remote as it is now, and by every branch there: it fetches first, and a
  branch that a remote branch other than the default holds (a pull request merged into a set line) is deleted as
  merged. Python's `__pycache__` folders are scratch, like build output, and no longer keep a member.
- A `github.runner` round whose verdict was not success settles as a finding, not ok, so a failed gate shows in
  the job list by its outcome.
- The MCP server says when a deploy has replaced the release it started from. The daemon refused its requests with
  "run wb deploy" while its verbs still ran on the old code; both now say to reconnect the server.
- `[modules.github] key` may start with `~`: `github.runner-key` and `github.runner` expand it to the user's home.
  They took it as written before, and since a host job runs in a run folder of its own, the key was made inside that
  folder and the next round found none. A key path that is still relative is refused.
- The commit scrub lets more ordinary text through and catches more slips. Through: a built-in trailer such as
  `Created-By:` is attribution in a commit message only, not in a file (a JAR manifest); a lower-case drive letter is
  a path only before two folders, and no drive letter follows a backslash, so a time pattern in a regular expression
  or an escape after a word is not a path; a scaled image's file name, a Java member reference in mixed case and git's
  SSH user are not addresses; a file whose start is not UTF-8 text is skipped like one with a NUL; a name under the
  new rules key `attribution-given-names` (a tool named like a person) credits an author or committer only as the
  whole name or the address's user or domain, while `attribution-names` still credits as a word anywhere. Caught: the
  `scrub: allow` marker waives local paths and addresses only, never attribution, denied text or a personal term; the
  pre-commit hook checks the author and committer the commit will name, so a wrong identity stops at the commit rather
  than at the push; `noreply` is allowed only as the user or a domain label of an address. A rules pattern that is not
  a regular expression is named instead of failing every hook.
- A check whose steps write in `{run_dir}` passes in the container on Linux. The run's records folder is Workbench's,
  and the steps run as a step user that cannot write in it, so such a step failed (Riven's `regional-store` and
  `regional-bake`: AccessDenied); Docker Desktop's file sharing never enforced the modes, so Windows hid it. `ci.run`
  now gives each run's steps a folder of their own beside the trees (`.run`, 2770 to the run's group), `{run_dir}`
  names it to them, and the engine copies what they leave there into the records at the end of the run (a folder
  named after a job into that job's folder): folders and plain files only, never through a link, never over a file
  the records have, and never to the summary or a job's artifacts; what it leaves out (also a folder a step closed
  to itself, such as a 700 temporary folder) `wb check` shows as a warning.
  The records stay closed to steps, so no step can change a run's summary or plant a link there for Workbench to
  follow.
- A step that ends within milliseconds has a peak memory again. The sampler's first full sample reads every process
  on the machine and took longer than such a step lives (8 ms against 6 ms for a `python -c`, on a Linux host with 600
  processes), so on Linux the step had exited, and its memory gone, before anything was read: 97 quick steps in 100
  had no `peakRssBytes`, and `test_ci` failed on the missing key about one run in four. For its first half second the
  sampler now reads only the step's own process, every 2 ms, and then samples the whole tree as before; the empty
  resident set a process has the instant it starts is not taken as a reading.
- A machine says what it is deployed as in `[core.deployment]`: a `kind` (`workstation`, or `server` for a shared
  Linux machine's folders: `/var/lib/wb-<instance>/run`, `/opt/wb/releases`, `/var/lib/wb-host/<instance>/lab`, one GPU
  lease in `/var/lib/wb-gpu`, and `/etc/wb` for a user with no config of their own), an `instance` (the compose project
  and the state volume, so two Workbenches share a machine) and an `engine` (`auto`, Docker as root or Desktop, rootless Docker, or Podman,
  rootless or not). A machine that sets none keeps its compose project, volume and ports (see the
  Linux-only entry above for what moved since). The host runner's address in the compose file now
  takes `[runner] port`; wb-host accepts rootless Docker's `10.0.2.2` as a Host name and hands a routine the
  deployment's instance and engine, so `ci.sandbox-run` finds that instance's image with that engine's CLI. Only
  Docker as root has run; the rootless engines and Podman follow their documentation.
- JDKs are provisioned, not pinned by hand. `image/jdks.toml` says which JDKs the image and rentals carry, for which
  platforms (`linux-x64`, `linux-aarch64`) and from which vendor; `python image/pins.py refresh` resolves what
  `image/jdks.lock` lacks through the vendor's own metadata and writes it, one build per key and platform with its
  vendor, version, URL and SHA-256, and `check` holds the lock to the policy offline. A build the lock holds is kept
  unless `--update` names its key, and a new platform of a key gets the same Temurin release, so x64 and aarch64 run
  one build. Temurin comes first; Amazon Corretto is a fallback a key must declare, taken only where Temurin has no
  build, said each time, and downloaded and hashed before it is locked (its link and checksum are two answers).
  `orthrus-jdk resolve` and `install` (`toolchain.jdk`) do the same for one build, installing it checked under a JDK
  root such as `~/.jdks`. The image installs the lock's builds for the architecture it is built for, and the lock
  now holds aarch64 builds of every key, the same releases as before on x64. Workbench's JDK lookup reads a
  `corretto-` folder and gives a key to Temurin before another vendor, since a project pinning
  `JvmVendorSpec.ADOPTIUM` (OrthLib) needs Temurin's build.
- A machine parks the modules it has no use for: `[core.modules] park = [...]`. A parked module's manifest and
  config are still read (so a shared layer may configure it), but its commands are inactive with the setting as
  their reason, a module that requires it is inactive with it, its startup hook and schedules do not run (a schedule
  is passed over with one line in the log, not an error each round), and the host runner refuses its routines,
  reading the config again first so unparking it needs no runner restart. A name the release lacks is a warning; a
  change to the list needs `wb restart`, since startup hooks run only at start.
- Seven defects a Linux host showed, found running the suite and an instance there: `bin/wb` is committed
  executable (it was `100644`, so every unit, shim, hook and MCP entry that ran it was refused on Linux); the
  entrypoint gives every folder it makes in an rw root to Workbench's user, not only the last (`mkdir -p` left the
  ones between root's, in the user's own root); the tools adapter refuses a POSIX path under no root unless it is the
  image's read-only `/opt`, so a caller can no longer name the state, the config or a secret; a negative exit code
  outside Windows is the signal that ended the process ("ended by SIGKILL"), never a Windows start that failed and is
  tried again; `wb up` makes the host runner's token, so a core started before its runner has it; the sandbox keeps
  logs in name order, whatever the filesystem lists first; and the `pythonw` test runs on Windows only.
- `wb deploy --commit` runs its host suite against the clone's own code: `bin/wb` puts the checkout's `sdk`, `core`
  and `host` on `PYTHONPATH`, and the clone's suite inherited them, so with the checkout on another branch its
  client-daemon tests refused the version they found and the deploy was refused.
- The sandbox's own git (its mirror and clone) tries a command that died without a word with a Windows NTSTATUS
  once more, as `ci.run`'s git and the sandbox's docker do, and a failure names its exit code.
- `drive.send` takes back a request nobody answered even when the client is reading it at that moment: Windows
  refuses to remove an open file, so it tries again for up to two seconds, and says so in the finding if the
  request stays, instead of failing with a `PermissionError`.
- A sandboxed run's docker command that dies without a word with a Windows NTSTATUS (it never started, which
  `wsl.exe` does now and then under load) is tried once more, as `git` is; a docker failure names its exit code,
  and says when there was no output, instead of ending in an empty "docker volume failed:".
- A team can share files through a space: a bucket of an S3-compatible service such as Cloudflare R2, which each
  developer reaches with an access key of their own, named in their machine's `secrets.toml`, so one key is revoked
  without touching the others and a machine without a key can do nothing with a space. The new `share` module puts,
  gets, lists, reads and removes files in its `share/` area, kept until removed, or its `tmp/` area, cleared a day
  after a put by the bucket's lifecycle rule. A put reads every path first and never replaces other bytes unless
  asked, and each write is conditional, so a put racing another is refused, not lost. A get never writes outside its
  folder, whatever names another developer chose, and checks each file against the SHA-256 recorded at its put.
  `share.link` makes a link anyone may download one file from until it expires, at most seven days, signed with the
  machine's key so it stops working when that key is revoked. See `modules/share/README.md`.
- `ci.sandbox-run` sizes its container by the checks it runs: the larger of `memory_gb` and the largest `memory`
  a check to run declares (in GB, as `ci.run` schedules it) plus 2 for the engine, and the engine inside takes
  that as its budget, so checks whose memory adds up to more run one after another. Before, every run got 8 GB
  and the engine inside budgeted by the machine's memory, so a check needing more was killed and read as a failure.
- `ci.sandbox-run` gives a check what `ci.run` gives it from the set and from other projects: the set's inputs
  when the base names what it uses (`[uses]`), not only when a step names `{gradle}`, so a step's own tools find
  the Store through `GRADLE_OPTS` as under `ci.run`; a third entry with module notation from the Store by its
  SHA-256, when the Store keeps it; and the files another project's tree lends the checks (`tools =
  ["<project>:<glob>"]`), at the commit this machine's set names, read-only beside the tree. The verdict names
  the lent files' commits.
- A check that builds with Gradle in the container runs again: since checks' steps stopped running as
  Workbench, Gradle failed at once in the shared Gradle home ("Could not set file mode 700" on its daemon
  folder), because it sets the modes of folders it keeps there and only their owner may. Each user of the
  step pool now builds in a Gradle home of its own (`cache/gradle-steps/<uid>`), in which Gradle makes
  everything; Workbench owns the home itself (sticky) and what Gradle runs from it (`gradle.properties`,
  `init.d`), which a step can neither change nor replace. The shared home is the steps' read-only
  dependency cache (`GRADLE_RO_DEP_CACHE`), so a user's first build does not fetch everything again, and
  steps can no longer write it. Closing a file to steps no longer closes the folder it is in.
- Each job that runs a project's code in the container has a step user of its own: the entrypoint makes a pool (`WB_STEP_POOL`
  users from `WB_STEP_UID`, default 32 from 1101, each with a group of its own) beside the common step group
  (`WB_STEP_GID`, 1100), and a job takes the first free user of it, held by a lock only Workbench reaches that the
  kernel lets go of when the job's process ends, stopping first whatever a run before left running as that user. A run's
  trees, home and environment builds are its own group's, so another run's steps cannot enter them, alter them or
  rename them; the steps' area and the folders above the runs' own are passed through only. Steps carry the common
  group as their one other group, for the shared Gradle home, as before. An older image's one shared user is used as it
  was.
- `ci.sandbox-run` runs a check that builds with `{gradle}`, so a pull request to Cubature, Quadrature or Riven
  can be judged too. The run gets the set's inputs read-only under `/set`: this machine's set revision (the head
  it last exported, or `set=`; never one the commit names), its Gradle distribution, platform JDKs and plugins
  from the Store, and a Store of the run's own holding only the files the base's `[uses]` reads (a line's
  artifacts or this consumer's hold, a third entry kept as a file), each copied and checked against its SHA-256.
  Nothing else of the Store is given (no other project's artifacts, no CI records, no pin cache, no rescue
  repository), and nothing is fetched into it. The verdict names the set revision and the files. Before, a
  `{gradle}` check was meant to be refused but was not: the engine writes `{gradle}` as
  `{python} {env.WB_GRADLE}` when it loads a jobs file, which the refusal never looked for, so such a check ran
  with no launcher and failed.
- A check's steps run as a user of their own (`WB_STEP_UID`, `WB_STEP_GID`; default 1100), not as Workbench: the
  container's entrypoint keeps for Workbench only the capabilities to start a step as that user and to stop it
  (setuid, setgid, kill), and the actions engine starts each step through `setpriv` with no capabilities and no way
  to gain one. Before, a project's build ran as Workbench's own user and could read every secret, the daemon's and
  host runner's tokens among them, and write Workbench's state.
  - The config folder, its shared layers and every secret are mounted under one folder, `/run/wb`, which only
    Workbench may enter (a mounted file keeps its drive's modes, so the folder above it is what keeps steps out).
    `WB_CONFIG` is `/run/wb/config` and `WB_SECRETS_DIR` `/run/wb/secrets`; `/etc/wb` and `/run/secrets` are links
    into it, and a secret mounted by an older compose file is still found.
  - `ci.run`'s clean trees and each run's home live in the steps' area (`/var/lib/wb-steps`), writable by steps; the
    tree's `.git` stays Workbench's and closed to them, since Workbench runs git in the tree afterwards. The Gradle
    home is the step group's, but for `gradle.properties` and `init.d`, which Gradle runs and only Workbench writes.
  - An artifact a step made is copied only from inside the run's checkouts and never through a link, so a link a
    step leaves to a file only Workbench can read is refused.
  - The engine's own git on a run's trees reads no global configuration and no XDG files when steps run as their own
    user: their home is theirs to write, and a config planted there (`core.fsmonitor`) would have run a command as
    Workbench.
  - A project's Python environment (`{python}`, from its requirements files) is built by the step user, since pip
    runs the build code of the packages it installs, then taken over: copied as Workbench's own at the same path,
    with nothing in it writable by anyone else. A cached environment is never the step user's to change.
  - The other commands that start a project's code start it as the step user, with none of Workbench's variables
    (it had them all, `WB_TOKEN` among them): `ci.actions`' steps and `build.receipt`'s build (the tools are told the
    step user by `ORTHRUS_STEP_USER`, and their own git keeps Workbench's home), `lab.server`'s server (in a copy in
    the steps' area), `runs.at-commit`'s steps, `probe`'s JVMs and `world`'s sampler (its digests read back without
    following a link). `lab.server` keeps what the server left without following a link, and `probe` compiles with
    `-proc:none`, so no JAR on the class path runs an annotation processor as Workbench on any machine.
  - The entrypoint makes the state's cache folder Workbench's before it makes the Gradle home in it: on a new state
    volume it was left root's, and Workbench could make nothing else there.
  - Workbench's state (`/var/lib/wb`) is passed through but never listed (711), and every entry in it is Workbench's
    alone but those steps read: the release copy their tools import, the rescue repository, the Store and, in
    `cache/` (711), the Gradle home, the Python environments and the pin cache. The private folders (`db`, `jobs`,
    `logs`, `vast`, `ci`) are made before the daemon starts, so what it writes in them later stays out of reach
    whatever its mode, and the install id is made 600. Before, a step could read the job database, every job's
    output and the logs.
  - Outside the container (the Windows host, tests) steps run as before.
- The gate (`gate/`), a Cloudflare Worker, posts Workbench's checks on pull requests as the `wb/gate` check run, so
  a ruleset can require it; it holds the organization's GitHub App key, and no build code runs beside it. A pull
  request into a watched repository's judged branch gets `wb/gate` as waiting, with the line that authorises it; a
  comment `/wb check <commit>` naming its head by the full id (a short prefix is no name: a commit can be made to
  share one), by an organization owner or an active member of the repository's teams, never edited and not a bot's,
  queues a run judged by the branch's tip as the gate read it then. A runner leases it, and its verdict, signed with
  the runner's own key, completes the check: a success only from an active runner, for that lease's nonce, head and
  base, still the pull request's head, with every check of the gate list run and passed. Webhooks are verified by
  their HMAC and taken once each; every handler reads the pull request again from GitHub; a lease is claimed by one
  conditional update and lasts fifteen minutes, renewed while its run is out; a cron round every five minutes
  expires leases and catches deliveries that were missed. The repositories it watches and the runners it trusts are
  rows of its D1 database, not files of this repository.
- The `github` module is a runner for the gate. `github.runner`, meant for a `[schedules]` entry, leases a run, runs
  `ci.sandbox-run` on it as a child job with ci's own configuration, and sends the verdict signed with this machine's
  key, but only when the result names the leased commit and base; a run the gate superseded is cancelled.
  `github.runner-key` makes the key pair once, the private key outside every folder the container mounts (a key
  inside one is refused), the public key for the gate's runners table. The key is RSA, made and used with the
  standard library: RS256, blinded and checked before use, matching OpenSSL byte for byte.
- `ci.sandbox-run` checks a commit Workbench does not trust, such as a pull request from a fork, by a base commit's
  checks: the base's jobs file judges it (the commit's own is never read), in a throwaway container that mounts only
  the clone, the base's jobs file, the release (read-only), an output and a home folder, runs as nobody with no
  capabilities, a read-only root, limits and a time limit, and reaches the network only through an egress proxy that
  allows `sandbox_hosts` (`[modules.ci]` and the project's own) by name and refuses an address that is not public.
  Its network is internal with an isolated gateway, so this machine has no address the run could reach (Docker
  Engine 28 or later; a network that comes out with a gateway is refused before anything runs).
  The tree is checked out with no system or global git config, its logs are copied out as bounded regular files,
  and the verdict is kept by tree and base under `sandbox_root`, never in the Store or CI's records, so neither a
  landing nor the push gate counts it. Host checks and `{gradle}` checks are refused. It runs docker on the
  machine's engine as `wb.platform` finds it, the `wsl` flavour included, so docker is checked when it runs rather
  than as a requirement the daemon's container would look for.
- Windows can run the container on an engine in a WSL distro, with no Docker Desktop: the `wsl` Docker flavour
  (`WB_DOCKER_FLAVOUR=wsl`, and the default on Windows when there is no docker CLI) runs docker there through
  `wsl.exe` (`WB_WSL_DISTRO` picks the distro, else WSL's default), names host paths in the distro's spelling (a
  drive path as `/mnt/<drive>/...`) in the compose file, its secrets, image builds and backups, and shares the
  distro's network as a native Linux engine does. `wb up` refuses the flavour unless WSL's networking is mirrored,
  since only then is the container's 127.0.0.1 the loopback wb-host listens on. The CLI, the config and wb-host stay
  on Windows.

- Every landing copies into the Store mirror what a plain clone needs from it. With `[modules.release.landing]`
  naming a channel of kind `store` and, per project, the artifacts to copy (`artifacts = { orthlib = ["mod",
  "mcp"] }`), `wb land` runs `release.land-copy` once the branches have moved: the listed artifacts of each line the
  landing moved, from the Store by the SHA-256 the new set names, to `<prefix>/files/<sha256>/<name>`. A file already
  there with the same bytes is kept, other bytes are a finding and nothing is written, every write is conditional and
  every file is read back from the public URL. It takes no quote, since it copies only bytes a landed Set revision
  names, to a store channel, and the landing is the yes; `release.publish` to a store channel still waits for one. A
  copy that fails leaves the landing standing: the landing record keeps it as `copy` (pending, running, done or
  failed), and every `wb land` runs again each copy still due. `--dry` copies nothing; a project not listed is not
  copied. Before, the mirror was filled by hand with `release.publish set=...`, so a plain clone of a project pinned
  to a new set revision could not build until someone remembered to copy its siblings' files.

- A tour view may fly a route: `route` names a wb/route/v1 file (`drive.path` writes them; absolute, or beside the
  tour). After the view's capture, `lab.run` hands the route to the client's drive agent through its inbox, waits
  for its `WB ROUTE done` line, then for the capture once the game has settled at the route's end, filed as
  `NN-<label>-end.png` with the agent's per-tick trace beside it; session.json records each route's SHA-256, poses,
  ticks and its planned and actual seconds. A route the server would refuse is refused before the session starts:
  a cut, a tick that moves the player more than 8 blocks (the server refuses 10), a start more than a block from its
  view, or a tour whose rules do not make the player a spectator. A route view whose agent does not answer within
  30 s fails by name (`wbdrive@client` and `-Dwb.driver=true`). `drive.tour-lint` reads the `route` key. The drive
  agent (0.2.0) flies routes: `route`, `route-status` and `route-stop` requests, one pose a tick (frame
  `floor(tick * fps / 20)`, the same rule `lab.run` checks against). Before, nothing played a route: tours could
  only teleport from view to view and wait for each to settle.

- A tour's `viewDistance` may be a bare number of chunks, as the tour format says: `lab.run` sets the base's
  `horizontal` and `client_render` view keys to it and leaves `vertical` as the instance has it; a value that is
  neither chunks nor a table of them is refused by name. Before, a bare number stopped the session with an error.
  `drive.tour-lint`'s built-in rules allow `kick`, which a tour that leaves the world and rejoins it needs: a kick is
  of `{player}`, the last command of a captured view, whose capture waits for the player to join again; any other
  kick is a `command` finding. A rule set's own `deny` may still refuse it.

- A Work's stand-ins are built against one another: `wb play` checks each stand-in after those it uses (`[uses]` at
  its commit) and against them, and `ci.run` with `stand_ins` now keeps what it builds in the Store under the tree
  and the stand-ins' keys (`artifacts.built_key`), never under the tree alone, so `lab.resolve` (whose
  `stand_ins` also take `{commit, key, against}`) finds that build and nothing reads it for the line. Such a run
  still records no pass, and runs every job, an earlier summary being of other bytes. Before, a member that used a
  sibling member's new interface could not stand in: its check ran against the sibling's line and failed.

- `wb play` takes stand-ins, as the vocabulary has said it does: played from a Work, its other members stand in for
  their lines at their HEADs, and `--with <project>=<ref|folder>` stands one in. Each stand-in's checks pass first; a
  member with uncommitted changes is refused. `lab.resolve` takes `stand_ins` ({project: commit}) and reads those
  members, holds included, from the Store by the stand-in's tree; the launch file and session.json record each
  stand-in's commit, tree and the line it replaced. Before, a play from a Work resolved every member from the set,
  so a session meant for a branch's build ran the line's.
- The core: config folder with deeper-wins merge and origins; static module manifests; activation by
  requirement; durable jobs with quotes and approval; scheduling by GPU lease, CPU budget and quiet machine;
  one worker process per job; caching of deterministic commands; `/v1` on localhost with a token; Minecraft-style
  logs with a JSONL sidecar; retention.
- Admission that cannot deadlock: a running job's descendants go ahead of the queue, a job that ends cancels
  them, every queued job says why it waits (`waiting` in the envelope), health names stalled jobs. Commands may
  declare named locks and `quiet_if` params, and `inline` commands a running job calls in its own reservation. A
  submit may ask for more locks (`wb run --lock <name>`, `locks` in `POST /v1/jobs`), taken with the command's all
  or none; a lock wait names every lock the job takes and those its submit asked for (`locks` in the envelope).
- An input's content digest never holds a job unseen: a folder is listed whole before a byte of it is read and is
  refused, with outcome usage, past `[core.inputs] max_files` (200,000) or `max_gb` (64); a digest longer than
  `notice` (5 s) is the job's wait reason, with the files and bytes listed and read so far; `wb cancel` stops a job
  while its inputs are digested. `lab.resolve`'s worktree and `lab.run`'s driver root are read through git
  (`digest = "git"`), as every other checkout is: before, `wb run lab.resolve folder=<checkout>` hashed the whole
  checkout, ignored files and linked folders included, and could not be cancelled.
- A tool runs until its process exits, not its pipe; deadlines fire without output; nothing a job started
  outlives it (a Job Object on Windows, a child subreaper on Linux); a run stopped at its limit is a finding with
  reason kind timeout, never cached.
- From the folder you stand in, on the host: `wb setup` makes the first release on a machine with none, puts a
  `wb` shim on `PATH` (printing the command that adds its folder, never changing `PATH` itself) and installs scrub
  and push-gate hooks that need no daemon; `wb check`, `wb job`, `wb work` (start, add, adopt, finish),
  `wb backup`, and `wb dev` for a working tree's CLI on purpose. `wb deploy [--commit <sha>]` gates on the
  container pass CI recorded for the tree and on the host suite (both in `RELEASE.json`), drains and restarts the
  daemon and host runner together onto an immutable release; every part reports its commit and a CLI or host
  runner on other code is named with the fix. The image holds no Workbench code: the container runs a copy of
  the release in its state volume, so the image is built only when its own inputs change, and a Python-only
  deploy is a restart. `[workspace] root` names where project homes are.
- `wb check` on a commit from before its project's conversion answers that it predates the set and names the
  setup command its own tree carries, then still runs its `actions.toml` checks; `wb status --doctor` names every
  `WB_PIN_CACHE` read, `sourceCommit`, pin file, refresh task, refresh schedule and sibling commit on the
  registered projects' set-named branches with file and line, and confirms that the old lock path is the lease file.
  A commit permalink (`https://github.com/<org>/<repo>/blob/<sha>/...`, `/tree/<sha>`, `/commit/<sha>`) is a
  citation, not a sibling commit, as is a Markdown link's text that shows its own SHA; a bare SHA or a pin field
  beside it still is one.
- The Store: a producing job's artifacts are kept by SHA-256 and by project and tree, and in the pin cache;
  `wb store` finds them, gives a kept file's path, or seeds bytes no container builds. A pinned repository with
  `passed` must have passed its own checks, so a consumer need not build and test it again.
  `store.verify` rebuilds a kept build cold (every job, no build cache) and records whether its bytes came out
  the same; `store.export` and `store.import` carry builds and seeded files between Stores, every file
  re-hashed. A lab input step with `store` takes CI's JARs for a clean checkout's tree instead of building.
  `toolchain.rebuild`, `build.freeze` and `build.stage` are gone: `store.verify` is how a pin is shown to rebuild.
- The actions engine runs inside its job's reservation: no run lock, the job id as its run id, the job's memory
  as its budget. A project's steps get an allow-listed environment, none of Workbench's own.
- Two checks of one project run at once: `ci.run`'s lock is per commit (`ci:<project>@<commit>`), and the Store's
  index entries, its files, the engine's input cache and the Python environments are safe to write at once (an
  entry is merged under a lock of its own and every file moved into place whole).
- `ci.run` reserves the memory the jobs file of its commit asks for, read at submit: `[project] reserve`, else the
  largest single check's claim, at most the machine's budget (8 GB only when the file cannot be read). A command
  sizes its reservation with `resources.mem_from`; the job's `reservation` event says what it took and why.
- A `ci.run` of a clean commit (not a working tree, not cold, no stand-in) builds with a local Gradle build cache in
  the machine's Gradle home (`caches/workbench-build-cache`, through `org.gradle.caching` and an init script), so a
  commit that changes no input of a task, a docs-only one, takes `compileJava` from the cache.
- `docs/vocabulary.md`: the 25 concepts, the words they retire and the words with one meaning. `tools/vocabulary.py
  --check` (in the generated check) fails when a verb's or option's help, or a module's or command's summary, uses a
  retired word or a word in another sense outside the places the vocabulary still keeps it.
- Each job calls the API with a token of its own, revoked when it ends, that can never approve a quote: approval
  takes the person's token.
- The Set: set.json (schema 1) names each project's line (branch, commit and the SHA-256 of its files), holds
  with seeded bytes and the platform. `wb land` is the only route to a set-named branch: its gate checks run
  first, `set.land` composes and scrubs under lock `set`, and the CLI publishes with the caller's git (landing
  refs, the Set commit as the commit point, then the branches); an unfinished publish is finished or cleaned up by
  the next landing. The push gate takes a set-named branch only from a landing. Each worktree builds against the
  revision in its `.set`; `wb work sync` moves it, and every verb says how far behind it is. `wb work --all`
  lists each line, open landings, and unconverted projects with the pins they still carry. `store.platform`
  fetches the platform's JDKs and Gradle into the Store by SHA-256 from allowed hosts.
- project.toml (schema 1): a project's checks, gate and artifacts, read before actions.toml. A check that reads
  another project's files declares them (`tools`), and `ci.run` lays them beside the clone at the set's commit.
- Third entries: `wb land --third` fetches a file by Maven coordinate from an allowed host, or, for a file with no
  Maven publication, takes the one JAR dropped in `<out>/third/<name>/`, seeds it into the Store with its source,
  and lands it by SHA-256 with its licence.
- `wb land --doctor-exempt <project>:<glob> --reason <why>` lands a `doctor.exempt` entry, a path the doctor leaves
  alone in that project's tree (recorded evidence that names a commit on purpose), with its reason and date;
  `--doctor-unexempt` removes one. The project has a line or is registered, and the glob is relative to its top.
- `wb gc` replaces `wb prune`: each kind of thing Workbench creates has a retention rule (`wb gc --rules`); the
  list names every item, its class, size and reason, with a digest, and `wb gc --yes <digest>` removes exactly
  that list or nothing. Pass records, set exports and every byte a set names, seeded and indexed Store files and
  kept sessions are never listed. Lab-home items go only under the GPU lease; `wb gc --nightly` removes the
  unattended classes only. Folders are removed with every link in them unlinked first. Old releases are gc's
  (all but the one in service and the one before it), no longer removed by `wb deploy`.
- The README's module table and docs/commands.md (every command, where it runs, its summary) are generated
  from the module manifests by `tools/command_tables.py`; a test fails when either differs from them.
- Workbench's own project.toml: its suite as four checks (generated, core, modules, engine; the first and
  last pure, with inputs), all four gating a push; `tests/run_all.py --part` runs one.
- `lab.resolve`: a project's `[launch.<name>]` resolved once into launch.json, every member by SHA-256 from the
  worktree's set revision and the project itself from the Store; two builds of one mod id are refused. The
  platform's Cleanroom files go into its `runtime.files`. Workbench keeps no copy of any base: a base project whose
  commit has no `[launch.<name>]`, and a launch file that names no base, are refused (`lab.build base=` is gone).
- `lab.build`: an instance built from a launch file alone (runtime, content, base, configure hook, receipt), one
  template per launch file hard-linked into each instance, with `instance.json` naming every file by SHA-256 under
  `{instance}`, `{cache}` and `{jdk:N}` and the command lines that start it. The server's port is a session's
  input, not the template's.
- `[lab]` in machine config: `home`, `trusted` (the projects whose configure hooks and drivers may run here),
  `eula` and `env` (more variable names a driver gets the turn token, lease or instance in); `wb setup` names each
  key not yet set. A configure hook of a project not trusted is refused before anything is built.
- `lab.run`: a session of a built instance from its receipt alone, under the GPU lease: open, tour (the launch's
  tour rules drive the game through the views, each filed by label), measure (quiet, a fresh copy, only for the
  launch file named) and driver (a trusted project's declared driver, given the turn token, the lease and the
  instance.json path). Every cache, JDK and member file is hashed against the receipt first; a JDK of another
  build is refused, the same build elsewhere accepted. The port, JVM options, window, views, edits and debugger
  are the session's and go into `session.json` with the member hashes, JDK build, GPU and driver; `debug` opens
  JDWP on loopback and writes an attach configuration. A stop waits at least 180 s for the server; a failure names
  the decisive line, the crash report and the next command. `lab.keep` keeps a session as a retention root.
  `lab.resolve` carries a launch's `tour` rules and `drivers` into launch.json.
- Kept worlds: a world is known by its world key (seed, layout scale, the definitions' SHA-256) and the build
  that wrote it (the base project's member, Cubature's JAR). An open or tour session whose server stopped by itself
  keeps its world under `<instances>/.store/worlds`, as `lab.build` does before it replaces an instance; a measure's
  fresh copy and an instance without a world start on that world. A world another build wrote is set aside, and
  `wb play --keep-world` (`lab.run keep_world`) plays on it; `--fresh-world` removes every world part link-first.
  session.json's `world` names the world played and kept, and `wb play` replaces an instance built from another
  launch file instead of refusing it.
- A launch may ask for a priming start (`prime = true`, or `{ commands, seconds, timeout }`, inherited from a base
  launch): `lab.build` starts the template's server once on a free port, sends the commands, stops it with `stop`
  and keeps the world it generated in the template, so every instance starts warm; the receipt's `world` names its
  key and writer, and a settled world in the store takes its place. `lab.build prime=yes|no` decides instead; it
  needs the EULA accepted, and a template without one keeps the key it had.
- A driver session gets the hidden desktop too (`lab.run kind=driver desktop=hidden`, `wb play --driver D --desktop
  hidden`): the session makes it and gives the driver its name (`WB_DESKTOP`, `{desktop}`) and a launcher
  (`WB_DESKTOP_LAUNCHER`, `{desktop_launcher}`: `python -I <launcher> --desktop <name> -- <command>`, or
  `wb_lab.desktop.start_on`) that starts its client there with its console relayed, so scripts that started the game
  on a background desktop of their own can become drivers. session.json records the desktop and every window on it.
- `lab.freeze` keeps the old route's instances as read-only evidence (a manifest, the world by world key, tours/
  and runs/ as a kept session), never following a link; `lab.thaw` undoes it. lab.build finds its instances under
  `[lab] home` when `[modules.lab] instances` is not set, as lab.run does its sessions.
- A launch may name another product's launch as its base (`base = "riven:default"`): it inherits that launch's
  members, base, configure script, overlays, typed params, JVM arguments and tour rules, resolved at the base
  project's commit (its line, or its branch in its home repository when it has none), and adds its own, with one
  build per mod id across both; a cycle or a chain more than four launches deep is refused, and launch.json's
  `inherits` names each launch with its commit and how it was chosen. A member of a project with no line follows
  that project's branch the same way. `lab.build` trusts an inherited configure script by its own project.
- `vast.bundle-launch`: a rental bundle from a launch file alone: every member and runtime file by SHA-256 from
  the Store, the platform's Linux archive of the launch's JDK, the overlays and a trusted configure script by id,
  Workbench's own lab code, and a run script that builds the instance with `lab.build`'s code and plays one tour
  session headless, writing `session.json`. Every load of such a bundle (`vast.bundle-check`, the quote,
  `vast.rent`) refuses one whose member or JDK archive is missing or other bytes, and the quote refuses one
  without the EULA's acceptance. A tour for a launch with no tour rules (its own or inherited) is refused when the
  bundle is made, naming the `[launch.<name>.tour]` to write, instead of failing on the rental. A launch bundle
  needs a display (`needs.display`): its bootstrap installs Xvfb and the client's libraries, and without a GPU
  Mesa's software OpenGL (llvmpipe), all from the image's apt snapshot; its run script stops with a RUN line when
  Xvfb does not start, and records the software renderer in `results/display.txt`. `lab.build` takes `store` and `sources`, the copies a bundle carries.
- The template rental route is retired: `vast.bundle` (a bundle from a template in config) and `vast.lab-inputs`
  (its input archives) answer `vast.bundle-launch` for one release, and a plan with `machine = "rental"` or a
  `[rental]` table is refused with the same pointer; `plan.check` and `plan.run` lose `machine`. `[modules.vast]
  templates` and `root` are read by nothing and accepted until the machine's config drops them.
- `wb gpu`: the lease's holder, its waiters in the order they are served and stuck lanes; `wb gpu run` gives any
  command a turn in a lane of its own, with a note, a limit, `--detach` (outlives the shell) and `--quiet`; a
  waiter started again keeps its place; `wb gpu leave` withdraws a lane. The old lock path and variable names stay
  configured aliases (`[runner] lease_file`, `token_env`, `lane_env`, `[lab] env`).
- Host checks: `ci.host-run` runs a project's `on = "host"` checks natively from a clean clone, only for a project
  in `[lab] trusted`, the `gpu = true` ones under a turn of the GPU lease whose token their steps get, and records
  their passes beside `ci.run`'s; `wb check` sends the host checks it is asked for there and the rest to `ci.run`,
  printing which ran where, and `ci.run` leaves host checks out.
- `wb play`: resolves a launch at the folder's set revision (or replays `--from` a launch file), builds a missing
  member by its producing check first (or refuses with `--no-rebuild`), builds or reuses the instance and plays a
  session on this machine under the lease, printing the job, launch, instance and session at once, streaming the
  consoles, and naming the decisive line, crash report and next command on a failure.
- The actions engine is a library inside the job: `ci.run` and `ci.host-run` call `actions.execute` in their worker,
  giving it the steps' whole environment, the project's interpreter as `{python}` and the set's identities, instead
  of starting the engine as a process and reading its JSON from the output. Steps still run as processes of their
  own under the project's interpreter, and cancelling the job kills them; the `actions` command line still reads the
  identities from WB_SET_IDENTITY, WB_JDK_IDENTITY, WB_USES_IDENTITY and WB_TOOLS_ROOTS.
- A pure check's key covers the SHA-256 of each third entry the project's `[uses]` names and of each hold that
  applies to it (`WB_USES_IDENTITY`), beside the platform's JDK: a candidate set with other bytes for a used third
  entry reruns it, and one that moves only a third entry the project does not use reuses its pass.
- Each check's and step's peak memory in the run summary (`peakRssBytes`): the most resident memory the step's
  process tree held at once, sampled while it ran from `/proc` (the step's descendants and its session, so a Gradle
  daemon counts) or, on Windows, a Job Object the step is put in, and a JVM the step reuses over a local TCP
  connection (an earlier step's Gradle daemon); `wb show` prints it per check and step, and `timing.md` has a
  column for it.
- `[paths]` names each folder once, as the host names it: `out` (the read-write root, mounted at `/mnt/out`, holding
  the Store, the run records and the one pin cache as `store`, `ci/records` and `cache/pins`), `releases`, `backup`
  and `[paths.roots]` for the rest, each mounted at `/mnt/<name>`. The old spellings, `[paths.roots.out]`, a root's
  `container`, `[modules.ci] store`, `records` and `pin_cache` and `[modules.toolchain] pin_cache`, are read for one
  more release with a warning in the daemon's log, `wb status` and `wb config show --local`.
- Typed module tables: a config object may name its `fields` (a table of fixed keys) or its `entries` (one spec for
  every value of a table by name). `[modules.ci.projects]` (repo, config, jdk, env, python, workflow, gate),
  `[modules.ci] tool_env`, `[modules.toolchain] substitutions` and `[modules.ledger] parsers` are checked at load
  like every other key, so a wrong key or type stops the daemon with its file and line instead of failing the first
  command that reads it.
- Modules: build, toolchain, jar, mixin, probe, source, content, assets, world, render, runs, profile, lab, drive,
  ledger, vast, ci, release, plan, frames, tools (the former standalone tools, 0.6.0), selftest.
- The instance profile and its commands are retired: `lab.inputs`, `lab.checkouts`, `lab.ensure`, `lab.script`,
  `lab.userdev`, `lab.session`, `lab.server-scenario`, `lab.queue`, `lab.snapshot`, `lab.reset`, `lab.remove`,
  `lab.instances`, `lab.prune-instances`, `lab.store-gc`, `lab.dedupe`, `lab.migrate` and `lab.migrate-plan`
  answer with their replacement for one release, as do `lab.prepare` and `lab.play`, the template rental route's
  game steps (a rental is a bundle from a launch file, `vast.bundle-launch`; here, `wb play`). The profile, launcher, snapshots, scripts and environments keys of `[modules.lab]` are read by nothing and
  are accepted until the machine's config drops them. `wb play --driver` runs a driver from the project's tree the
  launch was resolved from, and `[lab] env` can name the runtime cache (`cache`) for drivers.
- The Windows host runner, sharing the GPU lease and lanes with gpu_queue.py; host routines that need no GPU run
  beside the lease holder.
- SDKs: Python with the `wb` CLI, Node/TypeScript, Java, PowerShell. The Gradle plugin (`sdk/gradle`,
  `cc.orthrus.wb`) is removed: no project applies it.
- The image: Ubuntu 26.04 by digest, apt from a pinned snapshot, Temurin 8, 17, 25, 26, 27 and 28 EA by SHA-256;
  optional toolchains (Node, Zig), each pinned by SHA-256 and built in only for a machine that names them.
  The entrypoint gives Workbench's user the pin caches and records folder configured inside an rw root
  (`WB_OWNED_DIRS` from `wb up`), as it does the state volume.
- The drive agent: a client mod for 1.12.2 on Cleanroom that captures views once they settle and answers
  `drive.send`.
- `wb mcp` serves Workbench to an MCP client on stdio: ten tools (`commands`, `describe`, `run`, `job`, `jobs`,
  `logs`, `cancel`, `approve`, `status`, `cli`) and six skills (`start`, `checks`, `land`, `play`, `spend`,
  `diagnose`) served through MCP's Skills extension, each file with its SHA-256 and size, read only when a client
  loads the skill. It speaks protocol revision 2026-07-28 and answers the `initialize` handshake of the revisions
  before it. `approve` asks the person through the client and never approves by itself; `cli` refuses `approve` and
  the verbs that change the service. `wb mcp --config` prints the entry a client's config takes, `--list` the tools
  and skills.
- Records survive a crash: pass and gate records, landing records, Set exports, the Store's files and index entries
  and the deploy record are synced to the disk before they count, and a write-once record or Store file a crash left
  empty or cut short is set aside (`<name>.damaged-<when>`) and written again instead of refusing every later write.
- A restart kills only a job's own worker (its PID with the process's start mark), never a process that now has the
  same PID, and cancels the host run of a job it interrupts; the host runner cancels a run its daemon has not asked
  about for `[runner] abandon_after` (10 minutes). The runner's health no longer fails while `nvidia-smi` hangs.
- GPU lanes silent for a day are removed when a turn ends (one marked running stays for `wb gpu stuck`); `wb gpu`
  counts idle lanes with no live process, and `--all` lists them.
- A deploy runs only the host suite's parts the tree has not passed on this host: after `wb check core modules`,
  `generated` and `engine`.
- `wb setup --yes` installs the nightly `wb gc --nightly` and `wb backup` (scheduled tasks on Windows; the crontab
  lines elsewhere), and `wb backup` keeps its newest 14 backups (`--keep`).
- A dry landing settles ok; a refusal of an output path names the read-write roots to write under; a failed check's
  reason is the lines that say why (Gradle's "What went wrong", a traceback, unittest's failures), not the log's
  last lines; a refused push is logged with its ref, commit and reason; a job is labelled with the worktree it came
  from when `WB_CALLER` is unset; `ci.hook` leaves the hook `wb setup` installs as it is and never deletes a hook
  kept aside.