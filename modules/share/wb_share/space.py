"""A share space: one bucket of an S3-compatible service (Cloudflare R2), reached by each developer with an access key
of their own, in two areas: ``share/``, kept until someone removes it, and ``tmp/``, which the bucket's lifecycle rule
clears a day after a file was written. Workbench never sets that rule; the space's owner does, once, on the bucket.

Every request goes to the service's S3 API (``base_url``, path style: ``<base_url>/<bucket>/<key>``), signed with
Signature Version 4 (``wb_release.mirror.sign``) by the access key id and secret access key that Workbench secrets
name. A link is the same signature in the query string (``presign``), good for one GET of one file until it expires.
Bodies stream both ways, so a large file is never read into memory.

A path in a space is ``<folder>/<name>`` under an area: segments of letters, digits and ``._+-=@,()~ `` and no ``.``
or ``..``, so a path names the same file on every machine and never one outside the folder a download writes to.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from xml.etree import ElementTree

from wb_core import types
from wb_core.module import EnvironmentProblem, ParamError
from wb_release.mirror import ALGORITHM, EMPTY, UNRESERVED, sign
from wb_release.transport import checked_url, excerpt, loopback

AREAS = ("share", "tmp")
MAX_PUT = 5 * 2**30          # one PUT: the service takes no larger body in a single part
MAX_LINK = 7 * 86400         # a presigned link lives at most seven days
MAX_KEY = 1024               # bytes of a whole object key
MAX_ANSWER = 32 * 2**20      # a listing or an error is metadata; a larger answer is refused
CHUNK = 2**20
S3_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
SEGMENT = re.compile(r"^[A-Za-z0-9._+\-=@,()~ ]+$")
WINDOWS_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(\..*)?$", re.IGNORECASE)
MEMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
BUCKET = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")

SPACE_FIELDS = {
    "base_url": {"type": "string"},
    "bucket": {"type": "string"},
    "region": {"type": "string", "default": "auto", "pattern": r"^[a-z0-9-]{1,32}$"},
    "key_id_secret": {"type": "string"},
    "secret": {"type": "string"},
}


class ShareError(Exception):
    """The service refused a request, answered with something unexpected, or could not be reached."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Space:
    name: str
    base_url: str
    bucket: str
    region: str
    key_id_secret: str
    secret: str

    @property
    def where(self) -> str:
        return f"modules.share.spaces.{self.name}"


def load(config: dict, name: str | None) -> Space:
    """The space ``name`` of ``[modules.share.spaces]``; without a name, ``space`` from config, else the only one."""
    spaces = config.get("spaces") or {}
    if not isinstance(spaces, dict) or not spaces:
        raise EnvironmentProblem("no share space is configured: add one under [modules.share.spaces.<name>] "
                                 "(base_url, bucket, key_id_secret, secret)")
    if not name:
        name = config.get("space") or (next(iter(spaces)) if len(spaces) == 1 else "")
        if not name:
            raise ParamError(f"name a space (space=): there are {len(spaces)} ({', '.join(sorted(spaces))}) and "
                             "[modules.share] space names none")
    if name not in spaces:
        raise ParamError(f"no share space {name!r} in [modules.share.spaces] (have: {', '.join(sorted(spaces))})")
    where = f"modules.share.spaces.{name}"
    raw = spaces[name]
    if not isinstance(raw, dict):
        raise EnvironmentProblem(f"{where} must be a table")
    try:
        values = types.validate(SPACE_FIELDS, raw, where="keys")
        values["base_url"] = checked_url(values["base_url"], f"{where}.base_url")
    except types.ValueError_ as error:
        raise EnvironmentProblem(f"{where}.{error.field}: {error.detail}") from None
    except ValueError as error:
        raise EnvironmentProblem(str(error)) from None
    if not BUCKET.match(values["bucket"]):
        raise EnvironmentProblem(f"{where}.bucket = {values['bucket']!r} is not a bucket name")
    return Space(name=name, **values)


# ---------------------------------------------------------------------------------------------
# paths

def clean(value: str, *, folder: bool = False, what: str = "path") -> str:
    """A path in an area as a command is given it: ``a/b/c.txt``, or with ``folder`` a folder (``a/b/``, or empty for
    the whole area). Refuses what would not name one file the same way on every machine."""
    text = value or ""
    if "\\" in text:
        raise ParamError(f"{what} {value!r}: use / between folders")
    if folder:
        text = text.strip("/")
        if not text:
            return ""
    elif not text:
        raise ParamError(f"{what} is empty")
    elif text.startswith("/") or text.endswith("/"):
        raise ParamError(f"{what} {value!r} names a folder; name a file")
    problem = segment_problem(text)
    if problem:
        raise ParamError(f"{what} {value!r}: {problem}")
    return text + "/" if folder else text


def segment_problem(path: str) -> str | None:
    """Why ``path`` (segments joined by /) cannot be a path in a space or below a local folder; None when it can."""
    if len(path.encode("utf-8")) > MAX_KEY - 16:
        return "longer than a key may be"
    for part in path.split("/"):
        if part in ("", ".", ".."):
            return f"segment {part!r} is not a name"
        if not SEGMENT.match(part):
            return f"segment {part!r} holds a character other than letters, digits and ._+-=@,()~ and space"
        if part != part.strip() or part.endswith("."):
            return f"segment {part!r} starts or ends with a space, or ends with a dot"
        if WINDOWS_RESERVED.match(part):
            return f"segment {part!r} is a name Windows reserves"
    return None


def key_of(area: str, path: str) -> str:
    if area not in AREAS:
        raise ParamError(f"area must be one of {', '.join(AREAS)}, not {area!r}")
    return f"{area}/{path}"


# ---------------------------------------------------------------------------------------------
# Signature Version 4 in the query string: a presigned link

def _encode(text: str, safe: str = UNRESERVED) -> str:
    return urllib.parse.quote(text, safe=safe)


def _signing_key(secret: str, day: str, region: str, service: str) -> bytes:
    key = f"AWS4{secret}".encode("utf-8")
    for part in (day, region, service, "aws4_request"):
        key = hmac.new(key, part.encode("utf-8"), hashlib.sha256).digest()
    return key


def presign(method: str, url: str, *, key_id: str, secret: str, region: str, expires: int,
            now: float | None = None, service: str = "s3") -> str:
    """``url`` signed in its query string for ``expires`` seconds: anyone holding the result may make that one request
    until then. Only ``host`` is signed and the payload is ``UNSIGNED-PAYLOAD``, as a link needs; the URL's path is
    taken as already encoded, once."""
    if not 1 <= expires <= MAX_LINK:
        raise ValueError(f"a link lives from 1 second to {MAX_LINK} seconds, not {expires}")
    parts = urllib.parse.urlsplit(url)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() if now is None else now))
    day = stamp[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query += [("X-Amz-Algorithm", ALGORITHM), ("X-Amz-Credential", f"{key_id}/{scope}"), ("X-Amz-Date", stamp),
              ("X-Amz-Expires", str(int(expires))), ("X-Amz-SignedHeaders", "host")]
    canonical_query = "&".join(f"{_encode(k)}={_encode(v)}" for k, v in sorted(query))
    canonical = "\n".join([method, parts.path or "/", canonical_query, f"host:{parts.netloc.lower()}\n", "host",
                           "UNSIGNED-PAYLOAD"])
    text = "\n".join([ALGORITHM, stamp, scope, hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    signature = hmac.new(_signing_key(secret, day, region, service), text.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{parts.scheme}://{parts.netloc}{parts.path}?{canonical_query}&X-Amz-Signature={signature}"


# ---------------------------------------------------------------------------------------------
# the bucket

class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a signed request never follows a redirect: the 3xx surfaces as an error


@dataclass
class Held:
    """What the bucket holds at a key."""

    bytes: int | None
    sha256: str | None     # the SHA-256 Workbench recorded when it wrote the file; None for a file written otherwise
    etag: str | None
    member: str | None
    modified: str | None


class Bucket:
    def __init__(self, space: Space, key_id: str, secret: str, *, user_agent: str, timeout: float, log=None):
        self.space, self.key_id, self.secret = space, key_id, secret
        self.user_agent, self.timeout, self.log = user_agent, timeout, log

    # -- requests --------------------------------------------------------------------------------
    def url(self, key: str = "", query: list[tuple[str, str]] | None = None) -> str:
        url = f"{self.space.base_url}/{self.space.bucket}"
        if key:
            url += "/" + _encode(key, "/" + UNRESERVED)
        if query:  # encoded exactly as the signature's canonical query encodes it, so the two always agree
            url += "?" + "&".join(f"{_encode(k)}={_encode(v)}" for k, v in sorted(query))
        return url

    def open(self, method: str, key: str = "", *, query=None, body=None, length: int | None = None,
             sha256: str = EMPTY, headers: dict | None = None, missing: bool = False):
        """One signed request; returns the open response (the caller reads and closes it), or None for a 404 when
        ``missing``."""
        url = self.url(key, query)
        extra = dict(headers or {})
        extra.update(sign(method, url, key_id=self.key_id, secret=self.secret, region=self.space.region,
                          payload_sha256=sha256, headers=extra))
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("User-Agent", self.user_agent)
        for name, value in extra.items():
            request.add_header(name, value)
        if length is not None:
            request.add_header("Content-Length", str(length))
        parts = urllib.parse.urlsplit(url)
        where = f"{method} {parts.scheme}://{parts.netloc}{parts.path}"
        handlers = [_NoRedirects()]
        if loopback(parts.hostname or ""):
            handlers.append(urllib.request.ProxyHandler({}))
        if self.log:
            self.log(where)
        try:
            return urllib.request.build_opener(*handlers).open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            raw = error.read(MAX_ANSWER) if error.fp is not None else b""
            if missing and error.code == 404:
                return None
            if error.code == 403:
                raise ShareError(f"{where} -> HTTP 403: the space refused this machine's key ({_code(raw)}); check "
                                 f"{self.space.where}'s key_id_secret and secret, and that the token may read and "
                                 f"write {self.space.bucket}", 403) from None
            raise ShareError(f"{where} -> HTTP {error.code}: {_code(raw)}", error.code) from None
        except (urllib.error.URLError, OSError) as error:
            raise ShareError(f"{where} failed: {getattr(error, 'reason', None) or error}") from None

    def call(self, method: str, key: str = "", **kwargs) -> tuple[int, dict, bytes] | None:
        """One signed request read whole (metadata only: at most MAX_ANSWER); None for a 404 when ``missing``."""
        response = self.open(method, key, **kwargs)
        if response is None:
            return None
        with response:
            body = response.read(MAX_ANSWER + 1)
            if len(body) > MAX_ANSWER:
                raise ShareError(f"{method} {key} answered with more than {MAX_ANSWER >> 20} MiB; refused")
            return response.status, {k.lower(): v for k, v in response.headers.items()}, body

    # -- what the bucket holds -------------------------------------------------------------------
    def head(self, key: str) -> Held | None:
        answer = self.call("HEAD", key, missing=True)
        if answer is None:
            return None
        _, head, _ = answer
        size = head.get("content-length", "")
        return Held(bytes=int(size) if str(size).isdigit() else None,
                    sha256=(head.get("x-amz-meta-sha256") or "").lower() or None,
                    etag=(head.get("etag") or "").strip('"') or None,
                    member=head.get("x-amz-meta-member") or None,
                    modified=head.get("last-modified") or None)

    def list(self, prefix: str, *, delimiter: bool, limit: int) -> tuple[list[dict], list[str], bool]:
        """Objects under ``prefix`` (and, with ``delimiter``, the folders one level down): at most ``limit`` objects;
        the bool says whether more were left."""
        files, folders, token = [], [], None
        while True:
            query = [("list-type", "2"), ("prefix", prefix), ("max-keys", str(min(1000, limit - len(files))))]
            if delimiter:
                query.append(("delimiter", "/"))
            if token:
                query.append(("continuation-token", token))
            _, _, body = self.call("GET", "", query=query)
            try:
                root = ElementTree.fromstring(body)
            except ElementTree.ParseError:
                raise ShareError(f"the listing of {prefix or '/'} is not XML: {excerpt(body)}") from None
            for item in root.iter(f"{S3_NS}Contents"):
                files.append({"key": item.findtext(f"{S3_NS}Key") or "",
                              "bytes": int(item.findtext(f"{S3_NS}Size") or 0),
                              "modified": item.findtext(f"{S3_NS}LastModified"),
                              "etag": (item.findtext(f"{S3_NS}ETag") or "").strip('"') or None})
            for item in root.iter(f"{S3_NS}CommonPrefixes"):
                folders.append(item.findtext(f"{S3_NS}Prefix") or "")
            truncated = (root.findtext(f"{S3_NS}IsTruncated") or "").lower() == "true"
            token = root.findtext(f"{S3_NS}NextContinuationToken")
            if not truncated or not token:
                return files, folders, False
            if len(files) >= limit:
                return files, folders, True

    # -- writing ---------------------------------------------------------------------------------
    def put(self, key: str, path, *, size: int, sha256: str, content_type: str, condition: dict,
            member: str | None) -> None:
        headers = {"Content-Type": content_type, "x-amz-meta-sha256": sha256, **condition}
        if member:
            headers["x-amz-meta-member"] = member
        with open(path, "rb") as handle:
            self.call("PUT", key, body=handle, length=size, sha256=sha256, headers=headers)

    def delete(self, key: str) -> None:
        self.call("DELETE", key)

    def link(self, key: str, expires: int, now: float | None = None) -> str:
        return presign("GET", self.url(key), key_id=self.key_id, secret=self.secret, region=self.space.region,
                       expires=expires, now=now)


def _code(raw: bytes) -> str:
    """An S3 error's code and message, else the answer's start."""
    try:
        root = ElementTree.fromstring(raw)
        code, message = root.findtext("Code"), root.findtext("Message")
        if code:
            return f"{code}{': ' + message if message else ''}"
    except ElementTree.ParseError:
        pass
    return excerpt(raw)
