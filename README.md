<p align="center"><img src=".github/assets/banner.svg" alt="Workbench Reloaded by Orthrus Research" width="100%"></p>

<p align="center">
<a href="#status"><img alt="Status: in development" src="https://img.shields.io/badge/status-in%20development-000000?style=flat-square&labelColor=000000"></a>
<a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-000000?style=flat-square&labelColor=000000"></a>
<a href="https://discord.gg/qCVqhXtSzR"><img alt="Discord" src="https://img.shields.io/badge/discord-join-000000?style=flat-square&labelColor=000000"></a>
</p>

Rich tooling for Minecraft developers, 1.12.2 first, behind one terse API. Ask Workbench for a command,
get a promise back at once, and receive one predictable result: a `wb/result/v1` envelope, the same shape for
every command and in every language.

```sh
wb up                                                     # start the local container (localhost only)
wb ls                                                     # every command, active or not, and why
wb run frames.compare reference=/srv/work/ref candidate=/srv/work/cand profile=near --out /srv/work/out/cmp-01
wb run vast.offers gpu="RTX 3060" max_dph=0.10
wb run plan.run plan=/srv/work/plans/turn.toml --out /srv/work/out/turn-01
```

```python
import wb
result = wb.run("frames.compare", reference=ref, candidate=cand, profile="near").result()
result.outcome, result.data.failed          # "finding", ["07.png"]
```

## Status

In development. [CHANGELOG.md](CHANGELOG.md) lists what has changed. Workbench Reloaded succeeds Workbench.

## How it fits together

The core, a local daemon in a container, discovers modules, schedules their commands as durable jobs and serves them on
localhost with a token. A host runner does the work that needs the machine itself, such as game sessions on the local
GPU. SDKs cover Python (with the `wb` CLI), Node/TypeScript, Java and PowerShell; the Node/TypeScript, Java and
PowerShell SDKs are clients only. `wb mcp` serves the commands and jobs as tools over the Model Context Protocol.

<!-- begin generated modules: python tools/command_tables.py writes this table from the module manifests -->
| Module | What it does | Commands |
|---|---|---|
| `assets` | Assets and resource packs: content JSON generated from one manifest, reference blockstates copied from the client JAR into a pack complete but for its textures, and texture readability metrics. | `generate`, `blockstates`, `texture-metrics` |
| `build` | Builds with receipts and reproducible archives. | `receipt`, `archive` |
| `ci` | Run a project's checks, gate pushes on them, and keep commits clean. | `run`, `host-run`, `sandbox-run`, `status`, `scrub`, `matrix` |
| `content` | Content and data: modpack scripts, recipes and placement data, read without running the game. | `scripts`, `recipe-graph`, `placement` |
| `drive` | Workload drivers: what a game session is made to do and see. Tours checked before a session plays them, camera paths made from keyframes and checked against the frames captured along them, and block galleries laid out for review. | `tour-lint`, `path`, `path-check`, `gallery`, `send` |
| `frames` | Score captured frames: pass or fail against references, capture noise, wrong-view checks, and PSNR/SSIM quality (from Quadrature's frames.py). | `compare`, `measure`, `check`, `quality` |
| `github` | A runner for the gate (gate/): lease a pull request's run from it, check the commit in the sandbox (ci.sandbox-run) by the judged branch's checks, and send the verdict signed with this machine's own key, from which the gate posts wb/gate. | `runner-key` |
| `jar` | Static analysis of compiled mods: class files, references and what each JAR patches. | `audit`, `survey`, `index`, `references`, `hook-targets`, `diff` |
| `lab` | Game sessions: native client sessions on the host through wb-host (instances, the GPU lease, the lab home), and headless dedicated-server sessions in the container. | `resolve`, `install-server`, `pack`, `assemble`, `build`, `run`, `send`, `keep`, `server` |
| `ledger` | Formal results, costs and market prices in one queryable database. | `query`, `runs`, `findings`, `show`, `costs`, `calls`, `add-run`, `add-finding`, `supersede`, `link-run`, `add-machine`, `prune`, `import`, `import-ci`, `import-results`, `import-json`, `parse-log` |
| `mixin` | Mixin and patches: verifying Mixin and patch application without the game. | `remap-proof`, `apply`, `doctor` |
| `plan` | Declarative turns and campaigns: pinned inputs, a declared protocol, steps that are Workbench commands; checked first, then run on the host. | `check`, `run` |
| `probe` | Probes and harnesses: JVM runs without the game. Small Java programs compiled against an artifact and run in throwaway JVMs on known JDKs. | `jdk-matrix`, `api-consumer` |
| `profile` | Profiling and diagnostics of Java game processes and the GPU they run on: JFR recordings over time windows, cost charged to the code that incurred it, native memory by owner, the JFR settings that feed them, and whole-device GPU telemetry sampled beside a run and read by window. | `jfr`, `attribute`, `memory`, `settings`, `gpu-sample`, `gpu-report` |
| `release` | Publish built mod artifacts to GitHub and Forgejo releases, Modrinth, CurseForge, Maven repositories, Maven Central and our own Maven mirror: checked against the publication allow-list, quoted as a plan, sent only after an explicit yes; a project's release goes to all its channels on one yes. | `check`, `publish`, `ship`, `status` |
| `render` | Rendering: shader pack checks (the pack contract, every stage compiled and linked per profile, driver hazards), whether a pack really loaded, and GL qualification of a card. | `validate`, `load-verdict`, `gl-gate`, `gl-run` |
| `runs` | Run custody (from orun): steps in a clean tree at an exact commit, repeated runs, interleaved A/B with paired statistics, and evidence records that refuse a comparison of runs differing in more than their treatment. | `at-commit`, `repeat`, `ab`, `evidence`, `compare-evidence`, `stats`, `workload-guard`, `interleaved` |
| `selftest` | Exercises the core: echo, sleep, fail, a zero-cost approval, and a call into another command. | none listed (plumbing: docs/commands.md) |
| `set` | The Set's commands: a landing and what it would reach, plumbing of wb land. Commands of `ci`. | none listed (plumbing: docs/commands.md) |
| `share` | A shared space for a team's files: a bucket of an S3-compatible service (such as Cloudflare R2) each developer reaches with an access key of their own, with share/ kept until removed and tmp/ cleared a day after a put; put, get, list, read and remove files, and make a link anyone may download one file from until it expires. | `put`, `get`, `list`, `read`, `remove`, `link` |
| `source` | Formatting, lint and determinism of source code. | `format`, `strict-math` |
| `store` | The Store's commands: what it keeps, checked, refilled, carried and fetched. Commands of `ci`. | `verify`, `refill`, `export`, `import`, `platform` |
| `toolchain` | JDKs, pinned inputs, dependency repair and the rescue repository. | `jdk`, `pins`, `patch`, `repo-add`, `repo-list`, `repo-verify`, `repo-init`, `gradle-home` |
| `vast` | Rent GPU machines on Vast.ai, run bundles on them, and record market prices and charges. | `offers`, `market`, `charges`, `instances`, `destroy`, `keys`, `rent`, `probe`, `bundle-check`, `bundle-launch` |
| `world` | Worlds on disk and as generated: what a stopped save holds, how two worlds differ (save by save or by digest), and a generator's windows against golden digests, sampled without the game. | `read`, `diff`, `digest-diff`, `light-diff`, `golden`, `preview` |
<!-- end generated modules -->

Every command, where it runs and what it does: [docs/commands.md](docs/commands.md), generated from the same manifests.

## Requirements

- Linux, with Docker or Podman. Only Docker as root has run end to end so far; the other engines and an installed
  server need `[core.deployment] untested = true` ([deployment](docs/deployment.md)).
- Python 3.13 or newer on the host.

## Running

Copy `config.example` to `~/.config/wb` and edit it, then from a checkout:

```sh
bin/wb build    # build the container image
bin/wb up       # start the local container
bin/wb ls       # every command, active or not, and why
```

## CI

`wb check` runs a project's checks in a clean container, and a pre-push hook refuses a commit they have not passed
([docs/ci.md](docs/ci.md)).

## Developing

```sh
python tests/run_all.py            # every suite, 8 at a time (--jobs 1: one by one); --quick skips the SDK and host suites
python image/pins.py check         # image locks match image/pins.toml and image/jdks.toml
python image/pins.py refresh       # resolve the JDKs image/jdks.lock lacks (--update KEY: again)
python schema/generate.py --check  # SDK envelope types match the schema
wb build                           # docker build -f image/Dockerfile -t wb-core:dev .
```

## Documentation

| | |
|---|---|
| [Commands](docs/commands.md) | every command, where it runs and what it does |
| [How it fits together](docs/architecture.md) | the core, host runner, GPU lease, SDKs, job ids, exit codes |
| [Deployment](docs/deployment.md) | workstation and server, container engines, releases |
| [CI](docs/ci.md) | checks, the push gate, writing checks |
| [Game sessions](docs/game-sessions.md) | sessions without a launcher, instances |
| [Config layers](docs/config.md) | shared and machine configuration |
| [Money](docs/money.md) | quotes, approvals and spending |
| [MCP](docs/mcp.md) | the MCP server and its skills |
| [Artifact rescue](docs/artifact-rescue.md) | keeping dependencies that may disappear |
| [Vocabulary](docs/vocabulary.md) | the words Workbench uses |

## Community

Questions and discussion: [Discord](https://discord.gg/qCVqhXtSzR). Bugs and requests: this repository's issues. Security
reports: [SECURITY.md](https://github.com/orthrus-research/.github/blob/main/SECURITY.md). Pull requests are welcome; see
[CONTRIBUTING.md](https://github.com/orthrus-research/.github/blob/main/CONTRIBUTING.md).

## License

[Apache License 2.0](LICENSE), except `modules/tools`, which keeps its own license (NRR 1.0). See
[NOTICE.md](NOTICE.md).

---

<sub>Workbench Reloaded is an [Orthrus Research](https://orthrus.cc) project ·
[All projects](https://orthrus.cc/projects) · [Texts](https://orthrus.cc/texts) ·
[Discord](https://discord.gg/qCVqhXtSzR)</sub>
