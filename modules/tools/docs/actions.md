# actions

Run a project's build and test jobs locally, like a small CI, and gate pushes on them. Use it
when a project needs its checks run before a commit or push, within the machine's cores and
memory.

```sh
wb run ci.actions argv=list
wb run ci.actions argv=run argv=ci [argv=--if-needed] [argv=--keep-going] [argv=--jobs argv=N] [argv=--dry-run]
                       [argv=--verbose]
                       [argv=--run-id argv=ID] [argv=--memory argv=GIB]
wb run ci.actions argv=run argv=quick
wb run ci.actions argv=status [argv=WORKFLOW]
wb run ci.actions argv=report [argv=RUN]
wb run ci.actions argv=gate argv=install [argv=--repository argv=NAME] [argv=--force]
```

Every subcommand takes `--root DIR` and `--config FILE`, and `--json`, as further `argv=` values.

## Configuration

Jobs live in `actions.toml` at the project root. To keep it elsewhere, name it in
`orthrus.toml`:

```toml
[actions]
config = "tools/actions.toml"
```

A small example:

```toml
[settings]
name = "myproject"        # the project's name in run records (default: project)
workflow = "ci"           # what `quick` narrows and the push gate requires (default: ci)
# runs = ".local/actions" # where runs are written
# share = 0.25            # default core share a job claims
# memory = 4              # default GiB a job claims
# memory_fraction = 0.75  # how much of the machine's memory jobs may claim together
identity_files = ["{env.JAVA_HOME}/release"]   # also part of every cache key
identity_env = ["JAVA_TOOL_OPTIONS"]

[repositories.library]    # another checkout the project builds against
path = "../library"
env = "LIBRARY_HOME"      # overrides path when set
pin = { file = "library.lock.json", key = "commit" }   # optional, see the push gate
passed = "library"        # optional, with a pin: the pinned commit must have passed its own checks

[repositories.upstream]   # a checkout jobs only build pinned commits from
path = "../upstream"
tested = false            # its tree is not recorded, matched or gated (never with a pin)

[interpreters]            # the first that exists wins, relative to the root
lint_python = [".local/lint-venv/Scripts/python.exe", ".local/lint-venv/bin/python"]

[placeholders]
frozen = "{run_dir}/frozen"

[workflows]
ci = ["lint", "build", "golden"]

[jobs.lint]
description = "Formatting, lint and types"
steps = [{ name = "ruff", run = ["{lint_python}", "-m", "ruff", "check", "."] }]

[jobs.build]
description = "Build and test"
locks = ["gradle"]        # no two running jobs hold the same lock
memory = 6
artifacts = ["build/libs/*.jar"]   # kept with the run once the steps pass (see Run records)
steps = [
  { name = "gradle", run = ["./gradlew", "build", "--no-daemon"] },
  { name = "library", run = ["./gradlew", "build"], cwd = "{library}" },
]

[jobs.golden]
needs = ["build"]
share = 0.5
priority = 10             # higher starts first when several are ready
inputs = ["src/main/**/*.java", "golden/*.json"]   # a pure check: cached by these files
steps = [{ name = "digests", run = ["{python}", "tools/golden.py", "--out", "{frozen}"], env = { SEED = "1" } }]

[[quick.myproject]]       # changed paths -> jobs, first rule that matches wins
paths = ["docs/**", "*.md"]
jobs = []

[[quick.myproject]]
paths = ["tools/**"]
jobs = ["lint"]
```

A step's `run` is a list of arguments, never a shell string. Placeholders in braces are
replaced in `run`, `cwd`, `env`, `inputs`, `[placeholders]` and `identity_files`:

| Placeholder | Value |
| --- | --- |
| `{python}` | the interpreter running the tools |
| `{run_id}`, `{run_dir}` | the run's id and its folder (for steps run as a user of their own, a folder of theirs: see Run records) |
| `{root}` and `{<name>}` | the project root; each repository by name, the project included |
| `{<interpreter>}` | each `[interpreters]` entry |
| `{env.NAME}` | the environment variable NAME, or empty |
| `{<placeholder>}` | each `[placeholders]` entry, which may use the ones above |

Write a literal brace as `{{` or `}}`.

## project.toml

A repository may carry `project.toml` (schema 1) instead; it is read before `actions.toml`. Each `[checks.<name>]`
is a job (steps are argument lists, or `{ name, run, cwd }` tables), `gate = [...]` is the default workflow, and
each `[artifacts.<name>]` puts its `file` glob on the `check` that makes it. `gate` is a top-level key, so it goes
above the first table. Unknown keys are refused, naming the file and the key; a check that needs the GPU cannot be
in the gate. A check that reads another project's files declares them, `tools = ['<project>:<glob>']`:
Workbench's `ci.run` exports the files that match at the commit the run's set names for that project (for a project
with no line, its branch in its home repository, which the run prints), into the
folder beside the clone where that project's checkout would be.

A project.toml run that builds from a set is keyed on more than its tree. `ci.run` gives the engine the set's
identity (`WB_SET_IDENTITY`: a digest of the platform and of the lines, holds and third entries the project
`[uses]`), which a run records as a tree named `@set`, so a platform or line move needs a new pass; and the
platform's JDK digest (`WB_JDK_IDENTITY`) and a digest of the SHA-256 of each third entry the project `[uses]`
and each hold that applies to it (`WB_USES_IDENTITY`, empty when there are none), which join a pure check's key:
a JDK move or other bytes for a used third entry or hold rerun it, and a line move alone does not. The push gate
judges a commit by its tree, whatever set it passed on.

### Host checks

A check with `on = "host"` runs natively on the host, never in the container; `gpu = true` means the same and also
that it needs the GPU. A host check outside the gate runs only when named: `wb check gl`, or a workflow that takes it in (`wb check all`).
`wb check` splits what it is asked for: the container checks go to `ci.run`, the host checks to `ci.host-run`, and
it prints which ran where. `ci.run` itself leaves host checks out of the workflows it is given.

The gate may list a host check (`on = "host"`; not one with `gpu = true`, since a push cannot wait for the GPU).
Then a push, a landing and a deploy need its pass as they need a container check's. `wb check` with no names runs
both halves of the gate, and a landing runs the host checks its gate lists. A sandboxed run of a commit from
outside never runs a check natively: it answers a gate's host check from the pass a host run recorded for the same
tree, and without one the check is not passed.

`ci.host-run` runs only for a project the machine's `[lab] trusted` lists, and refuses any other before it clones
anything: a manifest cannot widen what the host runs. It clones the commit (or, with `commit=worktree`, the
checkout's working tree) on the host, lays out the files another project lends the checks, and gives the steps
what `ci.run` gives them: the set's identities, `{gradle}` on the set's Gradle and Store, and `{python}` from the
project's requirements, with the configured folders as the host names them. The checks without a GPU run first,
without the lease. The `gpu = true` checks then run under one turn of the GPU lease, in the lane
`check-<project>`; their steps get the turn token in `WB_TURN_TOKEN`, the lane in `WB_TURN_LANE`, the lock file in
`WB_LEASE_FILE` and the coordination folder in `WB_COORDINATION_DIR` (and in the names `[lab] env` and
`[runner] token_env` add), so a launcher under them joins the held turn instead of waiting on it. No turn is taken
when those checks already passed for the tree. The run records go into the project's records folder, beside
`ci.run`'s, so a pass is recorded by tree the same way; nothing is kept in the Store.

```toml
[checks.gl]
description = "The OpenGL tests in a hidden window"
on = "host"
gpu = true
steps = [["{python}", "-B", "tools/gl_tests.py", "--out", "{run_dir}/gl"]]
```

```toml
schema = 1
gate = ["build"]

[project]
name = "library"

[artifacts.mod]
check = "build"
file = "build/libs/library-*.jar"

[checks.build]
memory = 6
steps = [["bash", "gradlew", "build", "--no-daemon"]]
```

`--runs DIR` puts the run records in `DIR` whichever file is read.

## Running

Jobs run concurrently once the jobs they `needs` have passed. A job claims `share` of the cores,
`memory` GiB and its `locks`; jobs start while the running claims fit the machine. An
`exclusive = true` job runs alone. `--jobs 1` runs one at a time. After a failure no new job
starts (`--keep-going` continues), and a job whose need failed is skipped.

The jobs' memory together is `memory_fraction` of the machine's, or `--memory GIB` when the
caller has reserved memory for the run (Workbench passes its job's reservation). Workbench's
`ci.run` reserves, from the jobs file of the commit it runs, `[project] reserve` GiB when the
project declares it (so its checks can run side by side), else the largest single job's claim
(each job then has what it claims, run one at a time when they do not fit together). A run's id is
the time it started, or `--run-id ID` (Workbench passes its job id), which must be new. Making
the run's folder claims the id, so several runs may share one records folder at once.

Each step's output goes to `.local/actions/<run>/<job>/<NN-step>.log`, and the failing step's
last lines are printed. A step may print lines `timing {json}`; the summary keeps them.

A job with `inputs` is a pure check. Its cache key is the SHA-256 of its steps, the files the
globs match (path and content) and the identity. When the key matches an earlier pass, that
pass stands and the job does not run (`--no-cache` runs it). A key that changed while the job
ran is not cached. List every file the job reads, or the cache will vouch for stale results.

`quick` stands for the jobs of the workflow that the changes since HEAD can affect: each
repository's working tree against its own HEAD, matched against `[[quick.<name>]]` rules
(`**` crosses folders, `*` does not). A path no rule matches takes every job.

`actions.execute(root, targets, ...)` is `run --json` as a library call, returning the same
document. Workbench's `ci.run` uses it inside its job. The caller gives everything a run would
otherwise read from its process: `environ` (the whole environment the steps start from and git
runs in), `python` (what `{python}` names) and `identity` (`set`, `jdk`, `uses` and `tools`, which
the command line reads from `WB_SET_IDENTITY`, `WB_JDK_IDENTITY`, `WB_USES_IDENTITY` and `WB_TOOLS_ROOTS`). Steps still
run as processes of their own. Setting the `stop` event kills the running steps, and the call
raises `Stopped` after the run's summary is written.

## Run records

`summary.json` (`orthrus.actions.summary.v1`) holds `runId`, `targets`, `order`, `trees`,
`treesChanged`, `seconds` and `jobs`, where each job has `status` (`passed`, `failed`,
`skipped`), `steps` (`name`, `exitCode`, `seconds`, `peakRssBytes`, `log`, `timing`), its
`peakRssBytes` (its largest step's), `begun` and `ended` in seconds into the run, `cached` or
`inputKey` for pure checks, and `artifacts` for a job that keeps them. `--json` returns it as
`result`.

A step's `peakRssBytes` is the most resident memory its process tree held at once: the step's
process, what it started and, on Linux, the rest of the session it leads (so a Gradle daemon
counts), summed every half second while it ran, and never less than the largest high-water mark
any one of them reported. For its first half second only the step's own process is read, every
2 ms, since a full sample reads every process on the machine and can take longer than a quick
step lives; a step that ends within milliseconds is measured by its own process. On Windows the
step is put in a Job Object (no limits, no kill on close) whose members are the tree. A JVM the
step did not start but is connected to over TCP on this machine (a Gradle daemon an earlier
step started and this one reuses) counts with its descendants while the connection lasts. Where
it cannot be read the key is absent.

A job's `artifacts` are glob patterns (relative to the root, or absolute; `**` crosses folders)
for the files it builds. Once its steps pass, each match is copied to
`<run>/<job>/artifacts/<file name>`, and the summary records it by name with its `sha256`,
`bytes` and where it came `from`, so the run that vouches for a build also holds it. A pattern
that matches nothing, or two matches of one name, fails the job. A job that keeps artifacts
builds them every run, so it cannot also list `inputs`.

`trees` are the trees each repository's working tree would commit, computed through a scratch
copy of the index, so a run before a commit vouches for that commit. A run during which a tree
changed (`treesChanged`) vouches for nothing. The runs folder never counts as a change.
`run --if-needed` skips jobs that already passed for the current trees, and `status` exits 1
until every job of the workflow has.

Where the steps run as a user of their own (Workbench's container), the run's folder is the
engine's alone and `{run_dir}` names a folder of the steps' (`execute(steps_run_dir=...)`; Workbench's
`ci.run` gives each run one beside its trees). At the end of the run the engine copies what the steps
left there into the run's folder, so `{run_dir}/out` still ends up as `<run>/out`, and a folder
named after a job goes into that job's folder. It copies only folders and plain files, never
through a link, never over a file the run's folder already has, and never to `summary.json` or a
job's `artifacts`; what it leaves out it names in a warning, which `wb check` shows. Steps write with
umask 002 in their run's group, which Workbench belongs to, so what they make is kept; a folder or
file a step closed to itself (a temporary folder Java or Python made 700) cannot be read, and is
left out with a warning.

`report` writes `timing.md` beside a run's summary: jobs and steps with their time and peak
memory, and the timing records.

## The push gate

`gate install` writes a `pre-push` hook into the project and each repository (only those named
with `--repository`). It replaces another hook only with `--force`. The hook refuses a push
whose pushed commit's tree has not passed every job of the workflow in one run combination:

- a project commit's tree must have passed together with the tree of each repository commit it
  pins, read from `pin.file` at that commit as the JSON key `key`, or a dotted path to a nested
  one (`orthlib.commit`); repositories without a `pin` may be any tree tested with it;
- a repository commit's tree must have passed with any project tree;
- a pinned repository with `passed = "<name>"` must have passed its own required checks at the
  pinned commit, judged by that commit's own jobs file against the records in `<name>` beside this
  project's records. A consumer then needs no job that builds and tests its dependency again.

To push: check out the commits with nothing uncommitted, run
`wb run ci.actions argv=run argv=ci argv=--if-needed`, and push again. If a push cannot pass, fix what the
gate names or ask the owner; never skip the hook. Deleted refs are not checked.
