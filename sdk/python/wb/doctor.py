"""``wb doctor``: this machine's health, and with ``--migration`` what still ties a project to the old routes. Both
read git, files and config on the host; the health report also asks the daemon, and says so when it does not answer.

``wb doctor`` (``wb status --doctor`` is the same report) is health only, and exits 1 only when it finds something:

- Hook stubs: each registered repository's hook that Workbench wrote and that differs from the current stub
  (``wb.hooks.stale``); ``wb setup --stubs`` rewrites them and touches nothing else (``wb deploy`` runs it).
- The lease: its file can be named from this machine's config, and no lane is stuck (``wb_host.lease.stuck``: a lane
  marked running whose holder is alive but silent, a lease held past its turn's limit), each with its fix. A lane
  marked running whose holder is gone is no finding: reading the lanes clears it.
- Config: the machine's config resolves, and every old spelling it still uses (``wb.config.deprecations``), with its
  file and line, as the daemon's own warnings name them too. A config that sets a retired key does not load at all
  (``wb.config.refuse_retired``): wb doctor stops on it, naming its file, line and what replaced it.
- The daemon and the host runner: the daemon answers; the host runner answers it and runs the daemon's commit; no
  queued job is stalled and no module's start-up hook failed.

``wb doctor --migration`` is the old-route sweep, exit 1 when it finds anything:

- Pins on every set-named branch. For each registered project but the Set, at its landed commit and at its
  set-named branch's tip (the published branch where the checkout has one): a WB_PIN_CACHE read, a sourceCommit
  field, a pin file (cc.lock.json, anything in a pins/ folder), a refresh or sync task in its build or checks files,
  and a sibling commit, which is a 40-hex literal naming a commit the Set lists for another project or a commit in
  another registered project's repository. A commit permalink (``https://github.com/<org>/<repo>/blob/<sha>/...``,
  ``/tree/<sha>``, ``/commit/<sha>``) cites a commit and pins nothing, so its SHA is not one, nor is the SHA a
  Markdown link shows as its own text (``[`<sha>`](<its permalink>)``). Prose (``PROSE``: Markdown and the like)
  cites commits and builds nothing, so sibling commits are not looked for there unless ``--prose`` asks. A branch
  that carries no project.toml is not converted yet and is only named. Paths that set.json ``doctor.exempt`` lists
  for every project, or for that project, and those the commit's own project.toml lists (``[doctor] exempt = [{
  glob, reason }]``), are never read. In Workbench's own tree (the one that carries this module, ``OWN_TREE``) a
  WB_PIN_CACHE or sourceCommit is where Workbench declares, sets or documents that name, not a project reading it,
  so neither is a finding there; its other kinds are read as anywhere else. A finding both the landed commit and
  the branch tip carry (the same kind, file and text) is reported once, naming both.
- Workbench's own schedules: none may refresh or sync pins.
- The old lease route: the old lock path (``[runner] lease_file``, the configured alias) is the file the lease is
  taken on, and each registered checkout's old in-tree route to it (``.local/<its place under the lab home>``)
  resolves to that same file, as the old lanes folder resolves to the coordination folder.
- Old names in use: each old name the daemon counted a use of in the last 30 days (a command's former name, or an old
  verb, flag or parameter a client still serves), as ``<old name>: 3 uses, last by <caller> on <day>`` with what
  replaces it; a cut of old names waits until this is empty. Asked of the daemon, and said when it does not answer.

Nothing is fetched, written or locked. Each finding names its project, branch, file and line.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

GIT_ENV = {"GIT_OPTIONAL_LOCKS": "0"}
HEX40 = re.compile(r"(?<![0-9A-Fa-f])[0-9a-f]{40}(?![0-9A-Fa-f])")
# A link to a commit, a file or a tree at a commit: a citation, which nothing builds or fetches from.
PERMALINK = re.compile(r"https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:blob|tree|commit)/[0-9a-f]{40}"
                       r"(?![0-9A-Fa-f])")
# A Markdown link whose text is the SHA of its own permalink: [`<sha>`](https://github.com/.../commit/<sha>).
PERMALINK_SHOWN = re.compile(r"\[`?(?P<sha>[0-9a-f]{40})`?\]\(https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/"
                             r"(?:blob|tree|commit)/(?P=sha)(?![0-9A-Fa-f])[^)\s]*\)")
REFRESH = re.compile(r"(?<![A-Za-z0-9_])(?:refresh|sync)[A-Z][A-Za-z0-9]*")
REFRESH_FILES = ["*.gradle", "*.gradle.kts", "actions.toml", "project.toml"]
PIN_FILE = re.compile(r"(^|/)cc\.lock\.json$|(^|/)pins/")
SCHEDULE_PIN = re.compile(r"refresh|sync|pin", re.IGNORECASE)
# Names Workbench itself declares (orthrus_tools.pins.CACHE_ENV, the doctor's own vocabulary): in its own tree, a hit is
# the declaration, the job environment that sets it, or the docs and tests about it.
OWN_NAMES = ("WB_PIN_CACHE", "sourceCommit")
OWN_TREE = "sdk/python/wb/doctor.py"
# Prose: text that cites commits for a reader and that no build reads. Sibling commits are not looked for in it
# unless --prose asks; its pins of the other kinds (a WB_PIN_CACHE read, a pin file) are still named.
PROSE = ("*.md", "*.markdown", "*.mdx", "*.rst", "*.adoc")
MANIFEST = "project.toml"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, env={**os.environ, **GIT_ENV})


def _glob(pattern: str) -> re.Pattern:
    """A doctor.exempt pattern as a regular expression over a repository path: ``**`` spans folders, ``*`` does not."""
    out, index = "", 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out, index = out + "(?:.*/)?", index + 3
        elif pattern.startswith("**", index):
            out, index = out + ".*", index + 2
        elif pattern[index] == "*":
            out, index = out + "[^/]*", index + 1
        elif pattern[index] == "?":
            out, index = out + "[^/]", index + 1
        else:
            out, index = out + re.escape(pattern[index]), index + 1
    return re.compile(out + "$")


def _grep(repo: Path, commit: str, args: list[str], paths: list[str], exempt: list[str]) -> list[tuple[str, int, str]]:
    """``git grep`` at a commit: (file, line, text) for each matching line in a text file."""
    specs = [*(paths or ["."]), *[f":(exclude,glob){pattern}" for pattern in exempt]]
    done = _git(repo, "grep", "-n", "-I", "-z", "--no-color", *args, commit, "--", *specs)
    found = []
    for raw in done.stdout.decode("utf-8", "replace").splitlines():
        name, _, rest = raw.partition("\0")
        number, _, text = rest.partition("\0")
        found.append((name.removeprefix(f"{commit}:"), int(number or 0), text))
    return found


def _literals(text: str) -> list[str]:
    """The 40-hex literals of a line that may pin a commit: every one outside a commit permalink."""
    return HEX40.findall(PERMALINK.sub(" ", PERMALINK_SHOWN.sub(" ", text)))


def _commits(repo: Path, tokens: set[str]) -> set[str]:
    """The tokens that name a commit in ``repo``."""
    if not tokens or not repo.is_dir():
        return set()
    done = subprocess.run(["git", "cat-file", "--batch-check"], cwd=repo, capture_output=True, text=True,
                          input="\n".join(sorted(tokens)) + "\n", env={**os.environ, **GIT_ENV})
    return {line.split()[0] for line in done.stdout.splitlines() if line.split()[1:2] == ["commit"]}


def own_tree(repo: Path, commit: str) -> bool:
    """Whether ``commit`` is a commit of Workbench itself: its tree carries this module."""
    return _git(repo, "cat-file", "-e", f"{commit}:{OWN_TREE}").returncode == 0


def scan(project, commit: str, siblings: dict, exempt: list[str], listed: dict[str, str],
         prose: bool = False) -> list[dict]:
    """Findings in ``project``'s tree at ``commit``. ``siblings`` maps each other registered project's name to its
    repository; ``listed`` maps a commit the Set names to the project it belongs to. Sibling commits are looked for
    in prose (``PROSE``) only when ``prose`` is true."""
    repo = project.repo
    found = []

    def add(kind, file, line, text):
        found.append({"kind": kind, "file": file, "line": line, "text": text.strip()[:160]})

    if not own_tree(repo, commit):
        for file, line, text in _grep(repo, commit, ["-F", "-e", OWN_NAMES[0], "-e", OWN_NAMES[1]], [], exempt):
            for kind in OWN_NAMES:
                if kind in text:
                    add(kind, file, line, text)
    for file, line, text in _grep(repo, commit, ["-w", "-E", "-e", "(refresh|sync)[A-Z][A-Za-z0-9]*"],
                                  REFRESH_FILES, exempt):
        if REFRESH.search(text):
            add("refresh task", file, line, text)
    files = _git(repo, "ls-tree", "-r", "--name-only", "-z", commit).stdout.decode("utf-8", "replace").split("\0")
    patterns = [_glob(pattern) for pattern in exempt]
    for name in files:
        if name and PIN_FILE.search(name) and not any(p.match(name) for p in patterns):
            add("pin file", name, 1, "a pin file")
    hits = _grep(repo, commit, ["-w", "-E", "-e", "[0-9a-f]{40}"], [],
                 exempt if prose else [*exempt, *(f"**/{pattern}" for pattern in PROSE)])
    tokens = {token for _, _, text in hits for token in _literals(text)}
    own = _commits(repo, tokens)
    owner = {token: name for token, name in listed.items() if name != project.name and token in tokens}
    for name, other in siblings.items():
        for token in _commits(other, tokens - own - set(owner)):
            owner.setdefault(token, name)
    for file, line, text in hits:
        for token in dict.fromkeys(_literals(text)):
            if token in owner:
                add("sibling commit", file, line, f"{owner[token]} {token[:12]}: {text}")
    return found


def branches(workspace, set_file: dict) -> tuple[list[dict], list[str]]:
    """What to read: ``[{"project", "branch", "commits": [(label, commit)]}]`` for each converted project, and a
    note for each registered project that is not read."""
    from .check import _carries
    manifest = workspace.engine().config_names()[0]
    lines = set_file.get("projects") or {}
    read, notes = [], []
    for name, project in sorted(workspace.projects().items()):
        if name == "set":
            continue
        if not project.repo.is_dir():
            notes.append(f"{name}: no checkout at {project.repo}")
            continue
        line = lines.get(name)
        branch, ref, tip = workspace.set_branch(project, line)
        commits = []
        if line and line.get("commit"):
            commits.append((f"landed {str(line['commit'])[:12]}", str(line["commit"])))
        if tip and tip not in [c for _, c in commits]:
            commits.append((f"{ref.removeprefix('refs/remotes/').removeprefix('refs/heads/')} {tip[:12]}", tip))
        elif tip:
            commits[0] = (commits[0][0] + " = tip", commits[0][1])
        if not commits:
            notes.append(f"{name}: no {branch} branch in {project.repo}")
            continue
        if not line and not _carries(project.repo, tip, manifest):
            notes.append(f"{name}: {branch} ({tip[:12]}) carries no {manifest}, so it is not converted; not read")
            continue
        read.append({"project": project, "branch": branch, "commits": commits})
    return read, notes


def schedules(config) -> list[dict]:
    """Workbench's own schedules that would refresh or sync pins."""
    found = []
    for name, schedule in ((config.values.get("schedules") or {}) if config else {}).items():
        if not isinstance(schedule, dict) or schedule.get("enabled") is False:
            continue
        what = f"{schedule.get('command', '')} {json.dumps(schedule.get('params') or {})}"
        if SCHEDULE_PIN.search(what):
            origin = (config.origin(f"schedules.{name}.command") or config.origin(f"schedules.{name}") or "") \
                if hasattr(config, "origin") else ""
            file, _, line = origin.rpartition(":") if origin[-1:].isdigit() else (origin, "", "")
            found.append({"project": "workbench", "branch": "config", "kind": "refresh schedule",
                          "file": file or f"schedules.{name}", "line": int(line or 0),
                          "text": f"schedule {name} runs {what.strip()}"})
    return found


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def lease(settings, projects: dict) -> tuple[list[str], list[dict]]:
    """Confirms the old lock path is the lease file: ``(lines that confirm, findings)``."""
    from wb_host import lease as leases
    try:
        lock, coordination, _ = leases.paths(settings)
    except (KeyError, TypeError) as error:
        return [], [{"project": "workbench", "branch": "config", "kind": "lease", "file": "[runner]", "line": 0,
                     "text": f"the lease file cannot be named from this machine's config ({error})"}]
    runner = settings.runner or {}
    lab = getattr(settings, "lab", None) or {}
    home = Path(os.path.expanduser(lab.get("home") or runner.get("lab_home") or ""))
    ok, found = [], []

    def finding(project, file, text):
        found.append({"project": project, "branch": "checkout", "kind": "lease", "file": file, "line": 0,
                      "text": text})

    alias = runner.get("lease_file")
    if not alias:
        ok.append(f"lease: no old lock path is configured; the lease file is {lock}")
    elif not lock.parent.is_dir():
        finding("workbench", "[runner] lease_file", f"the old lock path {alias} names a folder that does not exist")
    else:
        ok.append(f"lease: the old lock path {alias} is the lease file"
                  + ("" if lock.exists() else " (not taken yet)"))
    routes = []
    for target, label in ((lock, "lock"), (coordination, "lanes folder")):
        try:
            routes.append((Path(".local") / Path(target).relative_to(home), target, label))
        except ValueError:
            continue  # not under the lab home: the old in-tree route never named it
    for name, project in sorted(projects.items()):
        for route, target, label in routes:
            old = project.repo / route
            if not old.exists():
                continue
            if _same(old, target):
                ok.append(f"lease: {name}'s old {label} route {route.as_posix()} resolves to {target}")
            else:
                finding(name, route.as_posix(), f"the old {label} route resolves to {os.path.realpath(old)}, "
                                                f"not {target}: a taker there follows another {label}")
    return ok, found


def project_exempt(repo: Path, commit: str) -> tuple[list[str], list[str]]:
    """The globs ``[doctor] exempt`` lists in the project.toml of ``commit``: ``(globs, notes)``, a note for each
    entry that is not a ``{ glob, reason }`` with a glob set.json would take (it is not used). A commit without a
    project.toml, or one that does not parse, exempts nothing here (wb check says why it does not parse)."""
    from wb_core import setfile
    done = _git(repo, "show", f"{commit}:{MANIFEST}")
    if done.returncode != 0:
        return [], []
    try:
        data = tomllib.loads(done.stdout.decode("utf-8", "replace"))
    except tomllib.TOMLDecodeError:
        return [], []
    table = data.get("doctor")
    entries = table.get("exempt") if isinstance(table, dict) else None
    globs, notes = [], []
    for index, entry in enumerate(entries if isinstance(entries, list) else []):
        where = f"{MANIFEST} doctor.exempt[{index}]"
        if not isinstance(entry, dict) or not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
            notes.append(f"{where} is not {{ glob, reason }} with a reason; not used")
            continue
        problem = setfile.exempt_problem(entry.get("glob"))
        if problem:
            notes.append(f"{where}: {problem}; not used")
            continue
        globs.append(entry["glob"])
    return globs, notes


def hook_stubs(workspace) -> list[dict]:
    """Each hook stub Workbench wrote that is not the current one, in every registered repository."""
    from . import hooks
    commons: dict[Path, str] = {}
    for name, project in sorted(workspace.projects().items()):
        if project.common:
            commons.setdefault(Path(project.common), name)
    found = []
    for common, label in commons.items():
        old = hooks.stale(common)
        if old:  # one line per repository: its stubs were all written by the same wb setup
            found.append({"project": label, "branch": "checkout", "kind": "hook stub",
                          "file": str(Path(common) / "hooks"), "line": 0,
                          "text": f"{', '.join(old)}: written by an older wb setup and not the current stub",
                          "fix": "wb setup --stubs"})
    return found


def _settings(workspace, settings, notes: list[str], what: str):
    """This machine's resolved settings (``settings`` when given), or None with a note naming ``what`` was not
    checked."""
    if settings is not None:
        return settings
    try:
        from wb_core.settings import resolve
        return resolve(workspace.config)
    except Exception as error:  # noqa: BLE001 - a config the daemon would refuse: say so and go on
        notes.append(f"{what} was not checked: the machine's config does not resolve ({error})")
        return None


SHIM_DAYS = 30


def old_names(uses) -> tuple[list[str], list[str], list[dict]]:
    """What the daemon counted of old names (``GET /v1/shims``: a list, ``{"error": ...}`` when it did not answer, or
    None when it was not asked): ``(notes, confirmed, findings)``, a finding per name used in the last 30 days."""
    if uses is None:
        return ["old names in use: the daemon was not asked"], [], []
    if isinstance(uses, dict):
        return [f"old names in use were not checked: the daemon did not answer ({uses.get('error')})"], [], []
    if not uses:
        return [], [f"old names: none used in the last {SHIM_DAYS} days"], []
    found = []
    for item in uses:
        count = int(item.get("uses") or 0)
        by = item.get("last_by") or "an unnamed caller"
        found.append(_machine(f"{item.get('name')}: {count} use{'' if count == 1 else 's'}, last by {by} on "
                              f"{item.get('last_day')}", "old name",
                              f"use {item['instead']}" if item.get("instead") else None, file="daemon"))
    return [], [], found


def migration(workspace, settings=None, prose: bool = False, uses=None) -> dict:
    """The old-route sweep: ``{"report", "read", "notes", "confirmed", "findings", "exempt", "project_exempt"}``.
    ``uses``: the daemon's count of old names (see ``old_names``)."""
    set_file = workspace.set_file()
    from wb_core import setfile
    listed = {str(line.get("commit")): name for name, line in (set_file.get("projects") or {}).items()
              if line.get("commit")}
    for key, hold in (set_file.get("holds") or {}).items():
        if isinstance(hold, dict) and hold.get("commit"):
            listed.setdefault(str(hold["commit"]), key.split(":")[0].split("@")[0])
    read, notes = branches(workspace, set_file)
    projects = workspace.projects()
    findings, done, own_notes, own_exempt = [], [], set(), {}
    for item in read:
        project = item["project"]
        siblings = {name: other.repo for name, other in projects.items()
                    if name not in (project.name, "set") and other.repo.is_dir()}
        seen: dict[tuple, dict] = {}
        for label, commit in item["commits"]:
            done.append(f"{project.name} {item['branch']} ({label})")
            if own_tree(project.repo, commit):
                own_notes.add(f"{project.name}: {' and '.join(OWN_NAMES)} in its own tree are where Workbench "
                              "declares them; not read there")
            own, bad = project_exempt(project.repo, commit)
            for glob in own:
                own_exempt.setdefault(f"{project.name}:{glob}", None)
            own_notes.update(f"{project.name} ({label}): {note}" for note in bad)
            exempt = setfile.exempt_paths(set_file, project.name) + own
            for finding in scan(project, commit, siblings, exempt, listed, prose=prose):
                key = (finding["kind"], finding["file"], finding["text"])
                if key in seen:  # the landed commit and the tip both carry it: one finding, naming both
                    seen[key]["refs"].append(label)
                    seen[key]["branch"] = f"{item['branch']} ({'; '.join(seen[key]['refs'])})"
                    continue
                seen[key] = {"project": project.name, "branch": f"{item['branch']} ({label})", "refs": [label],
                             **finding}
                findings.append(seen[key])
    notes += sorted(own_notes)
    if not prose:
        notes.append(f"sibling commits are not looked for in prose ({', '.join(PROSE)}); --prose looks there too")
    findings += schedules(workspace.config)
    confirmed = []
    settings = _settings(workspace, settings, notes, "the old lease route")
    if settings is not None:
        confirmed, found = lease(settings, projects)
        findings += found
    said, fine, found = old_names(uses)
    notes += said
    confirmed += fine
    findings += found
    return {"report": "migration", "read": done, "notes": notes, "confirmed": confirmed, "findings": findings,
            "exempt": setfile.exempt_shown(set_file), "project_exempt": list(own_exempt)}


def _machine(text: str, kind: str, fix: str | None = None, file: str = "workbench") -> dict:
    return {"project": "workbench", "branch": "machine", "kind": kind, "file": file, "line": 0, "text": text,
            **({"fix": fix} if fix else {})}


def daemon_findings(daemon: dict | None) -> tuple[list[str], list[dict]]:
    """What the daemon's health answer says of the daemon and the host runner: ``(notes, findings)``. ``daemon`` is
    its ``/v1/health`` body, ``{"error": ...}`` when it did not answer, or None when it was not asked."""
    from wb_core.identity import short
    if daemon is None:
        return ["the daemon was not asked"], []
    if daemon.get("error") and not daemon.get("ok"):
        return [], [_machine(f"the daemon did not answer ({daemon['error']})", "daemon",
                             "`wb up` starts it, and `wb deploy` brings a release into service: the person's, in a "
                             "terminal")]
    notes = [f"daemon: up {daemon.get('uptime_s')} s, version {daemon.get('version')}, commit "
             f"{short(daemon.get('commit'))}" + ("; draining for a deploy" if daemon.get("draining") else "")]
    found = []
    host = daemon.get("host")
    if host is None:
        notes.append("host runner: the daemon has none (host: off)")
    elif host.get("error"):
        found.append(_machine(f"the daemon cannot reach the host runner ({host['error']})", "host runner",
                              "`wb host status`, then `wb deploy` (it restarts the host runner on the release)"))
    elif host.get("commit") and daemon.get("commit") and host["commit"] != daemon["commit"]:
        found.append(_machine(f"the host runner runs {short(host['commit'])}, the daemon {short(daemon['commit'])}",
                              "host runner", "wb deploy"))
    for item in daemon.get("stalled") or []:
        found.append(_machine(f"{item.get('job')}: {item.get('reason')}", "stalled job",
                              f"wb job {item.get('job')}, then wb cancel {item.get('job')} if nothing can start it"))
    for module, hook in (daemon.get("hooks_failed") or {}).items():
        found.append(_machine(f"the start-up hook of {module} failed: {(hook or {}).get('summary')}",
                              "start-up hook", "wb logs, then fix it and wb deploy"))
    return notes, found


def health(workspace, settings=None, daemon: dict | None = None) -> dict:
    """The health report: ``{"report", "notes", "confirmed", "findings"}``, each finding with its fix."""
    notes, confirmed, findings = [], [], []
    said, found = daemon_findings(daemon)
    notes += said
    findings += found
    findings += hook_stubs(workspace)
    stubs = sum(1 for f in findings if f["kind"] == "hook stub")
    if not stubs:
        confirmed.append("hook stubs: every Workbench stub is current")
    if settings is None:
        try:
            from wb_core.settings import resolve
            settings = resolve(workspace.config)
        except Exception as error:  # noqa: BLE001 - the daemon would refuse this config
            findings.append(_machine(f"the machine's config does not resolve ({error})", "config",
                                     "correct the file it names; `wb config show --local --origin` shows each "
                                     "value with its file", file="config"))
    # The old spellings this config still uses (each names its file and line), and any the daemon's config warns of.
    warnings = list(getattr(settings, "warnings", None) or [])
    warnings += [w for w in (daemon or {}).get("config_warnings") or [] if w not in warnings]
    for warning in warnings:
        findings.append(_machine(warning, "config", "change the key as the warning says", file="config"))
    if settings is not None:
        from wb_host import lease as leases
        try:
            lock, coordination, _ = leases.paths(settings)
        except (KeyError, TypeError) as error:
            findings.append(_machine(f"the lease file cannot be named from this machine's config ({error})", "lease",
                                     "set [lab] home (or [runner] lab_home)", file="[runner]"))
        else:
            issues = leases.stuck(lock, coordination)
            for issue in issues:
                findings.append(_machine(f"{issue['lane']}: {issue['problem']}", "stuck lane", issue["fix"],
                                         file=str(coordination)))
            if not issues:
                confirmed.append(f"lease: {lock}; no lane is stuck")
    return {"report": "health", "notes": notes, "confirmed": confirmed, "findings": findings}


def show(report: dict) -> str:
    head = "doctor --migration" if report.get("report") == "migration" else "doctor"
    lines = []
    if "read" in report:
        lines.append(f"{head}: read " + ("; ".join(report["read"]) or "no set-named branch"))
    if report.get("exempt"):
        lines.append(f"{head}: exempt (set.json doctor.exempt): " + ", ".join(report["exempt"]))
    if report.get("project_exempt"):
        lines.append(f"{head}: exempt ({MANIFEST} [doctor]): " + ", ".join(report["project_exempt"]))
    lines += [f"{head}: {note}" for note in report["notes"]]
    lines += [f"{head}: {line}" for line in report["confirmed"]]
    for item in report["findings"]:
        where = f"{item['file']}:{item['line']}" if item["line"] else item["file"]
        lines.append(f"  {item['project']}  {item['branch']}  {where}  {item['kind']}: {item['text']}"
                     + (f" (fix: {item['fix']})" if item.get("fix") else ""))
    lines.append(f"{head}: {len(report['findings'])} finding(s)" if report["findings"] else f"{head}: nothing found")
    return "\n".join(lines)


def main(args, workspace=None, daemon: dict | None = None, settings=None, uses=None) -> int:
    """``wb doctor`` (``daemon``: the daemon's health answer, which the CLI asks for) or, with ``--migration``, the
    old-route sweep (``uses``: the daemon's count of old names). Exit 1 when the report has a finding, 2 when there is
    no workspace to read."""
    from .workspace import Workspace, WorkspaceError
    try:
        workspace = workspace or Workspace()
        report = migration(workspace, settings, prose=getattr(args, "prose", False), uses=uses) \
            if getattr(args, "migration", False) else health(workspace, settings, daemon=daemon)
    except WorkspaceError as error:
        print(f"wb: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=1, default=str) if getattr(args, "json", False) else show(report))
    return 1 if report["findings"] else 0
