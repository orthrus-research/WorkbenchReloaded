# CI

`wb check` runs the checks of the worktree you stand in: its gate list, or the checks it names (`checks=[...]` to
`ci.run`, and to `ci.host-run` for the host checks among them). `--again` runs them even where a pass stands,
`--cold` with no earlier pass or cache, `--keep-going` past a failure, and `--status` runs nothing and says what
HEAD of that worktree has passed (`ci.status checkout=<folder>`; without `checkout`, `ci.status` reads the HEAD of
the registered checkout). `ci.run project=NAME` runs a project's checks (its `project.toml`) from a clean clone;
a commit with no `project.toml` has no checks to run and is refused. The checkouts are only read. Steps get the image's JDKs
(`JAVA_HOME`, `JAVA_HOME_<major>_X64`), a Gradle home that survives the container and serves the [rescue repository](artifact-rescue.md), and the Python environments the project names, built once per set of requirements. The run records stay in Workbench, where `ci.gate` reads them:
`wb setup --yes` installs in every registered project's repository the hooks that scrub every commit and push, and
refuse a push of a commit whose tree has not passed (`wb setup --yes --repo <path>` installs them in any other
repository; the gate-only pre-push hooks the old `ci.hook` wrote still ask `ci.gate`). A stub an older `wb
setup` or `ci.hook` wrote is named by `wb setup --report` and `wb doctor`, and `wb setup --stubs` rewrites it and touches nothing else (`wb deploy` runs it
with the new release). The gate stands where a push does damage: a
working branch pushed to the private forge (a host `[workspace] private_forges` lists, read from the remote's URL and
never its name) is scrubbed but not gated. main and the set-named branch move there only by landing, as anywhere, a
landing still needs a passed gate, and a push to any other host (GitHub) is gated. A hook `ci.hook` wrote does not
read the URL, so it gates every push until `wb setup --stubs` replaces it. A landed commit reaches a mirror (GitHub beside the forge) only by `wb mirror
<remote>`, and only when `[workspace] mirrors` lists that remote; the shipped default lists none. It fast-forwards
each project's set-named branch on the mirror to exactly the commit the Set records for it, then the Set's own main,
after scrubbing the commits it carries: no force, no other commit, no tag unless `--tag` names one the landing remote
has on that commit, and `--dry` sends nothing. The pre-push hook takes that commit there because the Set records it,
so no push skips the hook; a forced push that would rewind the mirror, and any other commit to its set-named
branch, are refused. The Set goes last, once the mirror holds every line whose checkout has that remote. On a
machine that keeps a public Set (below), the Set itself is never mirrored.

A mirror can take the files without the history: `[workspace.mirror.<name>] history = false`. The landing remote keeps
every commit, and the mirror never gets a landed commit itself. For each line `wb mirror` makes one commit, a snapshot:
the line's tree, the message `<project> at <commit>` with the landed commit in a `Source-Commit` trailer, and as its
parent the snapshot the mirror holds, so the mirror's branch grows by one commit each time a moved line is carried and
is pushed fast-forward. After the `Source-Commit` line the message has a `Co-authored-by` line for each such trailer in
the landed commit's own message, an address named twice once. To credit someone on the mirror, put `Co-authored-by: Name
<address>` in the message of the commit that is landed, with an address the scrub takes (a forge's no-reply address):
only that commit is read, so a credit on a commit the line moved past before it was carried is not shown. The snapshot
of a line on a parent is always the same commit, and the mirror's tip says which landed commit it holds, so nothing is
recorded on this machine and a run that was cut short is run again. Tags and releases go on snapshots. The pre-push hook
checks each snapshot field by field against the landed commit it names and refuses everything else there: another
branch, a landed commit, a snapshot of anything but the line. It does so for ungated projects and for a push to the
mirror's URL too, however that is spelled: an ssh alias, another name of the same host, a symlinked path and a `file://`
URL with or without a host all lead to one repository. It deletes neither the set-named branch nor a tag there; that is
done at the mirror itself. A remote whose URL is the landing remote's or a private forge's is never taken for the
mirror, whatever a checkout calls it, and a URL that the landing remote and the mirror share in one checkout is refused,
since both rules would hold there.

The hook knows the mirror by the URLs its remote has in the checkout, so a checkout without that remote needs one more
line: `[workspace.mirror.<name>] url` names where the mirror's repositories are, its host or the host with the first
part of the path. Every push to that place is then one to the mirror, from any checkout and under any remote name:

```toml
[workspace.mirror.github]
history = false
url = "github.com/my-org"     # not github.com/my-org-2; a user, a port or a wildcard is refused
```

On such a mirror the public Set goes first and stands in for the Set, with its own commits, from a remote of the
mirror's name in the public Set's repository; the Set's own history never goes there. A project whose `set.pin` names
a commit the mirror's public Set does not hold is held back until it does. A mirror branch that still holds the
landing remote's history is refused until a lander runs this, once, with `--dry` first:

```sh
wb mirror github set --replace-history --dry     # the public Set, in place of the Set's own history
wb mirror github lib --replace-history --dry     # one project: what the scrub says of its whole tree
wb mirror github lib --replace-history           # one snapshot with no parent, in place of the history there
```

That is the one push `wb mirror` forces, with a lease on the exact commit it replaces. For a project the hook takes it
only when these hold at once: the branch holds the line or an ancestor of it, with no snapshot below; the replacement
is a snapshot of the line with no parent; `refs/wb/replaced/<mirror>/<branch>` in the checkout names the commit the
branch holds, which the command writes for the time of that push; and nothing was replaced there before. After the
push `refs/wb/kept/<mirror>/<branch>` keeps the old tip, and while it is there no history on that branch is replaced
again. A push that failed leaves no such ref only when the mirror's branch can be read and does not hold the
replacement; when the command was killed during the push, its next run counts that replacement as made. While a
replacement is still going, any other run, a landing's step too, leaves its refs alone, and is refused as long as the
branch holds the old history. A dry run writes neither ref. "Below" is read from the checkout: a commit there with a
snapshot's message counts as a snapshot, also when the commit it names is not known, and in a shallow checkout nothing
is replaced (`git fetch --unshallow` first).

For the public Set the command itself checks that the branch holds a commit of the Set's main, which stays in the Set's
home, or a commit of the public Set from before `wb public --reroot`, which stays in its repository. A commit someone
made on top of the public Set is neither, though the Set has merged it since: it is refused as diverged. Each of the
two is replaced once, and the kept ref is in the repository where that history stays.

The command forces nothing through a remote that does not push to exactly the one URL it is read from (a second URL, a
push URL of its own, a `pushInsteadOf`), since it could check only the one it reads: give the remote one URL for both.

Before a forced push the command also reads what the mirror holds, since a URL cannot always tell two repositories
apart: one that has a landing ref (`refs/landed/`), or exactly the refs the landing remote has (for the public Set: the
Set's home, or the landing remote of that home or of the Set's checkout), may be the landing
remote under another name and is refused. When it is the mirror after all, delete its landing refs, or make a branch
there that the landing remote does not have, and run the command again.

A branch that holds anything else, a commit made on top of a snapshot too, is never forced. The command names the
branches and tags the mirror still has, which can reach the old history, and deletes none; a forge can also go on
serving a replaced commit by its id. A landing's step never replaces anything: it stays owed until the replacement was
made.

A mirror can also follow landings: `[workspace.mirror.<name>] follow = true` (the table lists the mirror too). Each
landing whose Set moves then owes that mirror a step, `mirror:<name>` in its landing record beside the store copy and
the public Set step: once the landing's branches are on the landing remote, the lines it moved, its tag and the Set
go there as `wb mirror` sends them, with the mirror remote's own credentials and never the landing token. A push the
mirror refuses leaves the landing landed and the step owed; the next `wb land`, or `wb mirror <name>`, runs it again,
and `wb status` says how many landings the mirror is behind (`mirror github: 2 landings behind`). No mirror follows
by default. Whether a mirror on a public forge follows, and so whether every landing publishes there, is the
owner's decision: nothing in the shipped config turns it on.

A project whose history was replaced by a new one holding the same tree (a squash onto a new root) moves in the Set
by a re-root: `wb land --reroot cubature=<ref> quadrature=<ref> ...`, every such project in one invocation. Each
commit's tree must be the tree of the commit its line names, and the commit must not descend from the line (a
parentless root, a short new history such as a release root and the landed tree on it, or commits rewritten above a
root the old history shares are all accepted); a commit that differs, or that has the line in its own history, is
refused. No gate check runs and no pass is asked for, since passes and the Store's files are
keyed by tree, so the one Set commit changes each line's commit field and nothing else: every artifact's SHA-256,
file, glob and check stays. A re-root never forces a branch: each set-named branch must already hold the commit (the
owner moves it on the forge first) or fast-forward to it. Once the new history is there, `[modules.ci.projects.<name>]
root` names its first commit, and the pre-push hook then refuses, to any remote and whether or not the project is
gated, every pushed commit that does not descend from it or that reaches another root (a branch, tag or landing ref
cut from the old history, or a merge of it), and every push from a repository that lacks it until it fetches it. The
root is read from config and git alone: it is a fixed commit, so no remote is asked and a stale remote-tracking ref
cannot let the old history through.

The public Set is a derived copy of the Set for a public host, in a repository of its own (`[workspace.public]
repo`): the Set keeps every line and its whole history, and the public Set takes one commit, on its previous one,
each time a landing moves what it carries. Its set.json carries only the lines `lines` names (each with the url
`urls` gives it), no holds, only those projects' `doctor.exempt` entries (with the reasons `reasons` gives them), and
only the third entries those lines use (each line's `project.toml` at its commit names them, in `[uses]` or a
launch's members, `place` or `runtime.third`; a line whose `project.toml` cannot be read refuses the run). Only the
keys `schema`, `projects`, `third`, `platform` and `doctor` are carried, so a key the Set gains later is never
published by default. Every other file is the Set's, except the paths `own` lists, which keep the public Set's own. A
commit is refused before its branch moves when its set.json names another project or a private URL (in a third
entry's free text too), when a word `forbid` lists appears anywhere in its tree (a file's contents or its path),
message or identity, or when the scrub finds anything in it; its message names the moved lines
by their new commits only. `wb land` runs it after the Set moves and records it on the landing (a failure never
undoes the landing, and the next `wb land` runs it again, until `[workspace.public]` is removed, which drops the
step); `wb public` runs it by hand, `--dry` writing nothing. `repo` may start with `~`. With
`remote` set, the branch is pushed there fast-forward only; empty, it stays on this host. Keep it empty where a
mirror with `history = false` carries the public Set.

`wb public --reroot` starts the public Set's history again, once: one commit with the tree it has now and no parent,
judged as every commit is, with the old tip kept in that repository as `refs/wb/rerooted`. It is a lander's, it pushes
nothing, `--dry` moves nothing, and a second one is refused; one that was stopped before it moved the branch is run
again. Every `set.pin` that names an older public commit must then be landed again, since the branch no longer holds
it. A mirror the public Set was carried to before takes the new start with `wb mirror <remote> set --replace-history`.

The Set's edits that move no project's line are `wb set`'s, each one landing through the same route (lock `set`,
the Set gate, the consumers it reaches checked against the would-be set, one Set commit), so each is a lander's where
landers are named and `--dry` validates one and publishes nothing:

```sh
wb set show                                        # lines, holds, third entries, platform, doctor.exempt, open landings
wb set hold add lib:adapter <ref> --file adapter.jar --source <where> --reason <why>
wb set hold drop lib:adapter
wb set third add gadget gadget-1.0.jar --source <url> --licence MIT --reason <why> [--mod-id gadget]
wb set third add gson com.google.code.gson:gson:2.10.1 --repository <url> --sha256 runtime=<sha256>
wb set platform gradle=<version>
wb set doctor-exempt add <project>:<glob> --reason <why>      # and: wb set doctor-exempt drop <project>:<glob>
```

A hold's `<ref>` is read in its project's repository (a full commit needs none). A third entry's JAR goes in by `wb
store add`'s seeding step (kept by SHA-256 with where it came from and why), is put in its drop folder
(`<out>/third/<name>/`, the one JAR `set.land` takes) and is landed; a JAR there already whose bytes the Store holds
seeded is replaced, and one it does not hold is refused.

`wb store` shows what CI built: `wb store show [<project>] [<ref>]` (a bare `wb store` too), `wb store path <project>
<ref> <artifact>` for a kept file's path, and `wb store add <file> --as <label> --source <where> --reason <why>` to
seed bytes no container can build. A first word that is none of `show`, `path` and `add` is refused, naming them, and a
project named `add` or `path` is shown by `wb store show <name>`.

Who may land is machine config's to say. With `[modules.ci] landers` set (a list of names), `wb land` asks
`[modules.ci] lander_command` (a command that prints the caller's name) who is calling, and goes on only for a name
the list holds; a command that is missing, fails, times out or prints nothing refuses the landing. `set.land`
refuses a caller the list does not hold too, by the name `wb land` sends it: a second guard, not the gate.
`wb work sync` then leaves an open landing to a lander and says so. A dry landing (`wb land --dry`) is open to
anyone, since it moves no ref and publishes nothing: one by someone the list does not hold fetches, leaves any open
landing to a lander (and says it is open), needs no landing token, takes project targets only (a hold, third entry,
platform value, `doctor.exempt` entry or `set=<ref>` is refused, since it changes the Store or the Set), runs the
scrub, the checks and `set.reach`, and ends with `validated. Hand it to <lander>: wb land <project>=<full sha> ...`,
the exact command to hand over. `set.land`, `set.reach` and `release.land-copy` are plumbing of `wb land`: they are
left out of `wb ls`, and the daemon refuses them unless `wb land` submits them. The name comes from the machine, not from a
flag or a variable `wb` reads, so nobody lands by accident; it is not a boundary between people or processes that
share one OS account, which can run the command, or edit the config, as well as `wb` can. The boundary is the
forge's: with `[modules.ci] landing_token_file` (and `landing_user`) set, every push a landing makes to the landing
remote, and its forge calls, authenticate as that account with that token (an HTTP header in git's environment,
with every credential helper off, so a refused token never falls back to the caller's own), and a forge whose
branch protection lets only that account push and merge into the set-named branches takes them from a landing and
nothing else. Before the Set moves, `wb land` asks a Forgejo remote whether the credential may push each set-named
branch and the Set's main (`git push --dry-run` never asks the forge's protection), so a refusal there moves
nothing. Empty or absent, `landers` lets anyone land, and without a token file a landing pushes with the caller's
own credential, as before.

A Work (`wb work start <branch> <project>...`) is a folder under the work root holding one worktree per project on
one branch and one `.set` for all of them. A worktree another tool made and removes, such as a worktree manager's, is
never moved into one: machine config lists such folders as `[workspace] external = ['~/workspaces']` (config
only; nothing is guessed from the environment), and `wb work adopt` refuses a path under one with `<path> is under
<root>, which another tool manages; use: wb work link <path>`. `wb work link [--as <name>] <path>...` joins
worktrees to a Work where they are (the one you stand in, or the one named, made at the head when it is new): each
one's `.set` becomes a reference to the Work's, the Work's `.set` lists it, and every verb reads the Work's revision
through it. A linked member stands in as a member in place does. `wb work finish` and `wb work sweep` name each one
(`linked: <path> (remove it with the tool that made it)`) and leave it, and the Work's folder stays while it has
linked members. `wb work unlink <path>` takes one out, its `.set` keeping the Work's revision; given the path of one
its tool has removed, it drops it from the Work. A reference whose Work is gone, or no longer lists it, stops every
verb with the fix rather than read a `.set` further up.

`commit=worktree`
runs the checkout's working tree as it would be committed. Projects are declared in `[modules.ci.projects]`.
A run's summary keeps each check's and step's time and peak memory (`peakRssBytes`: the most resident memory the
step's process tree held at once, sampled every half second while it ran; a Gradle daemon counts, the step's own or
one it reuses), and `wb job` prints them under the job.

Host checks (`on = "host"`, `gpu = true` in project.toml) run only for a project in the machine's `[lab] trusted`,
and only when named, unless the gate lists them: `wb check gl` sends them to `ci.host-run`, which runs them natively
from a clean clone on the host, the GPU ones under a turn of the GPU lease that their steps join, and records their
passes beside `ci.run`'s. The container checks among the names still go to `ci.run`; `wb check` prints which ran
where. A gate may list an `on = "host"` check: `wb check` with no names and a landing then run it with the rest of
the gate, and a push, a landing and a deploy need its pass
(see [modules/tools/docs/actions.md](../modules/tools/docs/actions.md#host-checks)).

A commit with no `project.toml` (one from before its project's conversion, that still carries `actions.toml`) has no
checks Workbench runs: `ci.run` refuses it, and the push gate refuses to take it. Rebase such a branch onto the
project's set-named branch to have it checked.

`wb doctor` reports this machine's health, each finding with its fix, and exits 1 only on one of them: a hook stub
Workbench wrote that is not the current one (`wb setup --stubs`), a stuck lane or a lease held past its turn, a
config that does not resolve (a retired key is refused, naming its file and line) or still uses an old spelling, a daemon that does not answer, a host runner it cannot reach
or that runs another commit, a stalled job and a failed start-up hook. `wb status --doctor` is the same report.

`wb doctor --migration` reads git and config on the host, with no daemon, and names with project, branch, file and
line what still ties a converted project to the old routes, at its landed commit and at its set-named branch's
published tip: a `WB_PIN_CACHE` read, a `sourceCommit`, a pin file (`cc.lock.json`, a `pins/` folder), a refresh or
sync task in its build or checks files, and a sibling commit (a commit the Set lists for another project, or one in
another registered repository; a commit permalink, `https://github.com/<org>/<repo>/blob/<sha>/...`, `/tree/<sha>`
or `/commit/<sha>`, is a citation and not one, nor is a link's text that shows its own SHA). Sibling commits are not
looked for in prose (`*.md`, `*.markdown`, `*.mdx`, `*.rst`, `*.adoc`), which cites commits and builds nothing;
`--prose` looks there too. In Workbench's own tree, `WB_PIN_CACHE` and `sourceCommit` are where Workbench declares
them and are not read; a finding the landed commit and the tip both carry is named once. It also names any schedule
that refreshes pins, and confirms that the old lock path (`[runner] lease_file`) is the lease file and that each
checkout's old in-tree route to it, and to the lanes folder, resolves there. It exits 1 when it finds anything.

A path that records a commit on purpose, such as an inspection's inputs, is exempted by the project itself, in the
`project.toml` of the commit the sweep reads: `[doctor] exempt = [{ glob = "docs/inspections/**", reason = "the
commits it read" }]` (each glob relative to the project's top, with a reason; an entry without one is named and not
used). A release from before `[doctor]` refuses a `project.toml` that has one, so it waits for that release to be in
service. Paths in set.json `doctor.exempt`, every project's (`'*'`) or that project's, are skipped too; they change
only by a landing: `wb set doctor-exempt add <project>:<glob> --reason <why>` (one or more; the project has a line
or is registered), and `wb set doctor-exempt drop <project>:<glob>` removes one.

`ci.matrix` is a portability lane: on the host (no GPU needed, so it runs beside a game) it
clones a checkout's commit clean and runs one command per Python, `{python}` standing for each interpreter:

```sh
wb run ci.matrix checkout=. 'command=["{python}","-m","unittest","discover"]' 'pythons=["3.12","3.14"]'
```

A version is looked for where the host keeps them: `python3.12` on PATH, and uv's where uv is installed, each asked
its version before it is used. An interpreter path is used as given. `requirements=[...]` gives each version an
environment of its own;
`folder=` runs the command in a folder of the checkout and `env=` adds variables (`'env={"PYTHONPATH":"src"}'`).
Each version's exit, time and output are kept, with `matrix.json` over all of them; a failure, or a Python the host
lacks, is a finding.

### Writing checks for Workbench

A project's CI fits Workbench, not the other way around. A `project.toml` that follows these rules runs the same
in every clean clone, in the container or on the host:

- **One manifest, `project.toml`, at the project root** (schema 1): `[project]`, `[uses]`, `[artifacts]`,
  `[checks]`, the `gate = [...]` list and `[launch]`, read at the commit in use. Unknown keys are refused. A commit
  that carries `actions.toml` and no `project.toml` has no checks here.
- **A check is `[checks.<name>]`**, with `steps` as argument lists. `gate = [...]` names the checks a push, a
  landing and `wb check` with no names need. `wb check <name> ...` runs named checks, and `all` names every check.
  Checks run in a clean clone in the container; `on = "host"` runs one natively on the host, for a project in
  `[lab] trusted`, and `gpu = true` also takes a turn of the GPU lease (and keeps it out of the gate).
- **Java comes from the environment:** `JAVA_HOME` (the standard JDK) and `JAVA_HOME_<major>_X64` for every other.
  Gradle already knows every JDK through the Gradle home. Never pass `org.gradle.java.installations.paths`, and
  never read JDK paths from a settings file of the checkout. `{gradle}` is the Set's Gradle, building against the
  worktree's Set revision.
- **Python is `{python}`:** the project's environment, built from the requirements files `[project] python` lists.
  Steps name no interpreter paths and no `.local` environments.
- **What the project builds against is in the Set.** Another project is a `[uses]` entry, taken by
  `project:artifact`; a third-party file is a third entry in the Set's `set.json` (a Maven coordinate or a URL,
  with its SHA-256), also named in `[uses]`; both reach the build from the Store, never from a sibling checkout or
  a cache found by scanning. A check that reads another project's files outside the build declares them,
  `tools = ['<project>:<glob>']`. `WB_PIN_CACHE` is a retired name: jobs still get it so a commit from before its
  conversion builds, a converted project reads none, and `wb doctor --migration` names any read of it as a tie to the
  old routes.
- **Outputs go under `{run_dir}`**, never into the tree. A file a step writes into the tree changes the tree the run
  vouches for. What a build tool writes inside the tree on its own (`build/libs`) is an `[artifacts.<name>]`: its
  `check` and its `file` glob. The Store then keeps each file by SHA-256 under the tree that passed, where a
  consumer, a launch and the host find it.
- **No init scripts or Maven folders of the project's own** for what public repositories stopped serving: it goes into
  the rescue repository, which every build gets.
- **A pass is keyed by the tree** (and, for a build against the Set, the Set's identity), so the same tree never runs
  twice: `wb check --again` runs it anyway, and `--cold` runs every check with no earlier pass, input cache or
  Gradle build cache standing in. Pure checks list their `inputs`, so they are cached by those files alone.
  `wb check --status` says what HEAD of the worktree you stand in has passed, without running anything.
- **The gate is what CI requires.** Work that needs a GPU, a window or a particular OS beyond a host check is not
  CI: it is a plan of lab routines.
