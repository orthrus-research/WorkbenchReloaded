---
name: land
description: Work in Workbench worktrees and land commits in the Set - start a Work, see what a folder builds against, sync its set revision, validate a landing and publish it. Use it when asked to start work on a branch, to land or merge a project's commits, or when a verb says a folder is behind.
---

# Works and landing

The Set is the repository of record: `set.json` holds one line per project (branch, commit, its artifacts by
SHA-256), with third entries, the platform and holds. Projects build against a set revision, never against
each other's folders. Only a landing writes the Set: `wb land` moves projects' lines, and `wb set` makes its other
edits, each by one landing.

All of these are verbs: `cli(args=[...], cwd="<the worktree>")`.

## Where a folder stands

`["work"]` answers for the folder: its project, worktree, branch, changes, and whether its tree passed its
checks. `["work", "--all"]` lists every registered project's worktrees.

Each worktree has an untracked `.set` file: the set revision it resolves against. Every verb says first when
that revision is not the head:

```
set 3f2a91c, 2 behind (cubature, orthlib moved; read from <folder>/.set): wb work sync
```

`["work", "sync"]` moves the folder to the head. Nobody else's landing moves it, so a folder that is behind
still builds what it built before.

## Starting and finishing work

| Args | Does |
|---|---|
| `["work", "start", "<branch>", "<project>", ...]` | a Work: `<work root>/<branch as a folder>/<project>`, one worktree per project, each on `<branch>`, cut from its remote's default branch (from its set line while that branch is behind it) |
| `["work", "add", "<project>"]` | another member in the Work of `cwd` |
| `["work", "adopt", "<path>"]` | moves a worktree made by hand into a Work |
| `["work", "finish"]` | removes the Work's members that hold nothing unsaved; `"--remote"` also deletes each merged branch on its remote, which is the person's to ask for |
| `["work", "sweep"]` | lists every Work under the work root as finished (every member merged, nothing unsaved) or with what keeps it, and removes nothing; `"--yes"` finishes the finished ones and removes the folders finished Works left empty, which is the person's to ask for |

Branches are `<type>/<topic>`: `feat/...`, `fix/...`, `docs/...`. Members of one Work stand in for their set
lines in every verb, so a change across two projects is checked together before either lands. Make worktrees
with these verbs and not by hand: nothing here moves a main checkout or touches another worktree's files.

"Its remote" is the git remote that `[workspace] remote` in machine config names (`origin` when it names none):
work is cut from it, and landings are published to it, in every checkout and in the Set's home. A project with no
remote of that name is worked in its own repository: a member is cut from the branch its checkout is on, and
`finish` removes the member's branch once another branch there holds it.

## Landing

Landing publishes: it pushes to remotes and moves set-named branches. Land only when the person asked for it.

Machine config may name who lands (`[modules.ci] landers`). Then `land` is refused for anyone else before
anything runs (`only <name> may land on this machine`), and `work sync` leaves an open landing to that lander.
`--dry` stays open to anyone: it moves no ref and publishes nothing. When you are refused, do not look for a way
around it (another variable, another command, a push by hand, a pull request merge into the set-named branch, or
`set.land` run by hand: it is plumbing of `land`, which the daemon refuses from anything else): push your branch,
open a pull request, and hand the landing to the lander the refusal names. A landing may push with a landing account's credential of
its own; the forge then refuses a set-named branch to every other credential, yours too.

1. Commit the work, and run its checks (`checks` skill).
2. Land: `["land"]` for HEAD of the worktree (or of every member of its Work), or `["land",
   "<project>=<ref>", ...]` for named refs. Gate checks run first, and a pass already recorded stands, so a
   landing can outlast one call: the answer then says `running` and names the verb (`v_...`). Follow it with
   `job(job="v_...", wait=540)` until it ends, and do not land again while it runs. `land` refuses everything a
   dry run would find before anything moves, so do not run `--dry` first.

`["land", "--dry"]` runs every step up to the publish and publishes nothing, and names what the landing would
reach: every consumer whose inputs change runs its gate list against the would-be set. Run it when the person
asks you to validate, or before you hand a branch to a lander, so the lander finds no refusal you could have
found. Where landers are named and you are not one, it takes project targets only (`<project>=<ref>`; a hold,
third entry, platform value, `doctor.exempt` entry or `set=<ref>` is refused), leaves any open landing to the
lander (it says one is open), and ends with `validated. Hand it to <lander>: wb land <project>=<full sha> ...`:
push the branch, open the pull request, and put that exact command in the handoff. A lander then runs `land`,
not another dry run.

A landing runs the host checks its project's gate lists, on this machine, with the rest of the gate; a project
the machine does not trust is refused there with the reason. It also says which host checks outside the gate
have no pass for its commit (`note: ... has no pass for ...`) and does not wait for them. Run what it names when
the change could touch it. A host check with `inputs` is not named, since its pass may stand from an earlier
tree.

A commit that does not descend from its project's line is refused with the git command that fixes it. A failure
before the Set moves leaves every branch as it was: a branch push the scrub would refuse ends the landing before
its checks run (`--dry` says so too), and one that the pre-push hook or the remote would refuse for another
reason is found by a rehearsal after them, with what the push said. A failure after it leaves
"landed, branch behind", which the next `land` or `work sync` finishes from its record: run that, and do not
push the branch by hand. While the branch still cannot move, each `land` says what its push said; report that
to the person, since nothing built on that line reaches the branch until it does.

A landed branch's pull request is marked merged. When its head reached the branch unchanged, Forgejo's
"Autodetect manual merge" setting marks it at the push (the setting is off by default, and such a pull request
then stays open; with it on, an open pull request from a branch with no commits of its own is marked merged at the
next push too). When the branch was rebased before it landed, its head on
the forge never reaches the branch, so `land` marks the open pull request into the branch whose head branch is a
local branch at the landed commit as merged by that commit (manually merged, which needs the repository's "Allow
manual merge" setting on). It says which pull request it marked. A `warning:` about a pull request (none open from
the branch, several, or the forge refused) never undoes the landing: report it to the person, who can mark that pull
request merged by hand. Do not close a landed pull request: it would read "closed, not merged".

Other forms, each for a request that names it: `--add <project>=<url>` (a project's first line), `--tag
<name>`, `--only <project>`, `--branch <branch>` (see below).

`--branch <branch>` names the branch the Set tracks for the project, which the landing moves: never the branch the
commit comes from. Leave it out to land on the line's branch, which is what almost every landing wants. Naming another
branch changes the tracked branch (`land` says "the tracked branch changes from X to Y"), and works at the commit the
line names already: the line moves, the new branch takes the commit only as a fast-forward (a branch holding commits
the landed commit lacks is refused, nothing moved), and the commit's recorded gate passes stand. Moving onto the
remote's default branch goes on as asked; onto any other branch it is refused unless `--move-branch` is given too.
Use either only when the person asks for the tracked branch to change.

## Editing the Set

`set` makes the Set's edits that move no project's line, each as one landing (lock `set`, the Set gate, the
consumers it reaches checked, one Set commit), so each is a lander's where landers are named, and `--dry` validates
one and publishes nothing. Make one only when the person asks for that edit; a caller who is not a lander is refused
even `--dry`, since each changes the Store or the Set: hand it to the lander with the exact `set` command.

| Args | Does |
|---|---|
| `["set"]` or `["set", "show"]` | the Set's lines against their branches, its holds, third entries, platform, `doctor.exempt` entries and open landings |
| `["set", "hold", "add", "<project>[:<artifact>][@<consumer>]", "<ref>", "--file", F, "--source", S, "--reason", R]` | keep one artifact on another commit, with its bytes seeded; `<ref>` is read in the project's repository |
| `["set", "hold", "drop", "<name>", ...]` | remove holds |
| `["set", "third", "add", "<name>", "<file>", "--source", S, "--licence", L, "--reason", R]` | a third-party JAR with no Maven publication: seeded into the Store (as `store add` does) and landed as a third entry |
| `["set", "third", "add", "<name>", "<group:artifact:version>", "--repository", URL, "--sha256", "runtime=<sha256>"]` | a third-party file from a Maven repository, checked against its SHA-256 |
| `["set", "platform", "<key>=<value>", ...]` | move platform values |
| `["set", "doctor-exempt", "add", "<project>:<glob>", "--reason", R]` (`drop` removes) | a path `doctor --migration` leaves alone, for every project's or another's: the owner's call, so only when the person asks. A project's own path goes in its `project.toml` (`[doctor] exempt`) instead, with its pull request |

## Mirrors

`["mirror", "<remote>"]` carries what the Set records to a mirror remote, such as GitHub beside the forge: each
project's set-named branch is fast-forwarded to exactly its landed commit, then the Set's main, after the scrub of
the commits it carries. It does nothing unless `[workspace] mirrors` in machine config lists the remote, and the
shipped config lists none; whether to list one is the person's call. It publishes outside the machine: run it only
when the person asks. `--dry` scrubs and rehearses and sends nothing, project names after the remote limit it to
those (`set` is the Set itself), and `--tag <name>` also sends a tag the landing remote has on the landed commit.

A mirror branch ahead of its line or diverged from it is refused and left alone, and so is a push the scrub would
refuse; the Set is then held back so the mirror never names a commit it lacks. A project whose checkout has no
such remote is skipped: it is not on that mirror. Report what it said to the person. Do not push a set-named
branch to a mirror by hand: the hook takes there only the commit the Set records, which is what `mirror` sends.
When `mirror` refuses, fix what it names, or ask the person.

On a machine that keeps a public Set (`[workspace.public]`), `mirror` never carries the Set itself: it is skipped, or
refused when named.

A mirror with `[workspace.mirror.<name>] history = false` takes the files and no history: `mirror` makes one snapshot
commit per moved line (its message names the landed commit) on the snapshot the mirror holds, and carries the public
Set, first, in place of the Set. The hook refuses everything else there, so never push to it by hand. A project is
held while its `set.pin` names a commit the mirror's public Set lacks: carry `set` first, or land a new pin. A branch
that still holds the landing remote's history is refused until `["mirror", "<remote>", "<project>",
"--replace-history"]` replaces it, once, by a forced push. When that says the mirror may be the landing remote under
another name, or was replaced already, or that someone moved the branch, stop and report it: never delete a ref to get past it. The replacement rewrites
a public branch: only a lander runs it, only when the person asked for exactly that, and `--dry` first, with what it
refuses and holds reported to them.

A mirror machine config marks `[workspace.mirror.<name>] follow = true` follows landings: each landing then carries
its lines, its tag and the Set there itself, after its branches move, with that remote's own credentials (never the
landing token). A push the mirror refuses does not undo the landing: the result's `mirrors` says it failed and why,
the step stays owed, and the next `land` runs it again (`wb status` shows `mirror <name>: N landings behind`). A full
`["mirror", "<remote>"]` (no project names, no `--dry`) also pays every step owed there. Whether a mirror follows is
the person's decision, never yours: do not turn it on.

## Re-roots and the public Set

`["land", "--reroot", "<project>=<ref>", ...]` moves lines onto new histories that hold the same trees (a squash
onto a new root): only the commit fields change, no check runs, and every re-rooted project goes in one call. Each
tree must equal its line's, the new commit must not descend from the line (shared older history is fine), and each set-named branch must
already hold the commit on the forge, since nothing is forced. Run it only when the person asks: it follows the
owner's swap of the branches. `--dry` publishes nothing. A project whose `[modules.ci.projects]` entry names a `root`
then refuses every push that does not descend from it: rebase work onto the new history, never push the old one.

The public Set is a derived copy of the Set in a repository of its own, carrying the lines `[workspace.public]
lines` names. `land` brings it up to date after each Set move and says so; a failure there leaves the landing as it
is and the next `land` runs it again. `["public"]` runs it by hand and `["public", "--dry"]` writes nothing. A
refusal names what it would have carried (a forbidden word, another project, the scrub): fix that in the Set by a
landing, never by editing the public repository.

`["public", "--reroot"]` puts one commit with no parent in place of the public Set's whole history, once, and pushes
nothing. A mirror the public Set was carried to before then needs `["mirror", "<remote>", "set",
"--replace-history"]`, and every `set.pin` made before it must be landed again, so run it only when the person asks
for it.

## What CI built

`["store"]` (or `["store", "show"]`) lists what the Store holds for the project of `cwd` at HEAD; `["store", "show",
"<project>", "<ref>"]` for another. `["store", "path", "<project>", "<ref>", "<artifact>"]` gives a kept file's path,
hashed again first; given a name the Store does not hold at that commit, it lists the names it does hold, so take one
of those rather than running checks again. Take built files from there; consumers never read another project's build
folder. `["store", "add", "<file>", "--as", L, "--source", S, "--reason", R]` seeds bytes no container can build: it
is the one seeding step, which `set third add` and `set hold add` build on.
