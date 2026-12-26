# MCP

`wb mcp` serves Workbench to an MCP client on stdio, so a program that speaks the Model Context Protocol operates
Workbench with tools of its own and need not compose command lines. It is ten tools and six skills:

- **Tools**, each a thin form of a verb: `commands` and `describe` find a command, `run` starts one and waits for
  its envelope, `job`, `jobs`, `logs` and `status` read, `cancel` ends a job, and `cli` runs the verbs that act on a
  folder or the machine, and no others (one list, `wb.mcp.CLI_VERBS`, which the instructions, the tool's
  description and the start skill all name). An answer is the few lines `wb job` prints; `detail="full"` gives the
  whole envelope.
- **Each session is its own caller.** Jobs the server submits carry the caller `mcp:<client>:<session>`: the
  client's name (`client` when it gives none a caller can carry), and `WB_SESSION` when the client's environment
  sets it, else the variable `[mcp] session_env` in machine config names (a client that already gives each session
  its own variable; none by default), else the server's process id and start time. A session of more than 40
  characters is cut and ends in a digest of the whole.
  `jobs(mine=true)`, `job()` with no id, and a Set label a `cli` verb writes are that session's alone, not every
  session of the same client's; with the process id, a reconnect starts a fresh caller. `status()` names the caller
  and the release this server runs.
- **Usage errors name the tools.** `run` refuses a parameter the command does not take before a job is made of it,
  and a `usage` answer points at `describe(command=...)`, not at `wb help`, with no logs pointer (a usage error logs
  nothing worth reading).
- **Long work outlives the call.** A client ends a tool call after a fixed time (600 s by default), so no call
  waits longer than a minute less than that: 540 s, or a minute under `MCP_TOOL_TIMEOUT` (milliseconds) when the
  server's environment sets it (the `env` of its entry in the client's config). A job still going is followed with
  `job`. A verb `cli` started and still going is answered as `running` with an id of its own (`v_...`):
  `job(job="v_...", wait=...)` follows it, `jobs` lists it, `logs` reads its output, and `cancel` stops it. The
  verb runs under a keeper process of its own (`wb.verbs`, its folder under `~/.local/state/wb/verbs`), so neither
  the call ending nor the server going stops it, and a `play`'s GPU lane lives exactly as long as the session. Only
  its `timeout` (default an hour) or `cancel` stops it, as Ctrl+C would, so its own clean-up runs: a play stops its
  game server (up to 180 s) and releases the lease. What still runs 300 s later is killed with its process group.
- **Skills** (`sdk/python/wb/skills/`), which say how to use them: `start`, `checks`, `land`, `play`, `spend` and
  `diagnose`. They are served through MCP's
  [Skills extension](https://modelcontextprotocol.io/extensions/skills/overview): a client lists them by name and
  description, and reads a skill's files only when it loads that skill, each file checked against the SHA-256 and
  size its entry names. Until then a client holds the tools' descriptions and one line per skill.

It speaks protocol revision 2026-07-28, in which every request names its version and nothing is remembered between
requests, and it answers the `initialize` handshake of the revisions before it. A client without the Skills extension
still reads the skills as resources (`skill://start/SKILL.md`), and the server's instructions name that resource
first, since not every client loads skills by name.

Approval stays yours. `approve` puts a quote to you through the client, which shows the question and returns your
answer; a client that cannot ask, or that answers no one asked, is told the command you run in a terminal, and that
answer never offers `approve` again. `cli` refuses `approve`, the verbs that change the
service itself (`up`, `down`, `restart`, `deploy`, `host`, `build`, `dev`, and `config reload --restart`) and
`gpu run`, which runs any command.
This keeps a client from approving or redeploying by mistake; it is no boundary against a program that can already
run commands as you.

A deploy does not leave a client's server behind. The server is a client of the release it started from, and once a
deploy has put another release in service the daemon refuses its jobs as another release's code. The server then
starts the new release's `wb mcp` in its own place, on the same pipes: the refused calls are made once more by the
new code and answered under their own ids, and what the client sent meanwhile goes to the new code too. A `cli` verb
is not made twice, since it may act before it submits: when the release has changed, the server swaps before it runs
the verb. A call that only waits on a job or a verb (`run` after it submitted, `cli` once its verb runs, `job`)
stops waiting and the new release takes up the wait under the same id; the verb itself goes on under its keeper and
stays followable by `job`. Other calls still running finish first. Should the swap fail, or the new release be
refused as well, the answer says `the release changed; reconnect the wb MCP server`; the daemon says the same to
every MCP server and to the verbs one runs, and keeps `run wb deploy` for a terminal's CLI. A swap is not silent:
the first answer after it carries `wb: this server moved from release A to B after a deploy` as a content item of
its own, and `status()` says from then on which release the server runs and that a deploy moved it there.

`wb mcp --config` prints the entry a client's config takes. The entry starts the release in service through its
link, so it stays right through every deploy:

```json
{"mcpServers": {"wb": {"command": "<releases>/current/bin/wb", "args": ["mcp"]}}}
```

`wb mcp --list` prints the tools and the skills. A skill is a folder holding `SKILL.md`, whose frontmatter names it
(`name`, the folder's own name) and says when to load it (`description`), each a plain or double-quoted string;
`tests/test_mcp.py` holds every shipped skill to that, and to the files and tools it refers to.
