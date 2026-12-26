"""The Store: what CI built, kept by content and found by project and tree.

    <store>/files/<sha256>/<name>          the bytes under their real name, written once, never replaced
    <store>/index/<project>/<tree>.json    {project, tree, commits, artifacts: {name: {sha256, bytes, job, run,
                                           identity}}, builds: {<identity>: {sets, commits, artifacts}}}
    <store>/index/<project>/<tree>+<d>.json   the same for a build against stand-ins, with {against: {project: key}};
                                           <d> is a digest of them (built_key), so it never answers for the line's build
    <store>/seeded/<sha256>.json           where a file no container builds came from, and why it was added

A build's bytes may depend on the set it was built against (a manifest naming the platform's digest), so one tree
can have other files under another set. ``artifacts`` is the tree's first build of each file; ``builds`` keeps each
build by the set identity it ran under (WB_SET_IDENTITY: the platform and what the project uses), with the set
revisions it was seen under, and ``find`` with an identity (or a revision) answers with that build's files. Two
builds of a tree that differ under one identity are a ``disagreements`` entry; under two identities they are not.
An entry written before builds were kept has ``artifacts`` alone, and is read as it always was.

Only Workbench writes it: ``ci.run`` after a producing job passed, from the copy the run record keeps, and
``wb store add`` for seeded bytes. Every file also goes into the pin cache under its bare SHA-256, so the tools of
commits that read WB_PIN_CACHE find it. Reads re-hash before they hand a path out.

Two runs of one project may write at once. A file is written under a name of its own and moved into place, and two
writers of one SHA-256 write the same bytes; an index entry is read, merged and written under its own lock, so one
run's commit or artifact is never lost to another's write."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

from . import filelock

INDEX_LOCK_STALE = 60.0  # seconds: an index entry's read, merge and write take milliseconds


class StoreError(Exception):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _settled_sha256(path: Path, attempts: int = 40) -> str:
    """``sha256(path)``, retried while Windows denies the read because another writer is putting the same file in
    place (a write-once file is replaced only by its own bytes, so the wait is short)."""
    for attempt in range(attempts):
        try:
            return sha256(path)
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.02 * (attempt + 1))
    raise AssertionError("unreachable")


def _write_once(source: Path, target: Path, digest: str):
    """Keeps ``source`` at ``target``, a name its SHA-256 ``digest`` addresses. The Store never replaces a file; but
    a file at that name with other bytes is not the file the name stands for (a crash cut it short, or the disk
    damaged it), so it is set aside and the right bytes written, which is what every record naming it means."""
    if target.is_file():
        if _held(target, digest):
            return
        with filelock.healing(target):
            if _held(target, digest):  # another writer healed it first
                return
            filelock.set_aside(target)
            _place(source, target, digest)
        return
    _place(source, target, digest)


def _held(target: Path, digest: str) -> bool:
    """Whether ``target`` holds the bytes of ``digest``; a file moved away while it is read holds nothing."""
    try:
        return _settled_sha256(target) == digest
    except FileNotFoundError:
        return False


def _place(source: Path, target: Path, digest: str):
    target.parent.mkdir(parents=True, exist_ok=True)
    part = filelock.part_of(target)
    try:
        # Copied through a file this process opened for writing, so a read-only source is kept like any other, and
        # synced before the name says it is there; the source's times and mode follow.
        with open(source, "rb") as given, open(part, "wb") as stream:
            shutil.copyfileobj(given, stream, 1 << 20)
            filelock.sync(stream)
        shutil.copystat(source, part)
        if sha256(part) != digest:
            raise StoreError(f"{source} changed while it was copied into the Store")
        try:
            filelock.replace(part, target)
        except PermissionError:
            # Another writer put the same file in place and a reader holds it open: the bytes are there already.
            if not (target.is_file() and _settled_sha256(target) == digest):
                raise
        filelock.sync_folder(target.parent)
    finally:
        _remove_part(part)


def _remove_part(part: Path):
    """Removes a part file left by a copy that did not finish, read-only or not."""
    if not part.exists():
        return
    try:
        os.chmod(part, stat.S_IWRITE | stat.S_IREAD)
        part.unlink()
    except OSError:
        pass  # a part file is never read as a record; gc removes what is left


def put(store: Path, source: Path, digest: str | None = None, pins: Path | None = None) -> Path:
    """Keeps ``source`` by its SHA-256 (and in the pin cache ``pins``); returns the kept file."""
    digest = digest or sha256(source)
    if sha256(source) != digest:
        raise StoreError(f"{source} is not {digest}")
    kept = store / "files" / digest / source.name
    _write_once(source, kept, digest)
    if pins is not None:
        try:
            _write_once(source, pins / digest, digest)
        except OSError:
            pass  # a pin cache that cannot be written only means a tool builds the file itself
    return kept


def built_key(tree: str, against: dict | None = None) -> str:
    """The index key of a build of ``tree``: the tree itself for a build against the lines, or, for one against
    stand-ins ({project: the key of the stand-in's own build}), the tree and a digest of them. A build against
    stand-ins is found only by that key, so it never answers for the line's build of the same tree."""
    if not against:
        return tree
    text = json.dumps(sorted((str(name), str(key)) for name, key in against.items()))
    return f"{tree}+{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"


def key_of(entry: dict) -> str:
    """An index entry's key: its tree, with what it was built against."""
    return built_key(entry["tree"], entry.get("against"))


def record(store: Path, project: str, tree: str, commit: str, artifacts: dict, against: dict | None = None,
           identity: str = "", revision: str = "") -> Path:
    """Adds ``artifacts`` ({name: {sha256, bytes, job, run}}) to the index of ``project`` at ``tree``, or, built
    against stand-ins (``against``, {project: key}), to the entry of that build (``built_key``). With the set
    ``identity`` the build ran under (and the set ``revision``), its files are kept under ``builds`` too, and a file
    that differs from the first build's only because another identity built it is no disagreement."""
    path = store / "index" / project / f"{built_key(tree, against)}.json"
    with _entry_lock(path):
        try:
            current = filelock.record(path)
        except OSError as error:  # not readable just now: never taken for damage, so nothing is lost
            raise StoreError(f"the Store's index entry {path} cannot be read ({error})") from None
        if not isinstance(current, dict):
            # None yet, or one a crash left empty or cut short: set aside and begun again, since the runs that
            # recorded it still hold their artifacts, and a damaged entry must not stop every later run of the tree.
            aside = filelock.set_aside(path) if current == filelock.DAMAGED else None
            current = {"project": project, "tree": tree, "commits": [], "artifacts": {},
                       **({"against": dict(sorted(against.items()))} if against else {})}
            if aside is not None:
                current["recovered"] = {"from": aside.name, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if commit not in current["commits"]:
            current["commits"].append(commit)
        build = None
        if identity:
            build = current.setdefault("builds", {}).setdefault(identity, {"sets": [], "commits": [], "artifacts": {}})
            if revision and revision not in build["sets"]:
                build["sets"].append(revision)
            if commit not in build["commits"]:
                build["commits"].append(commit)
        for name, given in artifacts.items():
            item = {**given, "identity": identity} if identity else dict(given)
            if build is not None:
                held = build["artifacts"].get(name)
                if held and held["sha256"] != item["sha256"]:
                    # Two builds of one tree under one set identity differ: a bytes problem worth seeing.
                    _disagree(current, name, held, item)
                    continue
                if not held:
                    build["artifacts"][name] = item
            known = current["artifacts"].get(name)
            if known and known["sha256"] != item["sha256"]:
                if identity and known.get("identity") and known["identity"] != identity:
                    continue  # another set's build of the tree: kept under its identity, the first build stays
                # Two builds of one tree differ, and nothing says they ran under other sets: never a silent
                # replacement.
                _disagree(current, name, known, item)
                continue
            if not known or not known.get("identity"):
                current["artifacts"][name] = item
        filelock.write_json(path, current)
    return path


def _disagree(entry: dict, name: str, kept: dict, other: dict):
    """Notes, once, that a build of the entry's tree made other bytes of ``name`` than the ``kept`` ones."""
    found = {"name": name, "kept": kept["sha256"], "other": other["sha256"], "run": other.get("run")}
    if other.get("identity"):
        found["identity"] = other["identity"]
    known = entry.setdefault("disagreements", [])
    if not any((d.get("name"), d.get("kept"), d.get("other")) == (name, found["kept"], found["other"]) for d in known):
        known.append(found)


def _entry_lock(path: Path):
    """The lock one index entry's read, merge and write hold."""
    return filelock.exclusive(path.with_name(path.name + ".lock"), stale=INDEX_LOCK_STALE)


def find(store: Path, project: str, tree: str, identity: str = "", revision: str = "") -> dict | None:
    """The index of ``project`` at ``tree`` (or at a ``built_key``), or None when CI built nothing there. With a set
    ``identity`` (or, failing that, a set ``revision``) that a build of the tree ran under, its ``artifacts`` are
    that build's files (the first build's for a file it did not make) and ``identity`` names it; otherwise the
    first build's, as an entry from before builds were kept says."""
    path = store / "index" / project / f"{tree}.json"
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    chosen = build_of(entry, identity, revision)
    if chosen is None:
        return entry
    name, build = chosen
    return {**entry, "artifacts": {**entry.get("artifacts", {}), **build.get("artifacts", {})}, "identity": name}


def build_of(entry: dict, identity: str = "", revision: str = "") -> tuple[str, dict] | None:
    """(identity, build) of the entry's build under the set ``identity``, else the one seen under the set
    ``revision``; None when the entry keeps neither."""
    builds = entry.get("builds") or {}
    if identity and identity in builds:
        return identity, builds[identity]
    if revision:
        for name, build in builds.items():
            if revision in (build.get("sets") or []):
                return name, build
    return None


def files_of(entry: dict) -> dict[tuple[str, str], dict]:
    """Every file an index entry names, its first build's and every build's, by (name, sha256)."""
    found = {}
    for items in [entry.get("artifacts") or {}, *[(b or {}).get("artifacts") or {}
                                                 for b in (entry.get("builds") or {}).values()]]:
        for name, item in items.items():
            found.setdefault((name, item["sha256"]), item)
    return found


def path_of(store: Path, digest: str, name: str) -> Path:
    """The kept file for ``digest``, re-hashed before it is handed out."""
    kept = store / "files" / digest / name
    if not kept.is_file():
        raise StoreError(f"the Store has no {name} with SHA-256 {digest}")
    if sha256(kept) != digest:
        raise StoreError(f"the Store's {kept} no longer hashes to {digest}; it was changed outside Workbench")
    return kept


def seed(store: Path, source: Path, label: str, origin: str, reason: str, pins: Path | None = None) -> dict:
    """Adds bytes no container can build, with where they came from and why; returns their record."""
    digest = sha256(source)
    kept = put(store, source, digest, pins)
    note = {"sha256": digest, "name": source.name, "as": label, "source": origin, "reason": reason,
            "bytes": kept.stat().st_size, "added": time.strftime("%Y-%m-%dT%H:%M:%S")}
    filelock.write_json(store / "seeded" / f"{digest}.json", note)
    return note


def _write_json(path: Path, value: dict):
    filelock.write_json(path, value)


def entries(store: Path, project: str | None = None) -> list[dict]:
    """Every index entry, or one project's, oldest tree first by when it was recorded."""
    folder = store / "index"
    paths = sorted((folder / project).glob("*.json") if project else folder.glob("*/*.json"),
                   key=lambda p: p.stat().st_mtime)
    found = []
    for path in paths:
        try:
            found.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return found


def note_verified(store: Path, project: str, tree: str, verdict: dict) -> dict:
    """Records a cold rebuild's verdict on ``project`` at ``tree`` (an entry's ``key_of``): {at, job, reproduced,
    differ: [...]}, and, when the verdict names the set ``identity`` it rebuilt under, on that build too."""
    path = store / "index" / project / f"{tree}.json"
    with _entry_lock(path):
        current = json.loads(path.read_text(encoding="utf-8"))
        current["verified"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), **verdict}
        build = (current.get("builds") or {}).get(verdict.get("identity") or "")
        if build is not None:
            build["verified"] = current["verified"]
        _write_json(path, current)
    return current


def export(store: Path, target: Path, project: str | None = None, trees: set[str] | None = None) -> dict:
    """Copies index entries (one project's, or only ``trees`` of it) with the files they name and every seeded
    note into ``target``, laid out as a Store, so ``import_from`` can take them on another machine."""
    files = notes = 0
    chosen = [e for e in entries(store, project) if not trees or e["tree"] in trees or key_of(e) in trees]
    for entry in chosen:
        for name, digest in files_of(entry):
            _write_once(path_of(store, digest, name), target / "files" / digest / name, digest)
            files += 1
        _write_json(target / "index" / entry["project"] / f"{key_of(entry)}.json", entry)
    for note in sorted((store / "seeded").glob("*.json")):
        meta = json.loads(note.read_text(encoding="utf-8"))
        _write_once(path_of(store, meta["sha256"], meta["name"]), target / "files" / meta["sha256"] / meta["name"],
                    meta["sha256"])
        _write_json(target / "seeded" / note.name, meta)
        notes += 1
    return {"entries": len(chosen), "files": files, "seeded": notes}


def import_from(store: Path, source: Path, pins: Path | None = None) -> dict:
    """Takes a folder ``export`` wrote: every file re-hashed into the Store (a file that is not its SHA-256 is
    refused), its index entries merged as ``record`` merges a build, and seeded notes this Store lacks."""
    files = 0
    for entry in entries(source):
        for name, digest in files_of(entry):
            put(store, source / "files" / digest / name, digest, pins)
            files += 1
        builds = entry.get("builds") or {}
        first: dict[str, dict] = {}  # the first build's files, by the identity each was built under
        for name, item in (entry.get("artifacts") or {}).items():
            first.setdefault(item.get("identity") or "", {})[name] = item
        for identity, items in sorted(first.items()):
            for commit in entry.get("commits") or []:
                record(store, entry["project"], entry["tree"], commit, items, entry.get("against"), identity)
        for identity, build in sorted(builds.items()):
            for commit in build.get("commits") or entry.get("commits") or []:
                for revision in build.get("sets") or [""]:
                    record(store, entry["project"], entry["tree"], commit, build.get("artifacts") or {},
                           entry.get("against"), identity, revision)
    notes = 0
    for note in sorted((source / "seeded").glob("*.json")):
        meta = json.loads(note.read_text(encoding="utf-8"))
        put(store, source / "files" / meta["sha256"] / meta["name"], meta["sha256"], pins)
        if not (store / "seeded" / note.name).is_file():
            _write_json(store / "seeded" / note.name, meta)
            notes += 1
    return {"files": files, "seeded": notes}
