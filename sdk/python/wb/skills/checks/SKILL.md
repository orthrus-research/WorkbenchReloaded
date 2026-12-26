---
name: checks
description: Run a project's checks with Workbench and read what failed - the worktree you stand in, a named commit, host and GPU checks, and what a push needs before the gate lets it through. Use it when asked to run CI, verify a change, or explain a refused push.
---

# Checks

A check is a named unit of verification a project declares: argument lists run in a clean clone, in the
container or, for a host check, on the host. The gate list names the checks a push and a landing need. A pass
is recorded for the tree that passed, so the same tree is never run twice.

## The worktree you stand in

```
cli(args=["check"], cwd="<the worktree>")
```

This runs the gate list on the tree git would commit from that folder, uncommitted changes included, so nothing
has to be committed first. It prints the job id at once, then the result.

- Named checks: `["check", "<name>", ...]`. `all` names every check the project declares.
- A host check (`on = "host"`, or `gpu = true`) runs only for a project the machine trusts, and only when
  named unless the gate lists it. `check` sends those to the host and the rest to the container, and says
  which ran where. With no names it runs both halves of the gate.
- `--with <project>=<ref or folder>` builds against another project's files at a ref or worktree. Its checks
  run first; the run with a stand-in records no pass.
- `--again` runs the checks even where a pass for this tree stands; `--cold` runs every check with no earlier
  pass, input cache or Gradle build cache standing in; `--keep-going` runs the others after one fails. Each goes
  to the container's half and the host's alike.
- `--status` runs nothing: it says what HEAD of the worktree you stand in has passed of its gate list, and still
  needs. The answer starts `HEAD of <folder> is <sha>`, so it is plain which HEAD was read.
- Checks can take many minutes. When they outlast one call, the answer says `running` and names the verb
  (`v_...`): follow it with `job(job="v_...", wait=540)` until it ends, and do not start the check again. Give
  the verb `--timeout 30m` for its checks, and `cli` a `timeout` (seconds) when the verb may need more than an
  hour in all.

## A named project and commit

```
run(command="ci.run", params={"project": "<name>", "commit": "<sha or HEAD>"}, wait=0)
job(job="<the job>", wait=540)
```

`ci.run` clones the commit clean and runs the project's checks. Start it with `wait=0` and follow the job: a
build outlasts most waits. `describe("ci.run")` lists the rest: the checks to run by name (`checks`, empty for
the gate list), `if_needed`, `keep_going`, `cold` (every check again, no earlier pass or cache).

`ci.status` with `project` and `commit` answers what that commit has passed and what it still needs, and runs
nothing. It resolves `commit` (HEAD by default) in the project's registered checkout, not in a worktree of yours:
give `checkout` the worktree's folder to ask about its HEAD, or use `check --status` from inside it. The answer
names the folder and the commit it read.

## Reading the result

- `ok`: every check passed. The pass is recorded for the tree.
- `finding`: a check failed. The answer has a line per check and per step with its exit code, time and peak
  memory; `data.failed` names the failed checks. `logs(target="<job>")` has the output, and the outputs listed
  in the envelope hold each step's own log.
- `usage`: the project, commit or check name was wrong.
- `environment`: the machine lacks something the checks need; the reason names the fix.

Report a failed check with the step that failed and its decisive output lines. A second run without a change
answers the same.

## Before a push

Each repository's pre-push hook asks the gate: every pushed commit of a registered project must have passed
its gate list. The hook reads records and git only, so it answers at once.

The private forge is the exception. A working branch (anything but main and the set-named branch) pushed to a
host that `[workspace] private_forges` in machine config lists is scrubbed but not gated; the hook says so. The
host comes from the remote's URL, never its name, so `origin` and `forgejo` are judged alike. main and the
set-named branch still move only by `land`, a landing still needs a passed gate, and every push to any other host
(GitHub) is gated.

- Run `check` at the commit to be pushed. Passed already means nothing runs.
- A refused push names the commit and what it lacks; `ci.status` says the same.
- Do not push with `--no-verify`, and do not change records to get a push through. If a check cannot pass,
  say so.

The same hooks scrub commits: the staged changes, the message, and the pushed range must carry no attribution
trailers, tooling files, local paths or personal data. A refusal names the line; fix it and commit again.
