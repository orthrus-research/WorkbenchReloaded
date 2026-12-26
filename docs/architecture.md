# How it fits together

- **The core** (`core/wb_core`, standard library only) reads a config folder, discovers modules from their
  static `module.toml` manifests, decides which commands are active, keeps every job durably in SQLite, schedules
  them (one GPU job per machine, CPU jobs within a budget, measurements on a quiet machine), runs each in its own
  worker process, caches deterministic commands, and serves `/v1` on localhost with a bearer token.
- **Modules** (`modules/*`) are add-ons that declare commands, parameters, requirements and results. There is one
  module per kind of operation in Minecraft modding, so a utility lands beside its kin: what a JAR contains is
  `jar.*`, a world on disk is `world.*`, a build's provenance is `build.*`. `plan` orchestrates commands of every
  kind.
- **The host runner** (`host/wb_host`, `wb host serve`) runs declared routines natively on the host (game
  sessions on the local GPU) under a GPU lease that every GPU user on the machine follows: one lock file and a folder
  of lanes. Launchers join a held lease through `WB_TURN_TOKEN` (or variable names of their own, `[runner]
  token_env`). A lane records its holder's pid with that process's start time, and one marked running whose holder
  is gone (or whose pid is another process's now) is cleared the next time the lanes are read, saying so. `wb gpu`
  shows the holder, the waiters in the order they are served and what is stuck (a holder alive but silent, a lease
  held past its limit); `wb gpu run
  [--note T] [--limit D] [--detach] [--quiet] -- <command>` gives any command a turn in a lane of its own (one that
  was waiting keeps its place when started again, and a detached one outlives its shell); `wb gpu leave <lane>`
  withdraws one. A waiting lane may let named lanes go before it (a quiet play does, for the jobs it waits for), and
  `wb gpu` says so. Between two holders the lease is free for 15 seconds, or for 2 after a clean end with the video
  memory back and no quiet taker next.
- **SDKs** (`sdk/`) for Python (with the `wb` CLI), Node/TypeScript, Java and PowerShell,
  their envelope types generated from `schema/envelope.schema.json`. The Node/TypeScript, Java and PowerShell SDKs
  are clients only: they speak HTTP to `/v1`. In Python the client (`wb`, `wb.client`, `wb.types`, `wb.config`) is
  standard library only and runs from `sdk/python` alone; the CLI's other verbs, the host-side ones (`wb up`,
  `deploy`, `gc`, `gpu`, `play`, `land`, `work`, `setup`) among them, use the tree they run from (the core, the host
  runner, the tools engine) and run from a checkout or a release.
- **One identity for what Workbench started.** A daemon job is `j_...`; a verb the MCP `cli` tool started runs
  under a keeper (`v_...`); a game session `wb play` started is a play (`p_...`). The keeper and the play register
  with the daemon as activities, beat every 10 s and end with their exit code (one that stops beating is `lost` after
  60 s). `wb jobs` lists all three in one table with a `KIND` column (`--kind job|verb|play`; a lost row stays a
  day), `wb status` counts them (`running: 2 jobs, 1 verb, 1 play`), and `wb job ID [--wait D]`, `wb logs ID` and
  `wb cancel ID` take any of the ids. A verb's log is its
  keeper's output, a play's its session's consoles. Cancel works only on the host that started one: it signals the
  recorded pid once its start time says it is still the same process, and closes a play's open session through
  its commands file first. A play whose daemon does not answer runs anyway and says it is not listed.
- **`wb mcp`** serves the commands and jobs as tools to an MCP client, with skills that say how to use them
  (see [MCP](mcp.md)).

The Store's and the Set's commands are filed under `store.` and `set.` (`store.verify`, `set.land`), though `ci` owns
them. The old names (the former standalone tools' `tools.*`, `ci.store-*`, `ci.land`, `ci.reach`, and the retired
commands that answered with what replaced them) were served through 0.1.0 and are gone: a name that is not a command
is answered with the names it is close to (`unknown command 'ci.store-verify'. Did you mean store.verify?`). A former
name a manifest keeps for a later rename (`aliases`) is counted at each use, and `wb doctor --migration` lists the
ones used in the last 30 days.

## Exit codes

`0` ok, `1` finding, `2` usage, `3` environment, `4` cancelled or interrupted, `5` still pending, `6` awaiting
approval. A settled envelope's `code` is the same number.
