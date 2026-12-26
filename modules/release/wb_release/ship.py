"""release.ship: one release of a project, to every channel the project names, on one yes.

A project's release is configured once, under ``[modules.release.projects.<name>]``::

    set = "orthlib"                       # the Set line it releases (default: the project's name)
    version = '^[0-9]+\\.[0-9]+\\.[0-9]+-dev\\.[0-9]+$'   # a version must match it whole (default: any version)
    artifacts = ["mod", "sources"]        # the line's artifacts every channel takes, in order (default: every
                                          # artifact of the line, mod first)
    channels = [                          # where it goes, in this order: a channel name, or a table that picks
        "forgejo-orthlib",                # its own artifacts and rules
        { channel = "mirror-orthlib", artifacts = ["mod", "sources", "pom"] },
    ]

Each channel is one under ``[modules.release.channels]`` and checks the files by its own rules (``rules`` in the
table names others). A store channel is no release, and a curseforge channel without ``status_url`` cannot say what
it holds, so neither may be named; neither may two central channels, which would share one job folder.

``release.ship project=<name> version=<version> [notes=<file>]`` then, before any quote:

1. takes the Set head's line for the project, and the Store bytes it names for each channel's artifacts;
2. checks the version against ``version``, and that the line's files carry it (their names, manifests, mod files
   and POMs, as the rules read them): a version the line was not built at is refused with the version it was;
3. checks every channel's files as ``release.check channel=<channel>`` would, its Maven layout and Central's needs
   included, and refuses with every violation found;
4. asks every channel what it holds for the version, and refuses a version any of them holds: a Forgejo or GitHub
   release with its tag, a Forgejo tag with no release (at another commit or at the line's), files in a Maven folder
   or a version maven-metadata.xml lists, a published Central version, a Modrinth or CurseForge version.

Only then is one quote raised, whose plan holds every channel's own plan (its endpoint, the project there, every
file with its SHA-256, size and role, the rules and their digest, how it is released, what it is asked first) and
the set revision and commit, the notes' digest and the project's config. One yes covers them all. When the approved
job runs it copies each channel's files into the job, hashes the copies and builds the plan again; if anything
differs (a file, the notes, a channel's or the project's config, a channel's state) it asks again with a new quote.

Then it publishes to each channel in order, asking each again what it holds just before, and reads every file back
(Forgejo by its attachment, the mirror from its public URL). Each channel leaves its receipt; the release leaves a
record at ``<store>/releases/<project>/<version>.json``, written before and after each channel, which says each
channel's state (publishing, done, failed), its release and receipt. The first channel that fails stops the release:
the next ``release.ship`` of the same version is pinned to the set revision of the record, quotes only the channels
not done, and never publishes again to a channel done. A channel the earlier run started is taken as done when it
holds every file with the planned bytes; a mirror's own partial version is completed (the same bytes are kept, the
rest written); a Forgejo release left with some of its files is refused, naming the release to delete first.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from wb_core import filelock
from wb_core.module import Context, EnvironmentProblem, ParamError, canonical

from . import channels
from . import commands as publishing
from . import rules as rulebook
from .transport import ChannelError

SCHEMA = "wb/release-ship/v1"
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
FIELDS = ("set", "version", "artifacts", "channels")
LEG_FIELDS = ("channel", "artifacts", "rules")
BUMP = ("set the version in the project's build (its gradle.properties), land it so the Set head's line carries "
        "it, then call release.ship again")


@dataclass
class Leg:
    """One channel of a project's release: the channel (with the rules the project picks), the line's artifacts."""

    channel: channels.Channel
    artifacts: list | None


@dataclass
class Project:
    name: str
    line: str
    version: str | None   # the pattern a version must match whole
    legs: list[Leg]
    raw: dict             # the project's config as written, which the plan pins

    @property
    def where(self) -> str:
        return f"modules.release.projects.{self.name}"


def load(config: dict, name: str) -> Project:
    projects = config.get("projects") or {}
    if not isinstance(projects, dict) or name not in projects:
        have = ", ".join(sorted(projects)) if isinstance(projects, dict) else ""
        raise ParamError(f"no project {name!r} in [modules.release.projects] (have: {have or 'none'})")
    where = f"modules.release.projects.{name}"
    raw = projects[name]
    if not isinstance(raw, dict):
        raise EnvironmentProblem(f"{where} must be a table")
    unknown = sorted(set(raw) - set(FIELDS))
    if unknown:
        raise EnvironmentProblem(f"{where} takes no {', '.join(unknown)} (it takes: {', '.join(FIELDS)})")
    line = raw.get("set", name)
    if not isinstance(line, str) or not NAME.match(line):
        raise EnvironmentProblem(f"{where}.set = {line!r} is not the name of a Set line")
    pattern = raw.get("version")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern:
            raise EnvironmentProblem(f"{where}.version must be a regular expression")
        try:
            re.compile(pattern)
        except re.error as error:
            raise EnvironmentProblem(f"{where}.version = {pattern!r} is not a regular expression: {error}") from None
    default = _artifacts(raw.get("artifacts"), f"{where}.artifacts")
    listed = raw.get("channels")
    if not isinstance(listed, list) or not listed:
        raise EnvironmentProblem(f"{where}.channels must list at least one channel")
    legs, seen = [], set()
    for index, item in enumerate(listed):
        at = f"{where}.channels[{index}]"
        item = {"channel": item} if isinstance(item, str) else item
        if not isinstance(item, dict) or not isinstance(item.get("channel"), str):
            raise EnvironmentProblem(f"{at} must be a channel name or {{ channel = \"<name>\", artifacts = [...], "
                                     "rules = \"<rules>\" }")
        extra = sorted(set(item) - set(LEG_FIELDS))
        if extra:
            raise EnvironmentProblem(f"{at} takes no {', '.join(extra)} (it takes: {', '.join(LEG_FIELDS)})")
        try:
            chan = channels.load(config, item["channel"])
        except ParamError as error:
            raise EnvironmentProblem(f"{at}: {error}") from None
        if chan.name in seen:
            raise EnvironmentProblem(f"{at}: {chan.name} is named twice")
        seen.add(chan.name)
        if chan.kind == "store":
            raise EnvironmentProblem(f"{at}: {chan.name} is a store channel, which copies files by SHA-256 and holds "
                                     "no version: it is no release")
        if chan.kind == "curseforge" and not chan.settings.get("status_url"):
            raise EnvironmentProblem(f"{at}: {chan.name} has no status_url, so it cannot say whether it holds a "
                                     "version, and a release asks every channel first")
        rules = item.get("rules")
        if rules is not None:
            if not isinstance(rules, str):
                raise EnvironmentProblem(f"{at}.rules must name rules under [modules.release.rules]")
            rulebook.load(config, rules, given=False)  # the rules exist
            chan = dataclasses.replace(chan, rules=rules)
        legs.append(Leg(chan, _artifacts(item.get("artifacts"), f"{at}.artifacts") or default))
    if sum(leg.channel.kind == "central" for leg in legs) > 1:
        raise EnvironmentProblem(f"{where}.channels names two central channels; a release takes one")
    return Project(name=name, line=line, version=pattern, legs=legs, raw=json.loads(json.dumps(raw)))


def _artifacts(value, where: str) -> list | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value) \
            or len(set(value)) != len(value):
        raise EnvironmentProblem(f"{where} must list the line's artifact keys, each once")
    return list(value)


# ---------------------------------------------------------------------------------------------
# the record of a project's version

def record_path(store: Path, project: str, version: str) -> Path:
    return store / "releases" / project / f"{version}.json"


def read_record(store: Path, project: str, version: str, *, stop: str = "nothing was quoted") -> dict | None:
    """The record of a project's version, or None when there is none; ``stop`` says what a bad record stopped."""
    path = record_path(store, project, version)
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise EnvironmentProblem(f"the release record {path} cannot be read ({error}); {stop}") from None
    if not isinstance(record, dict) or record.get("schema") != SCHEMA or not isinstance(record.get("channels"), dict):
        raise EnvironmentProblem(f"the release record {path} is not a {SCHEMA} record; {stop}")
    return record


def write_record(store: Path, record: dict) -> Path:
    record["updated"] = channels._now()
    return filelock.write_json(record_path(store, record["project"], record["version"]), record, indent=2)


# ---------------------------------------------------------------------------------------------
# the plan: each channel's, built from the set line's bytes

@dataclass
class Built:
    plan: dict
    legs: list            # (Leg, its plan, its sources) for each channel to publish
    origin: dict
    note: publishing.Notes | None
    record: dict | None


def build(ctx: Context, project: Project, version: str, notes: str | None, *, stage: bool) -> Built:
    """Everything the yes covers, refused before a quote when the version is wrong, a channel's files break its
    rules, or a channel holds the version. With ``stage`` the files are copied into the job and hashed there."""
    if project.version and not re.fullmatch(project.version, version):
        raise ParamError(f"version {version} does not match {project.where}.version ({project.version})")
    store = publishing._store_root(ctx)
    record = read_record(store, project.name, version)
    order = [leg.channel.name for leg in project.legs]
    done = {name: entry for name, entry in ((record or {}).get("channels") or {}).items()
            if name in order and isinstance(entry, dict) and entry.get("state") == "done"}
    revision = str(((record or {}).get("set") or {}).get("revision") or "head")
    note = publishing._notes(ctx, notes)
    staged = ctx.work / "staged"
    legs, problems, origin, line_version = [], [], None, None
    for index, leg in enumerate(project.legs):
        chan = leg.channel
        if chan.name in done and line_version is not None:
            continue
        sources, origin = publishing._set_sources(ctx, f"{project.line}@{revision}", leg.artifacts, stage=stage,
                                                  folder=staged / f"{index:02d}-{chan.name}")
        if line_version is None:
            line_version = _line_version(ctx, chan, sources)
            if line_version and line_version != version:
                raise ParamError(f"set {origin['revision'][:12]}'s {project.line} line is at version {line_version} "
                                 f"(its files: {', '.join(s.name for s in sources)}), not {version}: to release "
                                 f"{version}, {BUMP}")
        if chan.name in done:
            continue
        found, sources = _violations(ctx, chan, version, sources)
        problems += [f"{chan.name}: {text}" for text in found]
        if not found:
            given = publishing._at_line(chan, {key: None for key in publishing.SETTING_PARAMS}, origin)
            legs.append((leg, publishing._plan(ctx, chan, version, sources, note, given, origin), sources))
    if problems:
        shown = "; ".join(problems[:6]) + (f"; and {len(problems) - 6} more" if len(problems) > 6 else "")
        raise ParamError(f"{len(problems)} publication rule violation(s), so nothing was quoted: {shown}")
    origin = {**{k: (origin or {}).get(k) for k in ("revision", "project", "commit")}, "pinned": record is not None}
    if not legs:
        raise ParamError(f"{project.name} {version} is released to every channel it names ("
                         + "; ".join(f"{name}: {_where(entry)}" for name, entry in done.items())
                         + "), so there is nothing to publish")
    states, refusals = survey(ctx, project, version, legs, record)
    if refusals:
        raise ParamError(f"{project.name} {version} cannot be released, so nothing was quoted: " + "; ".join(refusals)
                         + f". A version is released once: {BUMP}")
    plan = {"flow": "release.ship", "project": project.name, "version": version, "set": origin,
            "notes": note.plan() if note else None, "config": project.raw,
            "channels": [{"channel": name, "state": "done", "release": _where(entry), "job": entry.get("job"),
                          "plan_sha256": entry.get("plan_sha256")} for name, entry in done.items()]
                        + [{"channel": leg.channel.name, "state": states[leg.channel.name], "plan": leg_plan}
                           for leg, leg_plan, _ in legs]}
    plan["channels"].sort(key=lambda entry: order.index(entry["channel"]))
    publish = [(leg, leg_plan, sources) for leg, leg_plan, sources in legs if states[leg.channel.name] == "publish"]
    return Built(plan=json.loads(json.dumps(plan)), legs=publish, origin=origin, note=note, record=record)


def _line_version(ctx: Context, chan: channels.Channel, sources: list) -> str | None:
    """The version the line's files carry, as the channel's rules read it when no version is given."""
    applied = rulebook.load(ctx.config, chan.rules, given=False)
    return rulebook.inspect([s.item() for s in sources], applied, None).version


def _violations(ctx: Context, chan: channels.Channel, version: str, sources: list) -> tuple[list[str], list]:
    """What release.check channel=<channel> finds in the files, and the files the channel publishes."""
    found = []
    applied = rulebook.load(ctx.config, chan.rules, given=False)
    if chan.kind in channels.MAVEN_LAYOUT:
        found += channels.maven_names(chan, version, sources, need_pom=chan.kind != "central")
        if chan.kind == "central":
            from . import central
            found += central.problems(chan, version, sources, applied.licence, applied.name)
            if found:
                return found, sources
            sources = publishing._complete(ctx, chan, version, sources, applied)
    found += rulebook.inspect([s.item() for s in sources], applied, version).violations
    return found, sources


def _where(entry: dict) -> str:
    release = entry.get("release") or {}
    return str(release.get("url") or release.get("coordinates") or release.get("id") or f"done by {entry.get('job')}")


# ---------------------------------------------------------------------------------------------
# what each channel holds

def survey(ctx: Context, project: Project, version: str, legs: list, record: dict | None) -> tuple[dict, list]:
    """Each channel's state (publish, or done when an earlier run of this release finished it unrecorded) and the
    refusals: a channel holding the version that no run of this release made, or holding part of one it did."""
    states, refusals = {}, []
    for leg, plan, _ in legs:
        chan = leg.channel
        entry = ((record or {}).get("channels") or {}).get(chan.name)
        ctx.progress("precheck", msg=f"asking {chan.name} what it holds for {version}")
        client, _ = publishing._client(ctx, chan)
        try:
            held = client.holdings(version, plan, [f["name"] for f in plan["files"]])
        except ChannelError as error:
            raise EnvironmentProblem(f"{chan.kind} channel {chan.name} could not say what it holds for {version}: "
                                     f"{error}; nothing was quoted") from None
        state, reason = decide(chan, plan, held, entry)
        if state == "refuse":
            refusals.append(f"{chan.name}: {reason}")
        else:
            states[chan.name] = state
    return states, refusals


def decide(chan: channels.Channel, plan: dict, held: channels.Holdings, entry: dict | None) -> tuple[str, str | None]:
    """publish, done or refuse (with the reason), from what the channel holds and the record's entry for it."""
    ours = isinstance(entry, dict) and entry.get("state") in ("publishing", "failed")
    release = held.release or {}
    whole = _whole(plan, held)
    if chan.kind == "forgejo":
        if not held.exists:
            tag_at, commit = release.get("tag_commit"), str(plan.get("commit") or "").lower()
            if tag_at:
                same = bool(commit) and (tag_at.startswith(commit) or commit.startswith(tag_at))
                at = "at the line's commit" if same else f"at {tag_at[:12]}, not at the line's commit {commit[:12]}"
                return "refuse", (f"the repository has the tag {release.get('tag')} {at}, with no release on it"
                                  + ("; the earlier run of this release left it, so delete the tag" if ours else ""))
            return "publish", None
        mine = ours and (entry.get("release") or {}).get("id") == release.get("id")
        if mine and whole:
            return "done", None
        if mine:
            return "refuse", (f"the release tagged {release.get('tag')} ({release.get('url') or release.get('id')}) "
                              f"that job {entry.get('job')} made holds {_matching(plan, held)} of "
                              f"{len(plan['files'])} file(s) with the planned bytes; delete that release and its tag, "
                              "then call release.ship again")
        reason = held.conflicts[0] if held.conflicts else f"it holds a release tagged {release.get('tag')}"
        if ours:
            reason += (f"; job {entry.get('job')} of this release was publishing to it when it stopped, so it may be "
                       "that job's: delete the release and its tag, then call release.ship again")
        return "refuse", reason
    if chan.kind == "mirror":
        other = [c for c in held.conflicts if "other bytes" in c]
        if other:
            return "refuse", other[0]
        if not held.exists:
            return "publish", None
        if ours:
            return ("done", None) if whole and release.get("in_metadata") else ("publish", None)
        return "refuse", (f"it holds {release.get('coordinates') or plan['version']}"
                          + (f" ({len(held.files)} file(s)" if held.files else " (")
                          + (", listed in maven-metadata.xml)" if release.get("in_metadata") else ")"))
    if not held.exists:
        return "publish", None
    if ours and (whole or chan.kind == "central"):
        return "done", None
    return "refuse", (held.conflicts[0] if held.conflicts else f"it holds {plan['version']}")


def _matching(plan: dict, held: channels.Holdings) -> int:
    """How many planned files the channel holds with their planned bytes (by SHA-256, else by size)."""
    remote = {f.get("name"): f for f in held.files}
    count = 0
    for wanted in plan["files"]:
        got = remote.get(wanted["name"])
        if got is None:
            continue
        if got.get("sha256"):
            count += str(got["sha256"]).lower() == wanted["sha256"]
        else:
            count += str(got.get("bytes", "")).isdigit() and int(got["bytes"]) == wanted["bytes"]
    return count


def _whole(plan: dict, held: channels.Holdings) -> bool:
    return bool(plan["files"]) and _matching(plan, held) == len(plan["files"])


# ---------------------------------------------------------------------------------------------
# the quote, and what differs from it

def quote(plan: dict) -> dict:
    digest = hashlib.sha256(canonical(plan).encode("utf-8")).hexdigest()
    line, notes = plan["set"], plan.get("notes")
    parts, sending = [], 0
    for entry in plan["channels"]:
        if entry["state"] != "publish":
            why = "found complete from the earlier run" if entry["state"] == "done" and entry.get("plan") else \
                f"done before ({entry.get('release')})"
            parts.append(f"{entry['channel']}: {why}, not published again")
            continue
        sending += 1
        leg = entry["plan"]
        files = ", ".join(f"{f['name']} (sha256 {f['sha256'][:12]})" for f in leg["files"][:4])
        files += f" and {len(leg['files']) - 4} more" if len(leg["files"]) > 4 else ""
        how = " ".join(x for x in (leg.get("visibility"), leg.get("release_type")) if x)
        tag = f", tag {leg['tag']} at {str(leg.get('commit') or '')[:12]}" if leg.get("tag") else ""
        rules = (leg.get("rules") or {}).get("name") or "built in"
        parts.append(f"{leg['kind']} channel {entry['channel']} ({leg['project']} at {leg['endpoint']}, {how}{tag}, "
                     f"rules {rules}): {files}")
    question = (f"Release {plan['project']} {plan['version']}, the bytes set {line['revision'][:12]} names for "
                f"{line['project']} at {line['commit'][:12]}"
                + (" (pinned by the earlier run of this version)" if line.get("pinned") else "")
                + f", {'with notes ' + notes['sha256'][:12] if notes else 'without notes'}, to {sending} channel(s): "
                + "; ".join(parts) + "?")
    return {"summary": f"release {plan['project']} {plan['version']} to {sending} channel(s): "
                       + ", ".join(e["channel"] for e in plan["channels"] if e["state"] == "publish"),
            "max_cost": 0.0, "currency": "USD", "plan": plan, "plan_sha256": digest,
            "prompt": {"question": question, "options": [
                {"label": "Approve", "description": f"Publish exactly these files to these channels (plan "
                                                    f"{digest[:12]}); if anything differs when it runs, you are "
                                                    "asked again."},
                {"label": "Decline", "description": "Cancel the job; nothing is published."}]}}


def changes(before: dict, after: dict) -> list[str]:
    out = []
    old = {e["channel"]: e for e in before.get("channels") or []}
    new = {e["channel"]: e for e in after.get("channels") or []}
    for name in dict.fromkeys([*old, *new]):
        a, b = old.get(name), new.get(name)
        if a is None or b is None:
            out.append(f"{name} was {'added' if a is None else 'removed'}")
        elif a.get("state") != b.get("state"):
            out.append(f"{name}: {a.get('state')} -> {b.get('state')}")
        elif a != b:
            out += [f"{name}: {text}" for text in publishing._changes(a.get("plan") or {}, b.get("plan") or {})] \
                or [f"{name} changed"]
    for key in sorted({*before, *after} - {"channels"}):
        if before.get(key) != after.get(key):
            out.append("the notes changed" if key == "notes" else f"{key}: {before.get(key)!r} -> {after.get(key)!r}")
    return out


# ---------------------------------------------------------------------------------------------
# release.ship

def quote_ship(ctx: Context, project: str, version: str, notes: str | None = None):
    return quote(build(ctx, load(ctx.config, project), version, notes, stage=False).plan)


def ship(ctx: Context, project: str, version: str, notes: str | None = None):
    approved = ctx.quote or {}
    if not isinstance(approved.get("plan"), dict) or approved["plan"].get("flow") != "release.ship":
        raise EnvironmentProblem("there is no approved release plan; a release runs only after a yes on its quote")
    chosen = load(ctx.config, project)
    ctx.progress("stage", msg="copying each channel's files into the job and hashing the copies")
    try:
        built = build(ctx, chosen, version, notes, stage=True)
    except ParamError as error:  # a channel came to hold the version, or the files changed, after the yes
        ctx.finding(f"nothing was published: {error}")
        return {"released": False, "channels": []}
    found = changes(approved["plan"], built.plan)
    if found:
        ctx.log.warning("the release plan differs from the approved one: " + "; ".join(found))
        ctx.requote(quote(built.plan), "; ".join(found))
    store = publishing._store_root(ctx)
    record = built.record or {"schema": SCHEMA, "project": chosen.name, "version": version,
                              "set": {k: v for k, v in built.origin.items() if k != "pinned"}, "channels": {},
                              "created": channels._now()}
    results = {}
    for e in built.plan["channels"]:
        if e["state"] != "done":
            continue
        results[e["channel"]] = {"channel": e["channel"], "state": "done", "earlier": True, "url": e.get("release")}
        if e.get("plan"):  # found complete, from a run that stopped before it could say so
            record["channels"][e["channel"]].update(state="done", found_complete=True, error=None,
                                                    finished=channels._now())
    write_record(store, record)
    stopped = None
    for leg, plan, sources in built.legs:
        chan = leg.channel
        entry = record["channels"].get(chan.name)
        client, secrets = publishing._client(ctx, chan)
        ctx.progress("precheck", msg=f"asking {chan.name} what it holds for {version}")
        try:
            state, reason = decide(chan, plan, client.holdings(version, plan, [f["name"] for f in plan["files"]]),
                                   entry)
        except ChannelError as error:
            state, reason = "refuse", f"it could not say what it holds: {error}"
        if state != "publish":
            stopped = (chan.name, f"{chan.name} changed after the yes ({reason or state}), so it was not published")
            break
        leg_sha = hashlib.sha256(canonical(plan).encode("utf-8")).hexdigest()
        record["channels"][chan.name] = {"state": "publishing", "job": ctx.job, "quote": approved.get("id"),
                                         "plan_sha256": leg_sha, "started": channels._now(),
                                         "release": (entry or {}).get("release")}
        write_record(store, record)
        receipt = channels.Receipt(channel=chan.name, kind=chan.kind, endpoint=chan.base_url, project=chan.project,
                                   version=version, job=ctx.job, quote=approved.get("id"), plan_sha256=leg_sha,
                                   notes_sha256=plan["notes"]["sha256"] if plan.get("notes") else None)
        ctx.progress("publish", msg=f"publishing {version} to {chan.name}")
        try:
            publishing._send(ctx, client, secrets, plan, sources, built.note, receipt, f"receipt-{chan.name}")
        except BaseException as error:
            record["channels"][chan.name].update(state="failed", error=receipt.error, release=receipt.release or None,
                                                 files=receipt.files, receipt=receipt.as_dict())
            write_record(store, record)
            if not isinstance(error, (EnvironmentProblem, ChannelError)):
                raise
            stopped = (chan.name, str(error))
            results[chan.name] = {"channel": chan.name, "state": "failed", "error": str(error)}
            break
        mismatched = [f"{e['name']} is served with other bytes (by {e['verified_by']})" for e in receipt.files
                      if e["verified"] is False] + list(receipt.release.get("mismatched") or [])
        record["channels"][chan.name].update(state="done", finished=channels._now(), release=receipt.release,
                                             files=receipt.files, mismatched=mismatched or None)
        write_record(store, record)
        for text in mismatched:
            ctx.finding(f"{chan.name} published {version}, but {text}")
        results[chan.name] = {"channel": chan.name, "state": "done", "earlier": False,
                              "url": receipt.release.get("url") or receipt.release.get("id"),
                              "files": [{k: e.get(k) for k in ("name", "sha256", "bytes", "url", "verified",
                                                                "verified_by")} for e in receipt.files],
                              "next": receipt.release.get("next")}
    path = ctx.out / f"release-{chosen.name}-{version}.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    ctx.output("record", path, "application/json")
    order = [leg.channel.name for leg in chosen.legs]
    listed = [results.get(name) or {"channel": name, "state": "not attempted"} for name in order]
    done = [r for r in listed if r["state"] == "done"]
    words = "; ".join(f"{r['channel']} {'done before' if r.get('earlier') else 'published'}"
                      + (f" {r['url']}" if r.get("url") else "") for r in done)
    if stopped:
        rest = [r["channel"] for r in listed if r["state"] != "done"]
        raise EnvironmentProblem(f"the release of {chosen.name} {version} stopped at {stopped[0]}: {stopped[1]}. "
                                 f"Done: {words or 'none'}; not done: {', '.join(rest)}. Call release.ship "
                                 f"project={chosen.name} version={version} again once that is fixed: it is quoted "
                                 "for the channels not done, and never publishes again to one done")
    if not ctx.findings:
        ctx.summary(f"released {chosen.name} {version} (set {built.origin['revision'][:12]}) to {len(done)} "
                    f"channel(s): {words}")
    return {"released": True, "project": chosen.name, "version": version, "set": built.origin, "channels": listed,
            "record": str(record_path(store, chosen.name, version))}

