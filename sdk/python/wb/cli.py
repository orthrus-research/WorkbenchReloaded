"""``wb``: the terse front end. Workbench's own options are flags; a command's parameters are key=value.

    wb up | down | status | build
    wb restart [--wait 10m | --now]      drain, then restart the release in service and the host runner
    wb ls [module]                       commands, active or inactive, with reasons
    wb help vast.rent                    parameters, requirements, result schema
    wb run frames.compare reference=a/ candidate=b/ profile=near [--out DIR] [--json] [--detach] [--fresh]
    wb job [ID] [--wait 10m] | wb jobs [--kind job|verb|play] [--state S] | wb logs [MODULE|ID] [-n N]
    wb approve JOB --quote Q [--via relayed] | wb cancel ID
                                         an ID is a daemon job (j_...), a verb's keeper (v_...) or a play (p_...)
    wb config show [--origin] | wb schema
    wb gc [--list] [--only CLASS] | wb gc --yes DIGEST | wb gc --rules | wb gc --nightly
    wb host serve | install | status
    wb gpu [run [--note T] [--limit D] [--detach] [--quiet] -- CMD | leave LANE | stuck]
    wb play [PROJECT][@set|@head][:LAUNCH] [--from F] [--name N] [--tour F] [--measure] [--debug S] ...
            [--driver D [-- ARG...]]
    wb session [show|console|send|close|keep] ID ...   a game session by its id (wb session lists them)
    wb rent [PROJECT][@set|@head][:LAUNCH] --tour F --gpu CARD --max-dph USD [--cap 90m] [--disk GB]
    wb deploy [--commit SHA] [--wait 10m | --now] [--override REASON]
    wb dev VERB ...                      the CLI of the Workbench working tree you stand in, on purpose (WB_DEV=1)
    wb mcp [--list | --config]           serve Workbench to an MCP client on stdio: its tools and its skills

Exit codes: 0 ok, 1 finding, 2 usage, 3 environment, 4 cancelled or interrupted, 5 still pending,
6 awaiting approval (the quote and a ready-made prompt are printed; with --json, as JSON).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import compose
from . import config as wbconfig
from .client import EXIT_AWAITING_APPROVAL, Client, Envelope, WbError, caller

MARK = {"ok": "ok", "finding": "FINDING", "usage": "USAGE", "environment": "ENVIRONMENT"}


def _duration(text: str | None) -> float | None:
    if text is None:
        return None
    units = {"s": 1, "m": 60, "h": 3600}
    text = text.strip()
    if text[-1] in units:
        return float(text[:-1]) * units[text[-1]]
    return float(text)


def parse_params(pairs: list[str], schema: dict | None) -> dict:
    params = {}
    properties = (schema or {}).get("properties", {})
    for pair in pairs:
        if "=" not in pair:
            raise SystemExit(f"wb: parameters are key=value, got {pair!r}")
        key, value = pair.split("=", 1)
        spec = properties.get(key, {})
        structured = spec.get("type") in ("array", "object")
        if value[:1] in "[{":
            try:
                value = json.loads(value)
            except ValueError as error:
                if structured:
                    raise SystemExit(f"wb: {key}={value} is not JSON ({error}); for a list, repeat the key "
                                     f"({key}=a {key}=b), or quote the JSON so the shell keeps its quotes") from None
        item_format = (spec.get("items") or {}).get("format") if spec.get("type") == "array" else None
        if (spec.get("format") in ("path.in", "path.out") or item_format in ("path.in", "path.out")) \
                and isinstance(value, str) and value and not os.path.isabs(value) and not value.startswith("/"):
            value = str(Path(value).resolve())
        if spec.get("type") == "array" and not isinstance(value, list):
            value = [value]  # a list parameter: repeat the key (runs=A runs=B) or pass JSON
        if key in params and isinstance(params[key], list):
            params[key] = params[key] + (value if isinstance(value, list) else [value])
        else:
            params[key] = value
    return params


def _memory(value) -> str:
    if not isinstance(value, (int, float)):
        return ""
    return f", peak {value / 2**30:.2f} GiB" if value >= 2**30 else f", peak {value / 2**20:.0f} MiB"


def check_lines(data: dict) -> list[str]:
    """The checks a ci.run or ci.host-run ran, from the engine's run summary in its data: each job's status, time
    and peak memory (the most its steps' process trees held at once), then each step's."""
    engine = data.get("engine")
    results = engine if isinstance(engine, list) else [engine] if isinstance(engine, dict) else []
    lines = []
    for result in results:
        for name, job in ((result or {}).get("jobs") or {}).items():
            if not isinstance(job, dict) or not job.get("steps"):
                continue  # skipped, or passed already: nothing ran
            seconds = sum(step.get("seconds") or 0 for step in job["steps"])
            lines.append(f"  check {name}: {job.get('status')}, {seconds:.1f} s{_memory(job.get('peakRssBytes'))}")
            for step in job["steps"]:
                lines.append(f"    {step.get('name')}: exit {step.get('exitCode')}, {step.get('seconds')} s"
                             f"{_memory(step.get('peakRssBytes'))}")
    return lines


def print_envelope(env: Envelope, as_json: bool):
    if as_json:
        print(json.dumps(env, indent=1, default=str))
        return
    print("\n".join(envelope_lines(env)))


def envelope_lines(env: Envelope, more: str = "--json") -> list[str]:
    """An envelope as the lines ``wb job`` prints. ``more`` names what gives all of its data, for a caller that
    is not this CLI."""
    lines: list[str] = []
    add = lines.append
    state = env.get("state")
    if state == "awaiting_approval":
        approval = env.get("approval") or {}
        quote, prompt = approval.get("quote") or {}, approval.get("prompt") or {}
        add(f"awaiting approval  {env['command']}  {env['job']}")
        add(f"  {prompt.get('question', '')}")
        for key in ("card", "driver", "host", "dph", "cap_minutes", "max_cost", "currency", "expires_at"):
            if key in quote:
                add(f"  {key}: {quote[key]}")
        add(f"  approve: wb approve {env['job']} --quote {quote.get('id')}")
        return lines
    if state != "settled":
        add(f"{state}  {env['command']}  {env['job']}  {env.get('summary') or ''}".rstrip())
        if (env.get("waiting") or {}).get("reason"):
            add(f"  waiting: {env['waiting']['reason']}")
        return lines
    timings = env.get("timings") or {}
    add(f"{MARK.get(env.get('outcome'), env.get('outcome'))}  {env['command']}  {env['job']}"
        f"{'  (cached)' if (env.get('cache') or {}).get('hit') else ''}  {env.get('summary') or ''}".rstrip())
    for reason in env.get("reasons") or []:
        add(f"  - {reason.get('detail')}" + (f"  (fix: {reason['fix']})" if reason.get("fix") else ""))
    data = env.get("data") or {}
    if data:
        text = json.dumps(data, default=str)
        add("  data: " + (text if len(text) < 400 else text[:400] + f" ...  (all of it: {more})"))
    for line in check_lines(data):
        add(line)
    for item in env.get("measurements") or []:
        add(f"  {item['name']} = {item['value']}{' ' + item['unit'] if item.get('unit') else ''}")
    for item in env.get("outputs") or []:
        add(f"  -> {item['name']}: {item['host_path']}")
    if env.get("cost"):
        cost = env["cost"]
        add(f"  cost: {cost.get('amount')} {cost.get('currency', 'USD')}")
    if timings.get("phases"):
        add("  phases: " + ", ".join(f"{k} {v:.1f}s" for k, v in timings["phases"].items()))
    return lines


def _client() -> Client:
    return Client()


def cmd_run(args) -> int:
    client = _client()
    try:
        described = client.command(args.command)
    except WbError as error:
        print(f"wb: {error}", file=sys.stderr)
        return 2
    params = parse_params(args.params, described.get("params"))
    out = str(Path(args.out).resolve()) if args.out and not os.path.isabs(args.out) else args.out
    job = client.submit(args.command, params, out=out, fresh=args.fresh, locks=list(args.lock or []))
    if args.detach:
        print(job.id if not args.json else json.dumps(job.envelope, indent=1))
        return 0
    if not args.quiet:
        print(f"wb: {job.id}  {args.command}  (wb job {job.id})", file=sys.stderr)
        _follow(client, job.id)
    env = job.wait(_duration(args.timeout))
    print_envelope(env, args.json)
    return env.exit_code


def _follow(client: Client, job: str):
    """Streams what a job waits for and its notices to stderr while it runs; stdout stays the one envelope."""
    import threading

    def stream():
        try:
            for event in client.events(job):
                kind, data = event.get("kind"), event.get("data") or {}
                if kind == "waiting":
                    print(f"wb: waiting: {data.get('reason')}", file=sys.stderr)
                elif kind == "state" and data.get("state") in ("running",):
                    print("wb: running", file=sys.stderr)
                elif kind == "log" and data.get("level") in ("WARNING", "ERROR"):
                    print(f"wb: {data.get('msg')}", file=sys.stderr)
                elif kind == "child":
                    print(f"wb: started {data.get('command')} {data.get('job')}", file=sys.stderr)
        except Exception:  # noqa: BLE001 - following is a courtesy; the wait below decides the result
            return

    threading.Thread(target=stream, name="follow", daemon=True).start()


def cmd_jobs(args) -> int:
    from .activity import listing, row_line
    from .client import idle_note
    rows, hidden = listing(_client(), kind=args.kind, state=args.state, command=args.command, limit=args.limit,
                           mine=caller() if args.mine else None, every=bool(args.json or args.all))
    if args.json:
        print(json.dumps([item for _, item, _, _ in rows], indent=1, default=str))
        return 0
    for kind, item, count, since in rows:
        print(row_line(kind, item, count, since))
    if hidden:
        print(idle_note(hidden, "--all"))
    return 0


def cmd_ls(args) -> int:
    commands = _client().commands(all=args.all)
    if args.json:
        print(json.dumps(commands, indent=1))
        return 0
    for item in commands:
        # the owning module, or the prefix it is filed under (wb ls store lists ci's store.verify too)
        if args.module and args.module not in (item["module"], item["name"].partition(".")[0]):
            continue
        flags = "".join(f for f, on in (("$", item["spends"]), ("=", item["deterministic"])) if on)
        state = "active  " if item["active"] else "inactive"
        print(f"{state} {item['name']:<28} {flags:<2} {item['summary']}")
        for reason in item.get("reasons", []):
            print(f"           - {reason['detail']}  (fix: {reason['fix']})")
    return 0


def cmd_help(args) -> int:
    item = _client().command(args.command)
    if args.json:
        print(json.dumps(item, indent=1))
        return 0
    print(f"{item['name']} {item['version']}: {item['summary']}")
    print(f"  {'active' if item['active'] else 'inactive'}; runs on {', '.join(item['runs_on'])}"
          f"{'; spends money (needs approval)' if item['spends'] else ''}"
          f"{'; deterministic (cached)' if item['deterministic'] else ''}")
    props = item["params"].get("properties", {})
    required = set(item["params"].get("required", []))
    for name, spec in props.items():
        kind = spec.get("format") or spec.get("type") or ("enum " + "|".join(map(str, spec.get("enum", []))))
        extra = "" if name in required else f" = {json.dumps(spec.get('default'))}" if "default" in spec else " (optional)"
        print(f"  {name}: {kind}{extra}{'  ' + spec['description'] if spec.get('description') else ''}")
    for reason in item.get("reasons", []) + item.get("warnings", []):
        print(f"  ! {reason['detail']}  (fix: {reason['fix']})")
    return 0


def cmd_approve(args) -> int:
    try:
        env = _client().job(args.job).approve(args.quote, args.via)
    except WbError as error:
        print(f"wb: {error}", file=sys.stderr)
        envelope = (error.body or {}).get("envelope")
        if envelope:
            print_envelope(Envelope(envelope), args.json)
        return EXIT_AWAITING_APPROVAL if error.status == 409 else 3
    if args.no_wait:
        print_envelope(env, args.json)
        return 0
    env = _client().job(args.job).wait()
    print_envelope(env, args.json)
    return env.exit_code


def _unknown(ident: str) -> int:
    print(f"wb: no job, verb or play has the id {ident}", file=sys.stderr)
    return 2


def cmd_cancel(args) -> int:
    from . import activity
    client = _client()
    if not args.job.startswith(("v_", "p_")):
        try:
            env = client.job(args.job).cancel()
        except WbError as error:
            if error.status == 404 and activity.shaped(args.job):
                return _unknown(args.job)
            raise
        print_envelope(env, args.json)
        return 0
    found = activity.look(client, args.job)
    if found is None:
        return _unknown(args.job)
    try:
        said = activity.stop(found, tell=lambda line: print(f"wb: {line}", file=sys.stderr))
    except activity.Refused as error:
        print(f"wb: {error}", file=sys.stderr)
        return 3
    print(json.dumps({"id": args.job, "said": said}) if args.json else said)
    return 0


def cmd_logs(args) -> int:
    from . import activity
    client = _client()
    target = args.target
    if target and target.startswith(("v_", "p_")):
        found = activity.look(client, target)
        if found is None:
            return _unknown(target)
        try:
            text = activity.log_text(found, args.n)
        except activity.Refused as error:
            print(f"wb: {error}", file=sys.stderr)
            return 3
        print(json.dumps({"id": target, "lines": text.splitlines()}, indent=1) if args.json else text)
        return 0
    job = target if target and target.startswith("j_") else None
    if job:
        try:
            client.job(job).refresh()
        except WbError as error:
            if error.status == 404:
                return _unknown(job)
            raise
    module = None if job else target
    lines = client.logs(module=module, job=job, limit=args.n)
    if args.json:
        print(json.dumps(lines, indent=1, default=str))
        return 0
    for line in lines:
        if "line" in line:
            print(line["line"])
        else:
            print(f"{line['ts']} {line['level']:<5} [{line.get('module')}] {line.get('job') or '-'} {line['msg']}")
    return 0


def cmd_hook(args) -> int:
    from . import hooks
    return hooks.run(args.name, args.rest)


def cmd_setup(args) -> int:
    from . import setup
    return setup.main(args)


def cmd_deploy(args) -> int:
    from . import deploy
    return deploy.main(args)


def dev_tree(folder: Path) -> Path | None:
    """The Workbench working tree ``folder`` is in (a checkout or a linked worktree of Workbench), or None."""
    import subprocess
    done = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=folder, capture_output=True, text=True)
    top = Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None
    if top is not None and (top / "sdk" / "python" / "wb" / "cli.py").is_file() \
            and (top / "core" / "wb_core" / "__init__.py").is_file():
        return top
    return None


def cmd_dev(args) -> int:
    """``wb dev VERB ...``: runs the CLI of the Workbench working tree you stand in (else this CLI's own checkout),
    on purpose: as WB_DEV=1, it sends no commit, so the daemon's version handshake lets it through. The CLI on PATH
    is a release; this is how a working tree's CLI runs beside it."""
    import subprocess
    from .workspace import REPO
    if not args.rest:
        print("wb dev runs a verb with the working tree's CLI: wb dev status, wb dev run ci.run ...", file=sys.stderr)
        return 2
    tree = dev_tree(Path.cwd()) or (REPO if (REPO / ".git").exists() else None)
    if tree is None:
        print(f"wb: wb dev runs a Workbench working tree, and {Path.cwd()} is in none (this CLI is the release "
              f"{REPO.name}); cd into the Workbench checkout or one of its worktrees", file=sys.stderr)
        return 2
    os.environ["WB_DEV"] = "1"
    if tree.resolve() == REPO.resolve():
        return main(args.rest)
    from .platform import code_roots
    paths = code_roots(tree)
    env = {**os.environ, "WB_REPO": str(tree),
           "PYTHONPATH": os.pathsep.join(paths + [p for p in [os.environ.get("PYTHONPATH")] if p])}
    return subprocess.run([sys.executable, "-m", "wb", *args.rest], env=env).returncode

def cmd_work(args) -> int:
    from . import work
    return work.main(args)

def cmd_backup(args) -> int:
    from . import backup
    return backup.main(args)

def cmd_store(args) -> int:
    from . import store
    return store.main(args)


def cmd_land(args) -> int:
    from . import land
    return land.main(args)


def cmd_set(args) -> int:
    from . import setcmd
    return setcmd.main(args)


def cmd_public(args) -> int:
    from . import public
    return public.main(args)


def cmd_mirror(args) -> int:
    from . import mirror
    return mirror.main(args)


def cmd_gpu(args) -> int:
    from . import gpu
    return gpu.main(args)


def cmd_mcp(args) -> int:
    from . import mcp
    return mcp.main(args)


def cmd_play(args) -> int:
    from . import play
    return play.main(args)


def cmd_session(args) -> int:
    from . import session
    return session.main(args)


def cmd_rent(args) -> int:
    from . import rent
    return rent.main(args)

def _stand_ins(workspace, given: list, args) -> dict:
    """Each --with name=<ref|folder>: that project's checks run first on the commit (a folder: its would-be tree, as
    wb check takes one), so the Store holds its files; returns {name: tree} for the run that stands them in."""
    from .workspace import WorkspaceError, git
    client = _client()
    wanted = {}
    for item in given:
        name, sep, where = item.partition("=")
        project = workspace.projects().get(name)
        if not sep or project is None:
            raise WorkspaceError(f"--with {item!r}: name a registered project as <project>=<ref or folder>")
        folder = Path(where)
        commit = workspace.would_be(folder)["commit"] if folder.is_dir() else \
            git(project.repo, "rev-parse", "--verify", f"{where}^{{commit}}")
        print(f"wb: {name} stands in at {commit[:12]}: its checks first", file=sys.stderr)
        envelope = client.submit("ci.run", {"project": name, "commit": commit}).wait(_duration(args.timeout))
        if envelope.get("outcome") != "ok":
            raise WorkspaceError(f"{name} at {commit[:12]} did not pass its checks, so it cannot stand in: "
                                 f"{envelope.get('summary')}")
        wanted[name] = git(project.repo, "rev-parse", f"{commit}^{{tree}}")
    return wanted


def _check_status(args, project, top: Path) -> int:
    """wb check --status: ci.status for the HEAD of the worktree you stand in, not the registered checkout's."""
    if args.names or args.again or args.cold or args.keep_going or args.stand_in:
        print("wb: --status answers whether HEAD of this worktree passed its gate list; it takes no check names, "
              "--again, --cold, --keep-going or --with", file=sys.stderr)
        return 2
    envelope = _client().submit("ci.status", {"project": project.name, "checkout": str(top)}) \
        .wait(_duration(args.timeout))
    print_envelope(envelope, args.json)
    return envelope.exit_code


def cmd_check(args) -> int:
    """ci.run for the worktree you stand in: its project from the repository, the commit from HEAD, or the tree
    the host's git would commit when the worktree has changes. No commit= or checkout= to type. The host checks among
    the names (``on = "host"``, ``gpu = true``), or among the gate's when no name is given, go to ci.host-run
    instead, which runs them natively. ``--again``, ``--cold`` and ``--keep-going`` go to both. ``--status`` asks
    ci.status instead, for this worktree's HEAD."""
    from . import check
    from .workspace import Workspace, WorkspaceError
    try:
        workspace = Workspace()
        project, top = workspace.project_for(Path.cwd())
        if args.status:
            return _check_status(args, project, top)
        from . import setwork
        revision = setwork.resolve(workspace, Path.cwd())
        tree = workspace.would_be(top)
    except WorkspaceError as error:
        print(f"wb: {error}", file=sys.stderr)
        return 2
    common = {"project": project.name, "commit": tree["commit"], **({"set": revision} if revision else {}),
              **({"if_needed": False} if args.again else {}), **({"cold": True} if args.cold else {}),
              **({"keep_going": True} if args.keep_going else {})}
    if args.stand_in:
        try:
            common["stand_ins"] = _stand_ins(workspace, args.stand_in, args)
        except WorkspaceError as error:
            print(f"wb: {error}", file=sys.stderr)
            return 2
    where = check.split(workspace, project, tree["commit"], args.names)
    runs = []  # (where, command, params, names)
    if where["container"] or not where["host"]:
        params = dict(common)
        if where["container"]:
            params["checks"] = list(where["container"])
        runs.append(("in the container", "ci.run", params, where["container"]))
    if where["host"]:
        runs.append(("on the host", "ci.host-run", {**common, "checks": where["host"]}, where["host"]))
    what = (f"the working tree of {top} (tree {tree['tree'][:12]}, on {tree['head'][:12]})" if tree["dirty"]
            else f"{top} at {tree['commit'][:12]}")
    client = _client()
    jobs = []
    for place, command, params, names in runs:
        try:
            job = client.submit(command, params)
        except WbError as error:
            print(f"wb: {command} for {', '.join(names) or 'the gate'} {place}: {error}", file=sys.stderr)
            return 2
        jobs.append((place, names, job))
        if not args.quiet:
            listed = f" {place}: {', '.join(names) or 'the gate'}" if where["host"] else ""
            print(f"wb: {job.id}  check {project.name}: {what}{listed}  (wb job {job.id})", file=sys.stderr)
            _follow(client, job.id)
    envelopes = [(place, names, job.wait(_duration(args.timeout))) for place, names, job in jobs]
    if args.json and len(envelopes) > 1:
        print(json.dumps([env for _, _, env in envelopes], indent=1, default=str))
    else:
        for _, _, env in envelopes:
            print_envelope(env, args.json)
    if len(envelopes) > 1 or where["host"]:
        print("wb: ran " + "; ".join(f"{place}: {', '.join(names) or 'the gate'} "
                                     f"({env.get('outcome') or env.get('state')})"
                                     for place, names, env in envelopes), file=sys.stderr)
    return next((env.exit_code for _, _, env in envelopes if env.exit_code), 0)


def cmd_job(args) -> int:
    """Anything Workbench started, by its id: a job's envelope, or how a verb (v_...) or a play (p_...) stands. With
    no id, this caller's newest job. ``--wait D`` waits up to D for it to end first (``--wait`` alone: until it
    does); past the wait it goes on."""
    from . import activity
    client = _client()
    ident, waits = args.job, args.wait is not None
    seconds = _duration(args.wait) if args.wait else None
    if ident and not activity.shaped(ident):
        print(f"wb: {ident} is no id: a job is j_..., a verb v_..., a play p_...", file=sys.stderr)
        return 2
    if ident and ident.startswith(("v_", "p_")):
        found = activity.look(client, ident)
        if found is not None and waits and found.get("state") in activity.LIVE:
            verb = activity.verb_folder(found) if ident.startswith("v_") else None
            if verb is not None:
                verb.wait(float("inf") if seconds is None else seconds)
            else:
                activity.wait(client, ident, seconds)
            found = activity.look(client, ident)
        if found is None:
            return _unknown(ident)
        print(json.dumps(found, indent=1, default=str) if args.json else "\n".join(activity.lines(found)))
        return activity.exit_code(found)
    if not ident:
        listed = client.jobs(limit=1, caller=caller())  # the newest of this caller's (this worktree's, by default)
        if not listed:
            print("wb: no jobs yet", file=sys.stderr)
            return 2
        ident = listed[0]["job"]
    job = client.job(ident)
    try:
        env = job.wait(seconds) if waits else job.refresh()
    except WbError as error:
        if error.status == 404:
            return _unknown(ident)
        raise
    print_envelope(env, args.json)
    return env.exit_code


def cmd_config(args) -> int:
    if getattr(args, "restart", False):
        if args.action != "reload":
            print("wb: --restart goes with reload: wb config reload --restart", file=sys.stderr)
            return 2
        from . import deploy  # a restart reads every key, the fixed ones a reload refuses too
        return deploy.restart(argparse.Namespace(wait="10m", now=False))
    if args.action == "reload":
        body = _client().reload_config()
        print(json.dumps(body, indent=1) if args.json else
              f"config reloaded: {body['active']} of {body['commands']} commands active")
        return 0
    if args.local:
        config = wbconfig.load(retired_ok=True)
        values, origins = config.values, config.origins
        found = wbconfig.retired(config)  # keys that are gone: every other reader refuses this config
        for line in found:
            print(f"wb: config: retired key: {line}", file=sys.stderr)
        for warning in wbconfig.deprecations(config):  # old spellings, still read
            print(f"wb: config: {warning}", file=sys.stderr)
        if found:
            return 2
    else:
        body = _client().config(origin=args.origin)
        values, origins = body["values"], body.get("origins", {})
    if args.json:
        print(json.dumps({"values": values, "origins": origins if args.origin else None}, indent=1))
        return 0
    for key, value in sorted(wbconfig.flatten(values).items()):
        origin = f"   # {origins.get(key)}" if args.origin and origins.get(key) else ""
        print(f"{key} = {json.dumps(value, default=str)}{origin}")
    return 0


def cmd_gc(args) -> int:
    from . import gc
    return gc.main(args)


def cmd_schema(args) -> int:
    print(json.dumps(_client().schema(), indent=1))
    return 0


def cmd_up(args) -> int:
    try:
        health = compose.up(wbconfig.load(), foreground=getattr(args, "foreground", False))
    except (compose.ComposeError, wbconfig.ConfigError) as error:
        print(f"wb: {error}", file=sys.stderr)
        return 3
    print(f"Workbench {health['version']} is up: {health['commands']['active']} of "
          f"{health['commands']['total']} commands active")
    return 0


def cmd_down(args) -> int:
    compose.down(wbconfig.load())
    return 0


def cmd_restart(args) -> int:
    from . import deploy
    return deploy.restart(args)


def cmd_status(args) -> int:
    if getattr(args, "doctor", False):
        return _doctor(args)
    try:
        health = _client().health()
    except WbError as error:
        print(f"wb: {error}", file=sys.stderr)
        return 3
    from .activity import running, running_text
    counts = running(_client(), health)
    behind = _mirrors_behind()
    if args.json:
        health = {**health, "running_by_kind": counts, **({"mirrors_behind": behind} if behind else {})}
    print(json.dumps(health, indent=1) if args.json else
          f"up {health['uptime_s']}s, version {health['version']}, {health['commands']['active']}/"
          f"{health['commands']['total']} commands active, running: {running_text(counts)}; host: "
          f"{'ok' if health.get('host') and 'error' not in health['host'] else (health.get('host') or {}).get('error', 'off')}")
    if not args.json:
        from wb_core.identity import short
        host = health.get("host") or {}
        line = f"  commit {short(health.get('commit'))}"
        if host.get("commit") and host.get("commit") != health.get("commit"):
            line += f"; the host runner runs {short(host['commit'])}: run wb deploy"
        if health.get("draining"):
            line += "; draining for a deploy"
        lines = [line]
        card = gpu_line(host)
        if card:
            lines.append(card)
        for item in health.get("stalled") or []:
            lines.append(f"  stalled: {item['job']}: {item['reason']}")
        for module, hook in (health.get("hooks_failed") or {}).items():
            lines.append(f"  start-up hook of {module} failed: {hook.get('summary')}")
        for warning in health.get("config_warnings") or []:
            lines.append(f"  config: {warning}")
        for name, count in behind.items():
            if count:
                lines.append(f"  mirror {name}: {count} landing{'s' if count != 1 else ''} behind")
        print("\n".join(lines))
    return 0


def gpu_line(host: dict) -> str | None:
    """The host's card, driver, memory and PCIe link, and who holds the lease, as the host runner last saw them;
    None without a host runner that answers."""
    if not host or host.get("error"):
        return None
    card = host.get("gpu")
    lease = host.get("lease") or {}
    held = f"held by {lease.get('by') or 'someone'}" if lease.get("held") else "free"
    if not card:
        return f"  gpu: none seen on the host (no nvidia-smi, or not asked yet); lease {held}"
    facts = [card.get("name") or "?", f"driver {card.get('driver') or '?'}", card.get("memory")]
    if card.get("pcie"):
        facts.append(f"PCIe {card['pcie']}")
    return f"  gpu: {', '.join(f for f in facts if f)}; lease {held} (wb gpu shows its lanes)"


def _mirrors_behind() -> dict[str, int]:
    """How many landings each mirror that follows landings is behind ({} when none follows, or the machine has no
    workspace to read): read from the landing records, never by asking the mirror."""
    try:
        from . import mirror
        from .workspace import Workspace
        return mirror.behind(Workspace())
    except Exception:  # status answers whatever the workspace config says
        return {}


def _doctor(args) -> int:
    """``wb doctor`` (and ``wb status --doctor``, the same report): this machine's health, the daemon's answer among
    it; exit 1 only on a health finding. ``--migration``: the old-route sweep, read from git and config, and the old
    names the daemon counted a use of."""
    from . import doctor
    if getattr(args, "migration", False):
        try:
            uses = _client().shim_uses(doctor.SHIM_DAYS)
        except WbError as error:
            uses = {"error": str(error)}
        return doctor.main(args, uses=uses)
    try:
        daemon = _client().health()
    except WbError as error:
        daemon = {"error": str(error)}
    return doctor.main(args, daemon=daemon)


def cmd_build(args) -> int:
    try:
        tools = wbconfig.load().get("core.image.tools", []) or []
        return compose.build(args.tag, [str(t) for t in tools])
    except (compose.ComposeError, wbconfig.ConfigError) as error:
        print(f"wb: {error}", file=sys.stderr)
        return 3


def cmd_host(args) -> int:
    try:
        from wb_host import cli as host_cli
    except ImportError:
        print("wb: the host runner is not in this Workbench (its host/ folder is missing)", file=sys.stderr)
        return 3
    return host_cli.main([args.action] + args.rest)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wb", description="Workbench Reloaded.")
    sub = parser.add_subparsers(dest="verb", required=True)

    def add(name, function, help_text):
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(function=function)
        p.add_argument("--json", action="store_true")
        return p

    p = add("run", cmd_run, "run a command and wait for its result")
    p.add_argument("command")
    p.add_argument("params", nargs="*", metavar="key=value")
    p.add_argument("--out")
    p.add_argument("--fresh", action="store_true")
    p.add_argument("--lock", action="append", metavar="NAME",
                   help="a named lock the job takes beside its command's own, all or none (repeatable)")
    p.add_argument("--detach", action="store_true")
    p.add_argument("--quiet", action="store_true", help="print nothing but the result: no job id, no progress")
    p.add_argument("--timeout")
    p = add("jobs", cmd_jobs, "list what Workbench started: daemon jobs, verbs and plays, in one table")
    p.add_argument("--kind", choices=("job", "verb", "play"),
                   help="only jobs (j_...), verbs a keeper runs (v_...) or plays (p_...)")
    p.add_argument("--state", help="a job's (queued, running, awaiting_approval, settled, cancelled, interrupted) or "
                                   "a verb's or play's (waiting, running, ended, stopped, lost)")
    p.add_argument("--command")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--mine", action="store_true",
                   help="only the jobs submitted from this worktree (or with this WB_CALLER, when it is set)")
    p.add_argument("--all", action="store_true",
                   help="every job on its own row: a run of jobs that ended alike (a schedule's rounds) is otherwise "
                        "one row with its count, and a round that found nothing to do is left out")
    p = add("ls", cmd_ls, "list commands")
    p.add_argument("module", nargs="?")
    p.add_argument("--all", action="store_true",
                   help="the unlisted commands too: plumbing that schedules, hooks and tests run by name")
    p = add("help", cmd_help, "describe a command")
    p.add_argument("command")
    p = add("approve", cmd_approve, "approve a job's current quote")
    p.add_argument("job")
    p.add_argument("--quote", required=True)
    p.add_argument("--via", choices=["direct", "relayed"], default="direct")
    p.add_argument("--no-wait", action="store_true")
    p = add("cancel", cmd_cancel, "cancel a job, or stop a verb or a play as Ctrl+C would (on the host that started "
                                  "it)")
    p.add_argument("job", metavar="ID")
    p = add("logs", cmd_logs, "show log lines: a module's, a job's, a verb's output or a play's consoles")
    p.add_argument("target", nargs="?", metavar="MODULE|ID")
    p.add_argument("-n", type=int, default=100)
    p = add("config", cmd_config, "show the merged config, or have the daemon reload it")
    p.add_argument("action", choices=["show", "reload"])
    p.add_argument("--origin", action="store_true")
    p.add_argument("--local", action="store_true", help="read the config folder here, not the daemon's")
    p.add_argument("--restart", action="store_true",
                   help="reload: by wb restart, which drains running jobs first and then reads every key, the ones a "
                        "reload refuses too (wait 10m; for another wait or --now, run wb restart)")
    p = add("gc", cmd_gc, "list what the retention rules would remove, with a digest; --yes <digest> removes it")
    p.add_argument("--yes", metavar="DIGEST", help="remove exactly the list with this digest")
    p.add_argument("--list", action="store_true", help="every item and why it may go (default: a line per class)")
    p.add_argument("--only", action="append", metavar="CLASS", help="only this class (repeatable)")
    p.add_argument("--rules", action="store_true", help="every class, its rule and whether it runs unattended")
    p.add_argument("--nightly", action="store_true", help="remove the unattended classes (for the scheduler)")
    p.add_argument("--schedule", action="store_true",
                   help="print the lines that run --nightly and wb backup each night (wb setup --yes installs them)")
    add("schema", cmd_schema, "print the API schema")
    p = add("up", cmd_up, "start the container")
    p.add_argument("--foreground", action="store_true",
                   help="run the container attached, in place of wb (a server's unit, which supervises it)")
    add("down", cmd_down, "stop the container")
    p = add("restart", cmd_restart, "drain, then restart the daemon and the host runner on the release in service: "
                                    "no gate, no build, no new release (wb deploy brings in a new one)")
    drained = p.add_mutually_exclusive_group()
    drained.add_argument("--wait", default="10m", help="how long running jobs may take to end (default 10m)")
    drained.add_argument("--now", action="store_true",
                         help="no drain: restart at once, naming the running jobs it cuts")
    p = add("status", cmd_status, "health of the daemon")
    p.add_argument("--doctor", action="store_true", help="the same report as wb doctor")
    p = add("doctor", _doctor, "this machine's health: hook stubs, the GPU lease and stuck lanes, old config keys, "
                               "the daemon and the host runner; exit 1 only when it finds one")
    p.add_argument("--migration", action="store_true",
                   help="instead, what still ties a project to the old routes: pins, refresh tasks and schedules, "
                        "sibling commits, the old lease route, and the old names used in the last 30 days")
    p.add_argument("--prose", action="store_true",
                   help="--migration: look for sibling commits in Markdown and other prose too")
    p = add("build", cmd_build, "build the image from this checkout")
    p.add_argument("--tag", default="wb-core:dev")
    p = add("check", cmd_check, "run CI's checks on the worktree you stand in (its changes included); named host "
                                "checks run on the host")
    p.add_argument("names", nargs="*", help="check names (default: the project's gate list); host checks among "
                                            "them (on = \"host\") run on the host, for a trusted project")
    p.add_argument("--again", action="store_true",
                   help="run the checks even where a pass for this tree already stands (if_needed=false)")
    p.add_argument("--cold", action="store_true",
                   help="run every check again with no earlier pass, input cache or Gradle build cache standing in")
    p.add_argument("--keep-going", action="store_true", help="after a check fails, run the others still")
    p.add_argument("--status", action="store_true",
                   help="do not run: say what HEAD of this worktree has passed of its gate list (ci.status)")
    p.add_argument("--with", dest="stand_in", action="append", metavar="PROJECT=REF|FOLDER",
                   help="build against this project's files at a ref or worktree instead of its line (no pass recorded)")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--timeout")
    p = add("deploy", cmd_deploy, "gate, release, drain, and restart the daemon and the host runner on this "
                                  "checkout's commit (the image is built only when its inputs changed)")
    p.add_argument("--commit", metavar="SHA", help="deploy this commit instead of HEAD, from a clean export (the "
                                                   "undo: --commit <the previous release>)")
    p.add_argument("--wait", default="10m", help="how long running jobs may take to end (default 10m)")
    p.add_argument("--now", action="store_true", help="cancel what still runs after the wait, listing it first")
    p.add_argument("--override", metavar="REASON", help="skip the gate (the container pass and the host suite); "
                                                         "the reason is recorded in RELEASE.json")
    p = add("work", cmd_work, "worktrees with a lifecycle: the view, start, add, adopt, link, unlink, sync, finish, "
                              "sweep")
    p.add_argument("action", nargs="?",
                   choices=["view", "start", "add", "adopt", "link", "unlink", "finish", "sweep", "sync"])
    p.add_argument("names", nargs="*")
    p.add_argument("--as", dest="as_name", metavar="NAME",
                   help="link: the Work to join the worktrees to, made when it is new (default: the one you stand in)")
    p.add_argument("--all", action="store_true", help="every registered project's worktrees")
    p.add_argument("--remote", action="store_true",
                   help="finish: also delete each merged branch on its remote")
    p.add_argument("--yes", action="store_true",
                   help="sweep: finish every Work whose members are all merged and hold nothing unsaved (without it, "
                        "sweep only lists them)")
    p = add("land", cmd_land, "move projects' lines in the Set: the only route to a set-named branch")
    p.add_argument("targets", nargs="*", metavar="PROJECT=REF", help="default: HEAD of the worktree you stand in")
    p.add_argument("--add", action="append", metavar="PROJECT=URL", help="a project's first line, with its public url")
    p.add_argument("--branch", help="the branch the Set tracks for each landed project, which the landing moves "
                                    "(fast-forward only): not the branch the commit comes from. Default: the line's, "
                                    "else the remote's default. Naming another branch than the line's changes the "
                                    "tracked branch, even at the commit the line names already")
    p.add_argument("--move-branch", action="store_true",
                   help="with --branch: confirm moving a line onto a branch other than the remote's default")
    p.add_argument("--dry", action="store_true",
                   help="validate and compose only; publish nothing. Open to anyone: a non-lander's ends with the "
                        "exact wb land to hand to a lander. Not a step before every landing, which checks the same "
                        "before anything moves")
    p.add_argument("--tag", metavar="NAME", help="tag each landed commit on its remote as part of the publish")
    p.add_argument("--reroot", action="store_true",
                   help="each named line takes a commit on a new history whose tree is its line's: no check runs and "
                        "only the commit fields change (every project in one invocation)")
    p.add_argument("--only", action="append", metavar="PROJECT",
                   help="land only this project of what was asked (repeatable); the rest is left out")
    from . import setcmd
    setcmd.parser(add("set", cmd_set, setcmd.HELP))
    p = add("mirror", cmd_mirror, "carry the Set's lines to a mirror remote that machine config lists: each "
            "set-named branch fast-forwarded to its landed commit (or to a snapshot of it, where the mirror takes no "
            "history), scrubbed first; then, for a mirror that follows landings, each landing's step still owed "
            "there")
    p.add_argument("remote", help="the mirror remote, by name; [workspace] mirrors (or a [workspace.mirror.<name>] "
                                  "table) must list it")
    p.add_argument("projects", nargs="*", metavar="PROJECT",
                   help="only these projects (set: the Set itself), and no owed landing step; default: every line, "
                        "then the Set, then the steps owed")
    p.add_argument("--tag", metavar="NAME", help="also the tag, where the landing remote has it on the landed commit")
    p.add_argument("--dry", action="store_true", help="scrub and rehearse the pushes; send nothing")
    p.add_argument("--replace-history", action="store_true", dest="replace_history",
                   help="on a mirror that takes snapshots only (history = false): replace, by one forced push, a "
                        "branch that still holds the landing remote's history with one snapshot of its line (the "
                        "public Set, for the Set); a lander's, and it replaces nothing else")
    p = add("public", cmd_public, "bring the public Set (the Set's public lines alone, in a repository of its own) "
            "to the Set's head: one commit when what it carries changed; wb land runs it after each Set move")
    p.add_argument("--dry", action="store_true", help="derive and check it; write nothing")
    p.add_argument("--reroot", action="store_true",
                   help="instead, start the public Set's history again, once: one commit with no parent and the tree "
                        "it has now; pushes nothing, and every set.pin must then be landed again")
    p = add("backup", cmd_backup, "copy the job database, the ledger and the scrub rules off this drive")
    p.add_argument("--to", help="the folder to back up into (default [paths] backup, else ~/wb-backup)")
    p.add_argument("--keep", type=int, help="how many of its backups to keep (default 14); older ones are removed")
    p = add("store", cmd_store, "what CI built: by project and commit (show), a kept file's path (path), or bytes "
                                "to seed (add)")
    p.add_argument("action", nargs="?", default=None, metavar="show|path|add",
                   help="show [PROJECT] [REF] (the default), path PROJECT REF ARTIFACT, or add FILE")
    p.add_argument("names", nargs="*", metavar="WORD")
    p.add_argument("--as", dest="label", help="add: what the bytes are, as project:artifact@commit")
    p.add_argument("--source", help="add: where the bytes came from")
    p.add_argument("--reason", help="add: why they are seeded rather than built")
    p = add("job", cmd_job, "show a job, a verb or a play by its id (default: your newest job); --wait waits for it")
    p.add_argument("job", nargs="?", metavar="ID")
    p.add_argument("--wait", nargs="?", const="", metavar="DURATION",
                   help="wait up to this long for it to end first (10m, 90s); alone: until it ends")
    p = add("hook", cmd_hook, "a git hook, answered on the host (the hook stubs call this)")
    p.add_argument("name", choices=["pre-commit", "commit-msg", "pre-push"])
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p = add("setup", cmd_setup, "install Workbench's hooks in this machine's repositories (a plan unless --yes)")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--report", action="store_true",
                   help="scrub unpushed commits and ref names, and name hook stubs an older wb setup wrote; change "
                        "nothing")
    p.add_argument("--undo", action="store_true", help="remove Workbench's hooks, restoring those kept at install")
    p.add_argument("--stubs", action="store_true",
                   help="rewrite only the hook stubs Workbench wrote that are not the current stub; touch nothing "
                        "else (wb deploy runs it)")
    p.add_argument("--repo", action="append", default=[], help="another repository to cover")
    p = add("gpu", cmd_gpu, "the GPU lease: who holds it and who waits; a turn for any command (wb gpu run -- ...)")
    p.add_argument("action", nargs="?", choices=["status", "run", "leave", "stuck"])
    p.add_argument("--all", action="store_true", help="status: every lane, the idle ones with no live process too")
    p.add_argument("--lane", help="run: the lane's name (default: one named after this folder and the command)")
    p.add_argument("--note", help="run: what the turn is for")
    p.add_argument("--limit", help="run: the longest turn (1h by default); past it the command is stopped")
    p.add_argument("--detach", action="store_true", help="run: as a process of its own that outlives the shell")
    p.add_argument("--quiet", action="store_true", help="run: a measurement; recorded in the lane and the lease")
    p.add_argument("rest", nargs=argparse.REMAINDER, metavar="-- COMMAND | LANE")
    p = add("play", cmd_play, "resolve a launch, build its instance, and play a session of it on this GPU")
    p.add_argument("target", nargs="?", metavar="[PROJECT][@set|@head][:LAUNCH]")
    p.add_argument("--from", dest="from_file", metavar="LAUNCH.JSON", help="replay a launch file; resolve nothing")
    p.add_argument("--name", help="the instance's name (default <project>-<launch>)")
    p.add_argument("--tour", help="a tour file: play it and file its captures")
    p.add_argument("--measure", action="store_true", help="the tour is evidence: quiet, on a fresh copy")
    p.add_argument("--driver", help="run the launch's declared driver of this name")
    p.add_argument("--debug", choices=["client", "server", "both"], help="JDWP on loopback; not evidence")
    world = p.add_mutually_exclusive_group()
    world.add_argument("--fresh-world", action="store_true", help="play on a fresh world (the instance's is removed)")
    world.add_argument("--keep-world", action="store_true", help="play on the world set aside or written by another "
                       "build (without either flag: the instance's or the kept world of this world key and build)")
    p.add_argument("--param", action="append", metavar="K=V", help="a launch param over the launch's (part of the "
                   "template's key)")
    p.add_argument("--configure", metavar="FILE", help="the product's configure hook, until its launch names it "
                   "(runs only for a project in [lab] trusted)")
    p.add_argument("--jvm", action="append", metavar="OPT", help="a session JVM option (-X, client:-X, server:-X)")
    p.add_argument("--view", action="append", metavar="K=V", help="a view distance (horizontal, vertical, "
                   "client_render)")
    p.add_argument("--window", metavar="WxH", help="the client's window")
    p.add_argument("--edit", action="append", metavar="SIDE/FILE:KEY=VALUE", help="an instance file changed for this "
                   "session only")
    p.add_argument("--no-rebuild", action="store_true", help="build no missing member: refuse, naming the check")
    p.add_argument("--desktop", choices=["hidden"], help="hidden: the client on a desktop of its own that no screen "
                   "shows and that never takes the input (needs sway)")
    p.add_argument("--with", dest="stand_in", action="append", metavar="PROJECT=REF|FOLDER",
                   help="this project stands in for its line at that commit (a folder: its HEAD), once its checks "
                        "pass; a Work's other members stand in without it")
    p.set_defaults(driver_args=None)  # the words after "--", for the driver (play.split_driver_args)
    from . import session as sessions
    sessions.add_parser(add("session", cmd_session, "a game session by its id: list, show, console, send, close, keep"))
    p = add("rent", cmd_rent, "rent a GPU machine for one tour of a launch: resolve, make and check the bundle, quote "
                              "the card's cheapest offer; stops at the quote for the person's yes (exit 6)")
    p.add_argument("target", nargs="?", metavar="[PROJECT][@set|@head][:LAUNCH]")
    p.add_argument("--tour", required=True, help="the tour file the rental plays")
    p.add_argument("--gpu", required=True, metavar="CARD", help='the card, as Vast names it ("RTX 3060")')
    p.add_argument("--max-dph", required=True, type=float, metavar="USD",
                   help="the most an hour may cost; the quote is the cheapest offer at or below it")
    p.add_argument("--cap", metavar="DURATION", help="the longest the rental is held, with its unit (90m, 2h; "
                   "default vast.rent's); it is destroyed then at the latest")
    p.add_argument("--disk", type=int, metavar="GB", help="the rental's disk (default the bundle's, 32)")
    p.add_argument("--with", dest="stand_in", action="append", metavar="PROJECT=REF|FOLDER",
                   help="this project stands in for its line, as wb play --with")
    p = add("dev", cmd_dev, "run a verb with the CLI of the Workbench working tree you stand in (as WB_DEV=1)")
    p.add_argument("rest", nargs=argparse.REMAINDER, metavar="VERB ...")
    p = add("mcp", cmd_mcp, "serve Workbench to an MCP client on stdio: tools for commands and jobs, and the skills "
                            "that say how to use them")
    p.add_argument("--list", action="store_true", help="print the tools and skills it serves, then exit")
    p.add_argument("--config", action="store_true",
                   help="print the entry an MCP client's config takes to start this machine's release, as JSON")
    p = add("host", cmd_host, "the host runner")
    p.add_argument("action", choices=["serve", "install", "uninstall", "status"])
    p.add_argument("rest", nargs=argparse.REMAINDER)
    return parser


# The checkout or release this code came from, fixed at start: a process started through <releases>/current must
# not name the commit a deploy put there since, which is not the code it runs.
_ROOT = Path(__file__).resolve().parents[3]


def _checkout_commit() -> str | None:
    """The commit of the Workbench tree this CLI runs from (None in a folder without git or a release record)."""
    from wb_core.identity import source_commit
    root = _ROOT
    known = (root / ".git").exists() or (root / "RELEASE.json").is_file()
    return source_commit(root) if known else None


def main(argv: list[str] | None = None) -> int:
    from . import client
    client.identify_as(_checkout_commit)  # the CLI is the tree's: the daemon refuses it on other code
    given = sys.argv[1:] if argv is None else list(argv)
    from .play import split_driver_args
    given, driver_args = split_driver_args(given)
    args = build_parser().parse_args(given)
    if driver_args is not None:
        args.driver_args = driver_args
    try:
        return args.function(args)
    except WbError as error:
        print(f"wb: {error}", file=sys.stderr)
        return 2 if error.status in (400, 404) else 3
    except wbconfig.ConfigError as error:  # a config that cannot be read, or sets a retired key
        print(f"wb: config: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
