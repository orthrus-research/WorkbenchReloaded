# Changelog

## 0.1.0 (unreleased)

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