# Verbs for the `cli` tool

`cli(args=[verb, ...], cwd=<folder>)` runs a verb as a terminal would and answers with its exit code and what it
printed. Most verbs take `--json`. Give `cwd` whenever the verb reads the folder it stands in.

## The folder you stand in

| Verb | Does |
|---|---|
| `check [name ...]` | runs the checks of the worktree in `cwd`, its uncommitted changes included; no names: the gate list. `--with project=<ref or folder>` builds against another project's files (no pass is recorded); `--timeout 30m` |
| `work` | this folder: its project, branch, changes, and whether its tree passed. `--all`: every project's worktrees |
| `work start <branch> <project> ...` | a Work: one worktree per project on one branch, cut from each remote's default branch (from its set line while that branch is behind it) |
| `work add <project>`, `work adopt <path>`, `work sync`, `work finish` | another member; take in a worktree made by hand; move the folder's `.set` to the head; remove members that hold nothing unsaved (`--remote`: and each merged branch on its remote) |
| `work link [--as <name>] <path> ...`, `work unlink <path>` | join worktrees another tool keeps (a worktree manager's) to a Work where they are, which `adopt` refuses to move under a `[workspace] external` folder; take one out again. `finish` and `sweep` name linked members and leave them to their tool |
| `work sweep` | every Work under the work root, one line each: finished (every member merged, nothing unsaved) or what keeps it; removes nothing. `--yes` finishes the finished ones and removes the folders finished Works left empty, which is the person's to ask for |
| `land [project=<ref> ...]` | lands HEAD of the worktree in `cwd` (or the named refs) in the Set. `land` refuses what `--dry` would find before anything moves; `--dry` publishes nothing, for a worker who will not land |
| `store [show] [project] [ref]` | what the Store holds for a project at a commit. `store path <project> <ref> <artifact>` gives a kept file's path; `store add <file> --as <label> --source <where> --reason <why>` seeds bytes no container builds |
| `play [project][@ref][:launch]` | resolves a launch, builds its instance and plays a session (see the `play` skill) |
| `session [show\|console\|send\|close\|keep] <id> ...` | a game session by the id `play` prints, from any folder: no words lists the running and newest sessions; `show` reads its session.json, `console` sends a server line, `send <action> [<JSON>]` a request to its client (`--agent`: the drive agent), `close` ends an open one, `keep --reason` keeps it (see the `play` skill) |
| `rent [project][@ref][:launch] --tour <file> --gpu <card> --max-dph <USD>` | resolves a launch, makes and checks its rental bundle and quotes the card's cheapest offer; stops at the quote (exit 6) for the person's yes (see the `spend` skill). `--cap 90m`, `--disk <GB>` |

## The machine

| Verb | Does |
|---|---|
| `set [show]` | the Set: its lines against their branches, holds, third entries, platform, `doctor.exempt` entries and open landings. `set hold add`, `set hold drop`, `set third add`, `set platform` and `set doctor-exempt add` or `drop` each change it by one landing, a lander's (see the `land` skill) |
| `gpu` | who holds the GPU lease and who waits. `gpu stuck` lists only what needs a person; `gpu leave <lane>` withdraws a lane |
| `doctor` | this machine's health, each finding with its fix: stale hook stubs, stuck lanes, old config keys, the daemon and the host runner; exit 1 only on one (`status --doctor` is the same) |
| `doctor --migration` | what still ties each project to the old routes, with file and line; `--prose` reads Markdown for sibling commits too |
| `config show [--origin]` | the merged config, each value with the layer and line it came from |
| `gc` | lists what the retention rules would remove, with a digest. `gc --yes <digest>` removes exactly that list |
| `setup --report` | scrubs unpushed commits and ref names and changes nothing |
| `backup [--to <folder>]` | copies the job database, the ledger and the scrub rules off this drive |
| `mirror <remote> [--dry]` | carries the Set's lines to a mirror remote machine config lists (as snapshots without history where it says `history = false`); `--dry` sends nothing; `--replace-history` replaces, once and by force, the history such a mirror still holds: a lander's, only when the person asks |
| `public [--dry]` | brings the public Set to the Set's head; `land` runs it after each Set move; `--reroot` starts its history again, once: only when the person asks |
| `schema` | the daemon's API schema, as JSON |

## Not run from here

`approve` is the person's. `up`, `down`, `restart`, `build`, `deploy`, `host`, `dev` and `hook` change or serve
the service itself and belong to a terminal, as does `gpu run -- <command>`, which gives any command a turn under
the GPU lease. `run`, `job`, `jobs`, `logs`, `cancel`, `ls` and `help` have tools of their own (`ls` is
`commands`, `help` is `describe`), which answer in fewer words, and `cli` refuses them; `job`, `logs` and `cancel`
take a verb's (`v_...`) or a play's (`p_...`) id as well as a job's.
