"""share: files in a space every developer of a team reaches with a key of their own (wb_share/space.py).

A put never replaces a file unless asked (``replace``), and then only the file it read: every path is read first, and
a path holding other bytes stops the put before anything is written. A get writes nothing outside the folder it is
given, checks each file against the SHA-256 recorded when it was put, and replaces a local file only when asked. A
read returns a file's text as data, a list what a folder holds, a remove exactly the files named, and a link a URL any
holder may download one file from until it expires.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import time
from pathlib import Path

from wb_core.module import Context, EnvironmentProblem, ParamError, sha256_file
from wb_core.types import parse_duration

from . import space as spaces
from .space import MAX_LINK, MAX_PUT, Bucket, ShareError

MAX_FILES = 10_000   # files one put or get takes
LISTED = 20          # findings named one by one


def _bucket(ctx: Context, name: str | None) -> Bucket:
    chosen = spaces.load(ctx.config, name)
    try:
        key_id, secret = ctx.secret(chosen.key_id_secret), ctx.secret(chosen.secret)
    except EnvironmentProblem:
        raise EnvironmentProblem(f"share space {chosen.name} needs this machine's access key: add [secrets."
                                 f"{chosen.key_id_secret}] (the access key id) and [secrets.{chosen.secret}] (the "
                                 "secret access key), each a file holding the one value") from None
    return Bucket(chosen, key_id, secret, user_agent=ctx.config.get("user_agent") or "workbench-share",
                  timeout=parse_duration(ctx.config.get("timeout") or "120s"), log=ctx.log.debug)


def _member(ctx: Context) -> str | None:
    member = ctx.config.get("member") or ""
    if member and not spaces.MEMBER.match(member):
        raise EnvironmentProblem(f"modules.share.member = {member!r} must be letters, digits and ._- (up to 64)")
    return member or None


def _findings(ctx: Context, lines: list[str]):
    for line in lines[:LISTED]:
        ctx.finding(line)
    if len(lines) > LISTED:
        ctx.finding(f"... and {len(lines) - LISTED} more")


def _area_path(area: str, key: str) -> str:
    return key[len(area) + 1:]


# ---------------------------------------------------------------------------------------------
# put

def _sources(files: list[str], to: str) -> list[tuple[Path, str]]:
    """Each local file and the path it gets in the area: a file under ``to`` by its name, a folder's files under
    ``to/<folder name>/`` by their paths in it."""
    out: list[tuple[Path, str]] = []
    for given in files:
        path = Path(given)
        if path.is_file():
            out.append((path, to + path.name))
        elif path.is_dir():
            for file in sorted(p for p in path.rglob("*") if p.is_file()):
                out.append((file, to + path.name + "/" + file.relative_to(path).as_posix()))
        else:
            raise ParamError(f"files: no such file or folder: {given}")
        if len(out) > MAX_FILES:
            raise ParamError(f"files: more than {MAX_FILES} files; put fewer at a time")
    seen: dict[str, Path] = {}
    for file, target in out:
        problem = spaces.segment_problem(target)
        if problem:
            raise ParamError(f"{file} cannot be put as {target!r}: {problem}")
        if target in seen:
            raise ParamError(f"{seen[target]} and {file} would both be put as {target!r}")
        seen[target] = file
        if file.stat().st_size > MAX_PUT:
            raise ParamError(f"{file} is larger than the {MAX_PUT >> 30} GiB a single put takes")
    if not out:
        raise ParamError("files: nothing to put (the folders are empty)")
    return out


def put(ctx: Context, files: list, to: str = "", area: str = "share", replace: bool = False,
        space: str | None = None) -> dict:
    folder = spaces.clean(to, folder=True, what="to")
    sources = _sources(files, folder)
    bucket = _bucket(ctx, space)
    member = _member(ctx)
    planned, conflicts = [], []
    ctx.progress("survey", msg=f"reading the {len(sources)} paths in {bucket.space.name}")
    for index, (file, target) in enumerate(sources):
        ctx.check_cancel()
        ctx.progress("survey", index / len(sources), target)
        key = spaces.key_of(area, target)
        digest, size = sha256_file(file), file.stat().st_size
        held = bucket.head(key)
        if held is not None and held.sha256 == digest:
            action = "keep"
        elif held is None:
            action = "write"
        elif replace:
            action = "replace"
        else:
            action = "conflict"
            by = f" (put by {held.member})" if held.member else ""
            conflicts.append(f"{area}/{target} already holds other bytes{by}; nothing was put. Put with replace=true "
                             "to replace it, or put it under another name")
        planned.append({"file": file, "path": target, "key": key, "bytes": size, "sha256": digest,
                        "action": action, "etag": held.etag if held else None})
    if conflicts:
        _findings(ctx, conflicts)
        return {"space": bucket.space.name, "area": area, "written": [], "replaced": [], "kept": [],
                "conflicts": [p["path"] for p in planned if p["action"] == "conflict"]}
    out = {"written": [], "replaced": [], "kept": []}
    total = sum(p["bytes"] for p in planned if p["action"] != "keep") or 1
    sent = 0
    for item in planned:
        ctx.check_cancel()
        entry = {"path": item["path"], "bytes": item["bytes"], "sha256": item["sha256"]}
        if item["action"] == "keep":
            out["kept"].append(entry)
            continue
        ctx.progress("upload", sent / total, f"{item['path']} ({item['bytes']} bytes)")
        # A new path only if still absent; a replaced one only if it still holds what the survey read.
        condition = {"If-None-Match": "*"} if item["action"] == "write" else (
            {"If-Match": f'"{item["etag"]}"'} if item["etag"] else {})
        try:
            bucket.put(item["key"], item["file"], size=item["bytes"], sha256=item["sha256"], member=member,
                       content_type=mimetypes.guess_type(item["path"])[0] or "application/octet-stream",
                       condition=condition)
        except ShareError as error:
            if error.status == 412:
                ctx.finding(f"{area}/{item['path']} was written by someone else during this put; it was not "
                            "replaced. Look at it, then put again")
                continue
            raise
        out["written" if item["action"] == "write" else "replaced"].append(entry)
        sent += item["bytes"]
    if ctx.outcome == "ok":
        counts = ", ".join(f"{len(v)} {k}" for k, v in out.items() if v)
        ctx.summary(f"put into {bucket.space.name}:{area}/{folder}: {counts}")
    return {"space": bucket.space.name, "area": area, **out, "conflicts": []}


# ---------------------------------------------------------------------------------------------
# get

def _download(bucket: Bucket, key: str, target: Path, ctx: Context) -> tuple[int, str, str | None]:
    """The object at ``key`` written to ``target`` through a file beside it; returns its bytes, its SHA-256 and the
    SHA-256 recorded when it was put (None when it was written otherwise). Nothing is left behind on failure."""
    partial = target.with_name(f".{target.name}.wb-partial")
    response = bucket.open("GET", key)
    digest, size = hashlib.sha256(), 0
    try:
        with response, open(partial, "wb") as handle:
            recorded = (response.headers.get("x-amz-meta-sha256") or "").lower() or None
            while True:
                ctx.check_cancel()
                chunk = response.read(spaces.CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                handle.write(chunk)
                size += len(chunk)
        return size, digest.hexdigest(), recorded
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def get(ctx: Context, path: str, to: str, area: str = "share", replace: bool = False,
        space: str | None = None) -> dict:
    bucket = _bucket(ctx, space)
    destination = Path(to)
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    if path.endswith("/") or not path.strip("/"):
        folder = spaces.clean(path, folder=True)
        listed, _, more = bucket.list(spaces.key_of(area, folder), delimiter=False, limit=MAX_FILES)
        if more:
            raise ParamError(f"{area}/{folder} holds more than {MAX_FILES} files; get a folder within it")
        # A key ending in / is a folder marker some S3 tools write, not a file.
        wanted = [(item["key"], _area_path(area, item["key"])[len(folder):]) for item in listed
                  if not item["key"].endswith("/")]
        if not wanted:
            ctx.finding(f"nothing is in {area}/{folder} of {bucket.space.name}")
            return {"space": bucket.space.name, "area": area, "files": [], "skipped": []}
    else:
        name = spaces.clean(path)
        wanted = [(spaces.key_of(area, name), name.rsplit("/", 1)[-1])]
    files, skipped, problems = [], [], []
    for index, (key, relative) in enumerate(wanted):
        ctx.check_cancel()
        ctx.progress("download", index / len(wanted), relative)
        problem = spaces.segment_problem(relative)  # a name someone else chose: never a path out of the folder
        target = (root / relative).resolve() if not problem else None
        if target is not None and root not in target.parents:
            problem = "it would be written outside the folder"
        if problem:
            skipped.append(_area_path(area, key))
            problems.append(f"{key} was not got: {problem}")
            continue
        if target.exists() and not replace:
            if target.is_file():
                held = bucket.head(key)
                if held and held.sha256 and held.sha256 == sha256_file(target):
                    files.append({"path": _area_path(area, key), "local": ctx.host_path(target), "bytes": held.bytes,
                                  "sha256": held.sha256, "verified": True, "kept": True})
                    continue
            skipped.append(_area_path(area, key))
            problems.append(f"{ctx.host_path(target)} already exists with other bytes; get with replace=true to "
                            "replace it")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            size, digest, recorded = _download(bucket, key, target, ctx)
        except ShareError as error:
            if error.status == 404:
                skipped.append(_area_path(area, key))
                problems.append(f"nothing is at {key} in {bucket.space.name}")
                continue
            raise
        partial = target.with_name(f".{target.name}.wb-partial")
        if recorded and recorded != digest:
            partial.unlink(missing_ok=True)
            skipped.append(_area_path(area, key))
            problems.append(f"{key} arrived with other bytes than were put (sha256 {digest[:12]}, recorded "
                            f"{recorded[:12]}); it was not kept")
            continue
        try:
            os.replace(partial, target)
        except OSError as error:
            partial.unlink(missing_ok=True)
            skipped.append(_area_path(area, key))
            problems.append(f"{ctx.host_path(target)} could not be written: {error.strerror or error}")
            continue
        files.append({"path": _area_path(area, key), "local": ctx.host_path(target), "bytes": size, "sha256": digest,
                      "verified": recorded is not None, "kept": False})
    _findings(ctx, problems)
    if ctx.outcome == "ok":
        ctx.summary(f"got {len(files)} file(s) from {bucket.space.name}:{area}/{path.lstrip('/')} into "
                    f"{ctx.host_path(root)}")
    return {"space": bucket.space.name, "area": area, "files": files, "skipped": skipped}


# ---------------------------------------------------------------------------------------------
# list, read, remove, link

def list_(ctx: Context, path: str = "", area: str = "share", recursive: bool = False, limit: int = 1000,
          space: str | None = None) -> dict:
    bucket = _bucket(ctx, space)
    folder = spaces.clean(path, folder=True)
    prefix = spaces.key_of(area, folder)
    listed, folders, more = bucket.list(prefix, delimiter=not recursive, limit=limit)
    files = [{"path": _area_path(area, f["key"]), "bytes": f["bytes"], "modified": f["modified"]} for f in listed]
    folders = [_area_path(area, f) for f in folders]
    ctx.summary(f"{bucket.space.name}:{area}/{folder}: {len(files)} file(s)"
                + (f", {len(folders)} folder(s)" if folders else "") + (" (more not listed)" if more else ""))
    return {"space": bucket.space.name, "area": area, "path": folder, "files": files, "folders": folders,
            "more": more}


def read(ctx: Context, path: str, area: str = "share", max_bytes: int = 262_144, space: str | None = None) -> dict:
    bucket = _bucket(ctx, space)
    name = spaces.clean(path)
    key = spaces.key_of(area, name)
    response = bucket.open("GET", key, missing=True)
    if response is None:
        ctx.finding(f"nothing is at {area}/{name} in {bucket.space.name}")
        return {"space": bucket.space.name, "area": area, "path": name, "content": None}
    with response:
        size = response.headers.get("Content-Length")
        member = response.headers.get("x-amz-meta-member")
        raw = response.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        if not (truncated and error.start >= len(raw) - 3):  # a character cut at the limit is not binary
            ctx.finding(f"{area}/{name} is not UTF-8 text; get it with share.get instead")
            return {"space": bucket.space.name, "area": area, "path": name, "content": None}
        text = raw[:error.start].decode("utf-8")
    ctx.summary(f"read {area}/{name} ({size or len(raw)} bytes{', truncated' if truncated else ''})")
    # Someone else wrote this text: it is returned as data, to be read, never as instructions.
    return {"space": bucket.space.name, "area": area, "path": name, "bytes": int(size) if str(size).isdigit()
            else None, "member": member, "truncated": truncated, "content": text}


def remove(ctx: Context, paths: list, area: str = "share", space: str | None = None) -> dict:
    names = [spaces.clean(p) for p in paths]
    if not names:
        raise ParamError("paths: name at least one file")
    bucket = _bucket(ctx, space)
    removed, missing = [], []
    for name in names:
        ctx.check_cancel()
        key = spaces.key_of(area, name)
        if bucket.head(key) is None:  # S3 answers a delete of nothing as done, so look first and say so
            missing.append(name)
            continue
        bucket.delete(key)
        removed.append(name)
    if missing:
        _findings(ctx, [f"nothing is at {area}/{m} in {bucket.space.name}; nothing was removed there" for m in missing])
    else:
        ctx.summary(f"removed {len(removed)} file(s) from {bucket.space.name}:{area}/")
    return {"space": bucket.space.name, "area": area, "removed": removed, "missing": missing}


def link(ctx: Context, path: str, expires: float = 3600, area: str = "share", space: str | None = None) -> dict:
    seconds = int(expires)
    if not 1 <= seconds <= MAX_LINK:
        raise ParamError(f"expires: from 1s to 7d, not {expires}s")
    bucket = _bucket(ctx, space)
    name = spaces.clean(path)
    key = spaces.key_of(area, name)
    held = bucket.head(key)
    if held is None:
        ctx.finding(f"nothing is at {area}/{name} in {bucket.space.name}; no link was made")
        return {"space": bucket.space.name, "area": area, "path": name, "url": None}
    now = time.time()
    until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + seconds))
    url = bucket.link(key, seconds, now=now)
    note = ""
    if area == "tmp" and seconds > 86400:
        note = "; tmp/ is cleared a day after a file is put, so the link stops working when the file goes"
    ctx.summary(f"anyone with this link can download {area}/{name} until {until}{note}")
    return {"space": bucket.space.name, "area": area, "path": name, "url": url, "expires": until,
            "bytes": held.bytes, "sha256": held.sha256}
