"""Publishing channels: ``[modules.release.channels.<name>]``, one per destination, each with one secret::

    kind = "modrinth"                    # github, forgejo, modrinth, curseforge, maven, central, mirror or store
    base_url = "https://api.modrinth.com"   # the service's API; no default, so a channel always names where it goes
    project = "AbCdEf12"                 # github and forgejo owner/repo; modrinth project id; curseforge project id
                                         # (a number); maven, central and mirror group:artifact
    secret = "release_modrinth"          # the [secrets.<name>] holding the token (maven: user:password, or just
                                         # the password when username is set; central: the Portal user token as
                                         # username:password; mirror: the S3 secret access key)
    rules = "examplemod"                 # the [modules.release.rules.<name>] its files must pass (default: "default")
    page_url = "https://modrinth.com/mod/examplemod/version/{id}"  # receipts link here ({id}, {version}; forgejo {tag})

    [modules.release.channels.<name>.defaults]   # publish parameters a call leaves out
    release_type = "beta"
    game_versions = ["1.12.2"]
    loaders = ["forge"]

The defaults a kind takes are its publish parameters: github and forgejo ``release_type``, ``visibility``, ``name``,
``tag``, ``commit``; modrinth and curseforge ``release_type``, ``visibility``, ``name``, ``game_versions``, ``loaders``,
``dependencies``; maven, central and mirror none. Kind settings: github ``upload_url`` (default: base_url;
https://uploads.github.com for github.com); curseforge ``changelog_type`` (markdown, text or html), ``status_url``
and ``status_secret`` (the Core API and its key: the upload API lists no files, so without them release.status cannot
answer for the channel and a publish has no pre-check); maven ``username``, ``checksums`` (default md5, sha1, sha256,
sha512) and ``metadata`` (update maven-metadata.xml; default true).

forgejo (releases on a Forgejo or Gitea server, through its /api/v1): ``base_url`` is the server's root
(http://127.0.0.1:3000 for ours; a trailing /api/v1 is dropped), ``project`` the repository as owner/repo, and the
secret an access token with write:repository, sent as ``Authorization: token <token>`` to base_url only. A release is
made like a github one (tag, name, notes as its body, draft for visibility draft, prerelease for beta and alpha, the
tag made at ``commit`` or, with set=, at the line's commit), and each file is attached by a multipart upload in the
form field ``attachment``. Forgejo reports no digest for an attachment, so with ``readback`` (default true) every file
is downloaded again from <base_url>/attachments/<uuid> with the token and hashed: the receipt and release.status then
compare by SHA-256, not by size alone. The pre-check also refuses a version whose tag already exists at another
commit than the one given, since Forgejo would make the release on the existing tag.

central (Maven Central through the Publisher Portal, wb_release/central.py): ``base_url`` is the Portal
(https://central.sonatype.com); ``publishing_type`` USER_MANAGED (the default: the deployment stops at VALIDATED and a
person presses Publish in the Portal) or AUTOMATIC; ``javadoc`` "built" (the default: the files must hold
<artifact>-<version>-javadoc.jar) or "placeholder" (Workbench writes a javadoc JAR holding only a README);
``checksums`` (md5 and sha1 always; default all four); ``signing = { key = "<fingerprint>", secret = "<passphrase
secret>", keyring = "<secret holding the armored secret key>" }`` (without keyring, gpg's own home is used);
``pom = { name, description, url, developers = [{ id, name, email, url, organization, organization_url }], scm = {
url, connection, developer_connection } }``, the POM's metadata (its licence comes from the rules' ``licence``);
``poll_interval`` and ``poll_timeout`` (default 10s and 40m).

mirror (a Maven repository in an S3-compatible bucket such as Cloudflare R2, wb_release/mirror.py): ``base_url`` is
the account's S3 API endpoint (for R2 it names the account id); ``bucket``; ``public_url``, the bucket's public base
URL, which every upload is read back from; ``group``, the only group the channel publishes (and its subgroups);
``key_id_secret``, the secret holding the access key id (``secret`` holds the secret access key); ``region``
(default auto); ``checksums`` (default all four). maven-metadata.xml is always merged with what the bucket holds.

store (a copy of the Store's files in such a bucket, by SHA-256, wb_release/mirror.py): ``project`` is the key prefix
(such as store), and each file goes to ``<project>/files/<sha256>/<name>``, the layout the Set's build logic reads a
file from when a build has no Store. ``base_url``, ``bucket``, ``public_url``, ``key_id_secret`` and ``region`` are
the mirror's. The publication rules do not apply: it copies exactly the bytes it is given (a set's, with set=), and the
version only labels the receipt.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import time
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from wb_core import types
from wb_core.module import EnvironmentProblem, ParamError

from . import rules as rulebook
from .transport import ChannelError, Form, Http, basic, checked_url, excerpt

SOURCE_COMMIT = re.compile(r"^Source-Commit: ([0-9a-f]{40})$", re.MULTILINE)  # a snapshot's trailer
KINDS = ("github", "forgejo", "modrinth", "curseforge", "maven", "central", "mirror", "store")
MAVEN_LAYOUT = ("maven", "central", "mirror")  # the kinds that publish one group:artifact:version folder
RELEASE_TYPES = ("release", "beta", "alpha")
VISIBILITY = {"github": ("public", "draft"), "forgejo": ("public", "draft"),
              "modrinth": ("public", "unlisted", "draft"), "curseforge": ("public",), "maven": ("public",),
              "central": ("public",), "mirror": ("public",), "store": ("public",)}
SETTINGS = {  # the publish parameters a kind takes; a channel's defaults may set the same
    "github": ("release_type", "visibility", "name", "tag", "commit"),
    "forgejo": ("release_type", "visibility", "name", "tag", "commit"),
    "modrinth": ("release_type", "visibility", "name", "game_versions", "loaders", "dependencies"),
    "curseforge": ("release_type", "visibility", "name", "game_versions", "loaders", "dependencies"),
    "maven": (),
    "central": (),
    "mirror": (),
    "store": (),
}
SETTING_FIELDS = {
    "release_type": {"type": "enum", "values": list(RELEASE_TYPES), "optional": True},
    "visibility": {"type": "enum", "values": ["public", "unlisted", "draft"], "optional": True},
    "name": {"type": "string", "optional": True},
    "tag": {"type": "string", "optional": True},
    "commit": {"type": "string", "optional": True},
    "game_versions": {"type": "list", "items": "string", "optional": True},
    "loaders": {"type": "list", "items": "string", "optional": True},
    "dependencies": {"type": "list", "items": "string", "optional": True},
}
BUILTIN = {"release_type": "release", "visibility": "public", "name": "{version}", "tag": "{version}", "commit": None,
           "game_versions": [], "loaders": [], "dependencies": []}
RELATIONS = {"modrinth": ("required", "optional", "embedded", "incompatible"),
             "curseforge": ("required", "optional", "embedded", "incompatible", "tool")}
CURSEFORGE_RELATIONS = {"required": "requiredDependency", "optional": "optionalDependency",
                        "embedded": "embeddedLibrary", "incompatible": "incompatible", "tool": "tool"}
CURSEFORGE_TYPES = {1: "release", 2: "beta", 3: "alpha"}
MODRINTH_STATUS = {"public": "listed", "unlisted": "unlisted", "draft": "draft"}
CHECKSUMS = ("md5", "sha1", "sha256", "sha512")
PUBLISHING_TYPES = ("USER_MANAGED", "AUTOMATIC")
FINGERPRINT = re.compile(r"^(?:[0-9A-F]{40}|[0-9A-F]{64})$")
BUCKET = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
GROUP = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
COORDINATES = (re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$"), "group:artifact")
PROJECT = {
    "github": (re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"), "owner/repo"),
    "forgejo": (re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"), "owner/repo"),
    "modrinth": (re.compile(r"^[A-Za-z0-9_.-]{1,64}$"), "a project id or slug"),
    "curseforge": (re.compile(r"^[0-9]{1,12}$"), "a numeric project id"),
    "maven": COORDINATES,
    "central": COORDINATES,
    "mirror": COORDINATES,
    "store": (re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}(?:/[a-z0-9][a-z0-9_-]{0,63})*$"), "a key prefix such as store"),
}
_TEXT = {"type": "string"}
_MAYBE = {"type": "string", "optional": True}
COMMON = {
    "kind": {"type": "enum", "values": list(KINDS)},
    "base_url": {"type": "string"},
    "project": {"type": "string"},
    "secret": {"type": "string", "optional": True},
    "rules": {"type": "string", "optional": True},
    "page_url": {"type": "string", "optional": True},
    "defaults": {"type": "object", "default": {}},
}
KIND_FIELDS = {
    "github": {"upload_url": {"type": "string", "optional": True}},
    "forgejo": {"readback": {"type": "bool", "default": True}},
    "modrinth": {},
    "curseforge": {"changelog_type": {"type": "enum", "values": ["markdown", "text", "html"], "default": "markdown"},
                   "status_url": {"type": "string", "optional": True},
                   "status_secret": {"type": "string", "optional": True}},
    "maven": {"username": {"type": "string", "optional": True},
              "checksums": {"type": "list", "items": {"type": "enum", "values": list(CHECKSUMS)},
                            "default": list(CHECKSUMS)},
              "metadata": {"type": "bool", "default": True}},
    "central": {"publishing_type": {"type": "enum", "values": list(PUBLISHING_TYPES), "default": "USER_MANAGED"},
                "javadoc": {"type": "enum", "values": ["built", "placeholder"], "default": "built"},
                "checksums": {"type": "list", "items": {"type": "enum", "values": list(CHECKSUMS)},
                              "default": list(CHECKSUMS)},
                "signing": {"type": "object", "fields": {"key": _TEXT, "secret": _TEXT, "keyring": _MAYBE}},
                "pom": {"type": "object", "fields": {
                    "name": _TEXT, "description": _TEXT, "url": _TEXT,
                    "developers": {"type": "list", "items": {"type": "object", "fields": {
                        "id": _MAYBE, "name": _TEXT, "email": _MAYBE, "url": _MAYBE, "organization": _MAYBE,
                        "organization_url": _MAYBE}}},
                    "scm": {"type": "object", "fields": {"url": _TEXT, "connection": _TEXT,
                                                         "developer_connection": _TEXT}}}},
                "poll_interval": {"type": "duration", "default": "10s", "min": "10ms", "max": "10m"},
                "poll_timeout": {"type": "duration", "default": "40m", "min": "1s", "max": "100m"}},
    "mirror": {"bucket": _TEXT, "public_url": _TEXT, "group": _TEXT, "key_id_secret": _TEXT,
               "region": {"type": "string", "default": "auto", "pattern": r"^[a-z0-9-]{1,32}$"},
               "checksums": {"type": "list", "items": {"type": "enum", "values": list(CHECKSUMS)},
                             "default": list(CHECKSUMS)}},
    "store": {"bucket": _TEXT, "public_url": _TEXT, "key_id_secret": _TEXT,
              "region": {"type": "string", "default": "auto", "pattern": r"^[a-z0-9-]{1,32}$"}},
}
SECOND_SECRET = {"curseforge": "status_secret", "mirror": "key_id_secret", "store": "key_id_secret"}  # a kind's other secret, by its setting
REF = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+/-]{0,99}$")       # a tag or commit
PROJECT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")  # a project a relation names


@dataclass
class Channel:
    name: str
    kind: str
    base_url: str
    project: str
    secret: str | None
    rules: str | None
    page_url: str | None
    defaults: dict
    settings: dict  # the kind's own keys

    @property
    def where(self) -> str:
        return f"modules.release.channels.{self.name}"

    def page(self, **values) -> str | None:
        if not self.page_url:
            return None
        try:
            return self.page_url.format_map(values)
        except (KeyError, IndexError, ValueError, AttributeError):
            return None


def load(config: dict, name: str) -> Channel:
    channels = config.get("channels") or {}
    if not isinstance(channels, dict) or name not in channels:
        have = ", ".join(sorted(channels)) if isinstance(channels, dict) else ""
        raise ParamError(f"no channel {name!r} in [modules.release.channels] (have: {have or 'none'})")
    where = f"modules.release.channels.{name}"
    raw = channels[name]
    if not isinstance(raw, dict):
        raise EnvironmentProblem(f"{where} must be a table")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise EnvironmentProblem(f"{where}.kind must be one of {', '.join(KINDS)}, not {kind!r}")
    try:
        values = types.validate({**COMMON, **KIND_FIELDS[kind]}, raw, where="keys")
    except types.ValueError_ as error:
        raise EnvironmentProblem(f"{where}.{error.field}: {error.detail}") from None
    pattern, shape = PROJECT[kind]
    if not pattern.match(values["project"]):
        raise EnvironmentProblem(f"{where}.project = {values['project']!r} is not {shape}")
    try:
        values["base_url"] = checked_url(values["base_url"], f"{where}.base_url")
        for key in ("upload_url", "status_url", "public_url"):
            if values.get(key):
                values[key] = checked_url(values[key], f"{where}.{key}")
    except ValueError as error:
        raise EnvironmentProblem(str(error)) from None
    if kind == "forgejo":  # the server's root: the API is under it, at /api/v1, and attachments at /attachments
        values["base_url"] = values["base_url"].removesuffix("/api/v1")
    if kind == "github" and not values.get("upload_url"):
        values["upload_url"] = upload_base(values["base_url"])  # so the plan names the host the files go to
    if kind == "central":
        _central_settings(values, where)
    elif kind == "mirror":
        _mirror_settings(values, where)
    elif kind == "store" and not BUCKET.match(values["bucket"]):
        raise EnvironmentProblem(f"{where}.bucket = {values['bucket']!r} is not a bucket name")
    if values.get("page_url") and not values["page_url"].startswith(("https://", "http://")):
        raise EnvironmentProblem(f"{where}.page_url must be an http(s) URL template")
    defaults = values["defaults"]
    unknown = sorted(set(defaults) - set(SETTINGS[kind]))
    if unknown:
        raise EnvironmentProblem(f"{where}.defaults: a {kind} channel takes no {', '.join(unknown)} "
                                 f"(it takes: {', '.join(SETTINGS[kind]) or 'none'})")
    try:
        defaults = types.validate(SETTING_FIELDS, defaults, where="keys")
    except types.ValueError_ as error:
        raise EnvironmentProblem(f"{where}.defaults.{error.field}: {error.detail}") from None
    own = {k: values[k] for k in KIND_FIELDS[kind] if k in values}
    return Channel(name=name, kind=kind, base_url=values["base_url"], project=values["project"],
                   secret=values.get("secret"), rules=values.get("rules"), page_url=values.get("page_url"),
                   defaults=defaults, settings=own)


def _central_settings(values: dict, where: str):
    signing = values["signing"]
    signing["key"] = re.sub(r"\s+", "", signing["key"]).upper().removeprefix("0X")
    if not FINGERPRINT.match(signing["key"]):
        raise EnvironmentProblem(f"{where}.signing.key must be the signing key's full fingerprint (40 or 64 hex "
                                 "digits), not a short id or a name")
    if not {"md5", "sha1"} <= set(values["checksums"]):
        raise EnvironmentProblem(f"{where}.checksums must hold md5 and sha1: Central needs both for every file")
    pom = values["pom"]
    if not pom["developers"]:
        raise EnvironmentProblem(f"{where}.pom.developers is empty: Central needs at least one developer")
    links = [("pom.url", pom["url"]), ("pom.scm.url", pom["scm"]["url"])]
    links += [(f"pom.developers[{i}].{key}", d[key]) for i, d in enumerate(pom["developers"])
              for key in ("url", "organization_url") if d.get(key)]
    for key, value in links:
        if not value.startswith(("https://", "http://")):
            raise EnvironmentProblem(f"{where}.{key} = {value!r} is not an http(s) URL")
    for key in ("connection", "developer_connection"):
        if not pom["scm"][key].startswith("scm:"):
            raise EnvironmentProblem(f"{where}.pom.scm.{key} = {pom['scm'][key]!r} is not an SCM URL (scm:git:...)")


def _mirror_settings(values: dict, where: str):
    if not BUCKET.match(values["bucket"]):
        raise EnvironmentProblem(f"{where}.bucket = {values['bucket']!r} is not a bucket name")
    if not GROUP.match(values["group"]):
        raise EnvironmentProblem(f"{where}.group = {values['group']!r} is not a Maven group")
    group = values["project"].split(":", 1)[0]
    if group != values["group"] and not group.startswith(values["group"] + "."):
        raise EnvironmentProblem(f"{where}.project is in group {group}, and the channel publishes only "
                                 f"{values['group']} (and its subgroups)")


def resolve(channel: Channel, given: dict, version: str, *, strict: bool = True) -> dict:
    """The settings of one publish: each parameter given, else the channel's default, else the built-in one."""
    wrong = sorted(k for k, v in given.items() if v is not None and k not in SETTINGS[channel.kind])
    if wrong:
        raise ParamError(f"a {channel.kind} channel takes no {', '.join(wrong)} "
                         f"(it takes: {', '.join(SETTINGS[channel.kind]) or 'none of these'})")
    out = {}
    for key in SETTINGS[channel.kind]:
        value = given.get(key)
        if value is None:
            value = channel.defaults.get(key)
        if value is None:
            value = BUILTIN[key]
        out[key] = list(value) if isinstance(value, list) else value
    if out.get("visibility", "public") not in VISIBILITY[channel.kind]:
        raise ParamError(f"a {channel.kind} channel publishes {' or '.join(VISIBILITY[channel.kind])}, "
                         f"not {out['visibility']}")
    for key in ("name", "tag"):
        if key in out:
            out[key] = _render(out[key], key, version, out.get("release_type"))
    for key in ("tag", "commit"):
        if out.get(key) and not REF.match(out[key]):
            raise ParamError(f"{key} {out[key]!r} is not a git ref (letters, digits and . _ + / -)")
    if strict and channel.kind == "modrinth" and not (out["game_versions"] and out["loaders"]):
        raise ParamError(f"a modrinth channel needs game_versions and loaders (give them, or set them in "
                         f"{channel.where}.defaults)")
    if strict and channel.kind == "curseforge" and not out["game_versions"]:
        raise ParamError(f"a curseforge channel needs game_versions (give them, or set them in "
                         f"{channel.where}.defaults)")
    if "dependencies" in out:
        out["dependencies"] = [_relation(channel.kind, value) for value in out["dependencies"]]
    if channel.kind in MAVEN_LAYOUT:
        out["visibility"] = "public"
    return out


def _render(template: str, key: str, version: str, release_type: str | None) -> str:
    try:
        return template.format_map({"version": version, "release_type": release_type or ""})
    except (KeyError, IndexError, ValueError, AttributeError):
        raise ParamError(f"{key} {template!r} cannot be filled in: it may use {{version}} and {{release_type}}") \
            from None


def _relation(kind: str, value) -> dict:
    relation, sep, project = str(value).partition(":")
    if not sep or relation not in RELATIONS[kind] or not PROJECT_REF.match(project):
        raise ParamError(f"dependency {value!r} is not type:project, with type one of {', '.join(RELATIONS[kind])}")
    return {"type": relation, "project": project}


def precheck(channel: Channel) -> str:
    """What a publish asks the channel before it uploads anything, for the plan."""
    if channel.kind == "github":
        return "a release with the tag"
    if channel.kind == "forgejo":
        return "a release with the tag, and the commit the tag is at when it exists"
    if channel.kind == "modrinth":
        return "versions with this number and a loader in common"
    if channel.kind == "maven":
        return "the files at this version"
    if channel.kind == "central":
        return "whether Central has published this version"
    if channel.kind == "mirror":
        return "every path of this version in the bucket: the same bytes are kept, other bytes refused"
    if channel.kind == "store":
        return "every file at its SHA-256 in the bucket: one already there is kept, other bytes refused"
    return ("files of the same name, on the Core API" if channel.settings.get("status_url")
            else "none: the upload API lists no files (set status_url and status_secret)")


def maven_names(channel: Channel, version: str, sources: list, *, need_pom: bool = True) -> list[str]:
    """Names the files as the Maven layout does (a POM and a Gradle module file by role); returns the problems."""
    group, artifact = channel.project.split(":", 1)
    prefix = f"{artifact}-{version}"
    problems = []
    for source in sources:
        local = source.local_name
        if local == "pom-default.xml" or local.endswith(".pom"):
            source.name = f"{prefix}.pom"
        elif local == "module.json" or local.endswith(".module"):
            source.name = f"{prefix}.module"
        elif local.startswith((prefix + "-", prefix + ".")):
            source.name = local
        else:
            problems.append(f"{local} has no place in the Maven layout of {channel.project}:{version}: name it "
                            f"{prefix}[-classifier].ext")
    names = [s.name for s in sources]
    problems += [f"{name} would be published twice" for name in dict.fromkeys(n for n in names if names.count(n) > 1)]
    poms = [s for s in sources if s.name == f"{prefix}.pom"]
    if need_pom and not poms:
        problems.append(f"a Maven publication needs its POM among the files ({prefix}.pom or pom-default.xml)")
    for source in poms:
        try:
            pom = rulebook.read_pom(Path(source.path).read_bytes())
        except (ElementTree.ParseError, ValueError, OSError) as error:
            problems.append(f"{source.local_name} is not a readable POM: {error}")
            continue
        declared = f"{pom['group']}:{pom['artifact']}:{pom['version']}"
        if declared != f"{group}:{artifact}:{version}":
            problems.append(f"{source.local_name} is the POM of {declared}, not of {group}:{artifact}:{version}")
    for source in (s for s in sources if s.name == f"{prefix}.module"):
        try:
            module = rulebook.read_module(Path(source.path).read_bytes())
        except (ValueError, UnicodeDecodeError, OSError):
            continue  # the rules report an unreadable module file
        declared = f"{module['group']}:{module['module']}:{module['version']}"
        if declared != f"{group}:{artifact}:{version}":
            problems.append(f"{source.local_name} is the module file of {declared}, not of "
                            f"{group}:{artifact}:{version}")
    return problems


def content_type(name: str) -> str:
    lower = name.lower()
    if lower.endswith(".jar"):
        return "application/java-archive"
    if lower.endswith((".pom", ".xml")):
        return "application/xml"
    if lower.endswith((".module", ".json")):
        return "application/json"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


# ---------------------------------------------------------------------------------------------
# what a channel holds, and what a publish leaves behind

@dataclass
class Holdings:
    exists: bool = False
    release: dict | None = None
    files: list = field(default_factory=list)       # name, bytes, sha256 / sha512 / sha1 when told, id, url
    conflicts: list = field(default_factory=list)   # what a publish of this version would collide with

    def as_dict(self) -> dict:
        return asdict(self)


def compare(source, remote: dict | None, *, listed: bool = True) -> tuple[bool | None, str | None]:
    """Whether what a channel reports for a file is the file: by every digest it reports, else by size.
    (None, None) when it reports nothing to compare."""
    if not listed:
        return False, "absent"
    remote = {k: v for k, v in (remote or {}).items() if v not in (None, "")}
    checks = [(algo, str(remote[algo]).lower() == getattr(source, algo)) for algo in ("sha256", "sha512", "sha1")
              if algo in remote]
    if str(remote.get("bytes", "")).isdigit():
        checks.append(("size", int(remote["bytes"]) == source.bytes))
    if not checks:
        return None, None
    return all(ok for _, ok in checks), checks[0][0]


@dataclass
class Receipt:
    channel: str
    kind: str
    endpoint: str
    project: str
    version: str
    job: str
    quote: str | None
    plan_sha256: str | None
    started: str = field(default_factory=lambda: _now())
    finished: str | None = None
    complete: bool = False
    error: str | None = None
    release: dict = field(default_factory=dict)
    files: list = field(default_factory=list)
    notes_sha256: str | None = None

    def add(self, source, *, id=None, url=None, remote: dict | None = None, listed: bool = True):
        entry = {"name": source.name, "sha256": source.sha256, "bytes": source.bytes, "id": id, "url": url}
        entry["verified"], entry["verified_by"] = compare(source, remote, listed=listed)
        if remote:
            entry["remote"] = {k: v for k, v in remote.items() if v not in (None, "")}
        self.files.append(entry)

    def as_dict(self) -> dict:
        return {"schema": "wb/release-receipt/v1", **asdict(self)}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def client(channel: Channel, http: Http, token: str | None, status_token: str | None = None):
    """The kind's client; ``status_token`` is the kind's other secret (SECOND_SECRET), when it has one."""
    from .central import Central
    from .mirror import Mirror, StoreMirror
    kinds = {"github": GitHub, "forgejo": Forgejo, "modrinth": Modrinth, "curseforge": CurseForge, "maven": Maven,
             "central": Central, "mirror": Mirror, "store": StoreMirror}
    return kinds[channel.kind](channel, http, token, status_token)


class _Client:
    def __init__(self, channel: Channel, http: Http, token: str | None, status_token: str | None):
        self.channel, self.http, self.token, self.status_token = channel, http, token, status_token
        self.api = channel.base_url


# ---------------------------------------------------------------------------------------------
# GitHub releases

def upload_base(api: str) -> str:
    """Where a github channel without upload_url sends its files: github.com's API takes no uploads (its asset route
    answers 404) and names https://uploads.github.com in each release's upload_url; any other server takes them at
    its API, as GitHub Enterprise Server does."""
    return "https://uploads.github.com" if urllib.parse.urlsplit(api).hostname == "api.github.com" else api


class GitHub(_Client):
    def __init__(self, *args):
        super().__init__(*args)
        self.owner, self.repo = self.channel.project.split("/", 1)
        self.uploads = self.channel.settings.get("upload_url") or upload_base(self.api)
        self.releases = f"{self.api}/repos/{self.owner}/{self.repo}/releases"

    def _headers(self) -> dict:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _release(self, tag: str) -> dict | None:
        """The release with the tag, drafts included (which the tag lookup does not find)."""
        for page in range(1, 11):
            listed = self.http.json("GET", f"{self.releases}?per_page=100&page={page}", headers=self._headers())
            if not isinstance(listed, list):
                raise ChannelError(f"GitHub answered the release list of {self.channel.project} with "
                                   f"{type(listed).__name__}")
            for release in listed:
                if isinstance(release, dict) and release.get("tag_name") == tag:
                    return release
            if len(listed) < 100:
                return None
        return None

    @staticmethod
    def _asset(asset: dict) -> dict:
        out = {"name": asset.get("name"), "bytes": asset.get("size"), "id": asset.get("id"),
               "url": asset.get("browser_download_url")}
        digest = str(asset.get("digest") or "")
        if digest.startswith("sha256:"):
            out["sha256"] = digest.split(":", 1)[1].lower()
        return out

    def holdings(self, version: str, settings: dict, names: list[str]) -> Holdings:
        tag = settings["tag"]
        release = self._release(tag)
        if release is None:
            return Holdings(exists=False, release={"tag": tag})
        info = {"id": release.get("id"), "url": release.get("html_url"), "tag": tag, "name": release.get("name"),
                "draft": bool(release.get("draft")), "prerelease": bool(release.get("prerelease"))}
        files = [self._asset(a) for a in release.get("assets") or [] if isinstance(a, dict)]
        conflict = (f"{self.channel.name} already has a {'draft ' if info['draft'] else ''}release tagged {tag} "
                    f"(id {info['id']}{', ' + info['url'] if info['url'] else ''}) with {len(files)} file(s); "
                    "nothing was uploaded")
        return Holdings(exists=True, release=info, files=files, conflicts=[conflict])

    def _target(self, plan: dict) -> str:
        """The commit on GitHub the release's tag is made at. A line's branch that holds snapshots (its tip names
        the commit it was made from) has none of the line's own commits, so the target is the snapshot of the
        plan's commit, found in the branch as GitHub lists it; without one the release is refused."""
        commit = str(plan.get("commit") or "")
        branch = str((plan.get("set") or {}).get("branch") or "")
        if not commit or not branch:
            return commit
        for page in range(1, 11):
            url = (f"{self.api}/repos/{self.owner}/{self.repo}/commits?sha={urllib.parse.quote(branch, safe='')}"
                   f"&per_page=100&page={page}")
            listed = self.http.json("GET", url, headers=self._headers())
            if not isinstance(listed, list) or not all(isinstance(entry, dict) for entry in listed):
                raise ChannelError(f"GitHub did not list the commits of {self.channel.project}'s {branch}, so the "
                                   "commit to release at is not known; nothing was uploaded")
            for index, entry in enumerate(listed):
                named = SOURCE_COMMIT.search(str((entry.get("commit") or {}).get("message") or ""))
                if page == 1 and index == 0 and not named:
                    return commit
                if commit in (entry.get("sha"), named and named.group(1)):
                    return str(entry["sha"])
            if len(listed) < 100:
                break
        raise ChannelError(f"{self.channel.name} holds snapshots, and none of {commit[:12]} is on {branch}: wb mirror "
                           "carries it; a line that moved on before it was carried cannot be released there; nothing "
                           "was uploaded")

    def publish(self, ctx, plan: dict, sources: list, notes: str, receipt: Receipt):
        payload = {"tag_name": plan["tag"], "name": plan["name"], "body": notes,
                   "draft": plan["visibility"] == "draft", "prerelease": plan["release_type"] != "release"}
        if target := self._target(plan):
            payload["target_commitish"] = target
        ctx.progress("release", msg=f"creating the release tagged {plan['tag']}")
        created = self.http.json("POST", self.releases, headers=self._headers(), payload=payload)
        if not isinstance(created, dict) or created.get("id") is None:
            raise ChannelError(f"GitHub created no release: {created!r}"[:300])
        receipt.release = {"id": created["id"], "url": created.get("html_url"), "tag": plan["tag"],
                           "draft": payload["draft"], "prerelease": payload["prerelease"]}
        for index, source in enumerate(sources):
            ctx.check_cancel()
            ctx.progress("upload", index / len(sources), f"{source.name} ({source.bytes} bytes)")
            url = (f"{self.uploads}/repos/{self.owner}/{self.repo}/releases/{created['id']}/assets"
                   f"?name={urllib.parse.quote(source.name)}")
            asset = self.http.upload("POST", url, source.path, headers=self._headers(),
                                     content_type=content_type(source.name)).json()
            remote = self._asset(asset if isinstance(asset, dict) else {})
            receipt.add(source, id=remote.pop("id"), url=remote.pop("url"),
                        remote={k: v for k, v in remote.items() if k != "name"})


# ---------------------------------------------------------------------------------------------
# Forgejo (and Gitea) releases

FORGEJO_PAGE = 50   # Forgejo's default most items a page; a server set lower still pages right, by X-Total-Count
FORGEJO_PAGES = 40  # releases looked through for a tag before the pre-check gives up rather than guess
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HEX = re.compile(r"^[0-9a-f]{7,64}$")


def forgejo_releases(channel: Channel) -> str:
    """The release list of a forgejo channel's repository, where a release is created and its files go."""
    owner, repo = (urllib.parse.quote(part, safe="") for part in channel.project.split("/", 1))
    return f"{channel.base_url}/api/v1/repos/{owner}/{repo}/releases"


class Forgejo(_Client):
    """A release on a Forgejo server: created by the API, each file attached in a multipart form, read back by its
    attachment uuid. Every request goes to base_url; the server's own links (html_url, browser_download_url) name
    its ROOT_URL, which may be another host, so they are recorded but never sent the token."""

    def __init__(self, *args):
        super().__init__(*args)
        self.releases = forgejo_releases(self.channel)
        self.repo_api = self.releases.removesuffix("/releases")
        self.readback = bool(self.channel.settings.get("readback", True))

    def _headers(self) -> dict:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"token {self.token}"
        return headers

    def _release(self, tag: str) -> dict | None:
        """The release with the tag, drafts included (the list shows them to a token that may write)."""
        seen = 0
        for page in range(1, FORGEJO_PAGES + 1):
            answer = self.http.request("GET", f"{self.releases}?limit={FORGEJO_PAGE}&page={page}",
                                       headers=self._headers(), missing=True)
            if answer.status == 404:
                raise ChannelError(f"Forgejo lists no releases of {self.channel.project}: no such repository, its "
                                   "releases are turned off in its settings, or the token cannot see it", 404)
            listed = answer.json()
            if not isinstance(listed, list):
                raise ChannelError(f"Forgejo answered the release list of {self.channel.project} with "
                                   f"{type(listed).__name__}")
            for release in listed:
                if isinstance(release, dict) and release.get("tag_name") == tag:
                    return release
            seen += len(listed)
            total = str({k.lower(): v for k, v in answer.headers.items()}.get("x-total-count") or "")
            if not listed or (total.isdigit() and seen >= int(total)):
                return None
        raise ChannelError(f"{self.channel.project} has more than {seen} releases, and none of them is tagged {tag}; "
                           "the pre-check stopped rather than guess")

    def _tag_commit(self, tag: str) -> str | None:
        """The commit the tag is at, when the repository has the tag."""
        held = self.http.json("GET", f"{self.repo_api}/tags/{urllib.parse.quote(tag, safe='')}",
                              headers=self._headers(), missing=True)
        if held is None:
            return None
        sha = (held.get("commit") or {}).get("sha") if isinstance(held, dict) else None
        if not isinstance(sha, str) or not sha:
            raise ChannelError(f"Forgejo answered the tag {tag} without its commit: {held!r}"[:300])
        return sha.lower()

    @staticmethod
    def _asset(asset: dict) -> dict:
        return {"name": asset.get("name"), "bytes": asset.get("size"), "id": asset.get("id"),
                "url": asset.get("browser_download_url"), "uuid": asset.get("uuid")}

    def _read_back(self, asset: dict) -> dict:
        """The attachment's bytes as the server serves them, by its uuid at base_url: their SHA-256 and size."""
        uuid = str(asset.get("uuid") or "")
        if not UUID.match(uuid):
            raise ChannelError(f"Forgejo named the attachment {asset.get('name')} without a uuid to read it back by")
        answer = self.http.request("GET", f"{self.api}/attachments/{uuid}",
                                   headers={k: v for k, v in self._headers().items() if k != "Accept"})
        return {"sha256": hashlib.sha256(answer.body).hexdigest(), "bytes": len(answer.body)}

    @staticmethod
    def _other_commit(given: str | None, held: str | None) -> bool:
        """Whether a tag held at ``held`` is at another commit than the commit id ``given`` (a branch is no id)."""
        given = (given or "").lower()
        return bool(held and HEX.match(given) and not held.startswith(given))

    def holdings(self, version: str, settings: dict, names: list[str]) -> Holdings:
        tag = settings["tag"]
        release = self._release(tag)
        held_at = self._tag_commit(tag)
        commit = settings.get("commit")
        if release is None:
            info = {"tag": tag, "tag_commit": held_at}
            conflicts = []
            if self._other_commit(commit, held_at):
                conflicts.append(f"{self.channel.name} has the tag {tag} at {held_at[:12]}, not at {commit[:12]}: "
                                 "a release would be made on the existing tag; nothing was uploaded")
            return Holdings(exists=False, release=info, conflicts=conflicts)
        info = {"id": release.get("id"), "url": release.get("html_url"), "tag": tag, "name": release.get("name"),
                "draft": bool(release.get("draft")), "prerelease": bool(release.get("prerelease")),
                "commit": release.get("target_commitish"), "tag_commit": held_at}
        files = []
        wanted = set(names)
        for asset in release.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            entry = self._asset(asset)
            if self.readback and entry["name"] in wanted:  # Forgejo keeps no digest: the bytes are what to compare
                entry.update(self._read_back(asset))
            files.append(entry)
        conflict = (f"{self.channel.name} already has a {'draft ' if info['draft'] else ''}release tagged {tag} "
                    f"(id {info['id']}{', ' + info['url'] if info['url'] else ''}) with {len(files)} file(s); "
                    "nothing was uploaded")
        return Holdings(exists=True, release=info, files=files, conflicts=[conflict])

    def publish(self, ctx, plan: dict, sources: list, notes: str, receipt: Receipt):
        payload = {"tag_name": plan["tag"], "name": plan["name"], "body": notes,
                   "draft": plan["visibility"] == "draft", "prerelease": plan["release_type"] != "release"}
        if plan.get("commit"):
            payload["target_commitish"] = plan["commit"]
        ctx.progress("release", msg=f"creating the release tagged {plan['tag']}")
        created = self.http.json("POST", self.releases, headers=self._headers(), payload=payload)
        if not isinstance(created, dict) or created.get("id") is None:
            raise ChannelError(f"Forgejo created no release: {created!r}"[:300])
        release_id = created["id"]
        receipt.release = {"id": release_id,
                           "url": self.channel.page(id=release_id, version=plan["version"], tag=plan["tag"])
                           or created.get("html_url"),
                           "tag": plan["tag"], "draft": payload["draft"], "prerelease": payload["prerelease"],
                           "commit": created.get("target_commitish")}
        mismatched = []
        for index, source in enumerate(sources):
            ctx.check_cancel()
            ctx.progress("upload", index / len(sources), f"{source.name} ({source.bytes} bytes)")
            form = Form()
            form.file("attachment", source.name, source.path, content_type(source.name))
            url = f"{self.releases}/{release_id}/assets?name={urllib.parse.quote(source.name)}"
            asset = self.http.form("POST", url, form, headers=self._headers()).json()
            asset = asset if isinstance(asset, dict) else {}
            remote = self._asset(asset)
            if remote["name"] not in (None, source.name):
                mismatched.append(f"{source.name} was attached as {remote['name']}")
            if self.readback:
                try:
                    remote.update(self._read_back(asset))
                except ChannelError as error:
                    mismatched.append(f"{source.name} could not be read back: {error}")
            receipt.add(source, id=remote.pop("id"), url=remote.pop("url"),
                        remote={k: v for k, v in remote.items() if k != "name"})
        if not payload["draft"]:  # a draft makes no tag until it is published
            held_at = self._tag_commit(plan["tag"])
            receipt.release["tag_commit"] = held_at
            if held_at is None:
                mismatched.append(f"the tag {plan['tag']} is not in the repository")
            elif self._other_commit(plan.get("commit"), held_at):
                mismatched.append(f"the tag {plan['tag']} is at {held_at[:12]}, not at {plan['commit'][:12]}")
        if mismatched:
            receipt.release["mismatched"] = mismatched


# ---------------------------------------------------------------------------------------------
# Modrinth

class Modrinth(_Client):
    def _headers(self) -> dict:
        return {"Authorization": self.token} if self.token else {}

    def _versions(self) -> list:
        project = urllib.parse.quote(self.channel.project)
        listed = self.http.json("GET", f"{self.api}/v2/project/{project}/version?include_changelog=false",
                                headers=self._headers(), missing=True)
        if listed is None:
            raise ChannelError(f"modrinth has no project {self.channel.project} (or the token cannot see it)", 404)
        if not isinstance(listed, list):
            raise ChannelError(f"modrinth answered the version list with {type(listed).__name__}")
        return [v for v in listed if isinstance(v, dict)]

    def holdings(self, version: str, settings: dict, names: list[str]) -> Holdings:
        found = [v for v in self._versions() if v.get("version_number") == version]
        loaders = set(settings.get("loaders") or [])
        files, conflicts = [], []
        for item in found:
            for f in item.get("files") or []:
                hashes = f.get("hashes") or {}
                files.append({"name": f.get("filename"), "bytes": f.get("size"), "sha512": hashes.get("sha512"),
                              "sha1": hashes.get("sha1"), "id": item.get("id"), "url": f.get("url")})
            if not loaders or loaders & set(item.get("loaders") or []):
                conflicts.append(f"{self.channel.name} already has version {version} ({item.get('id')}, "
                                 f"{', '.join(item.get('loaders') or []) or 'no loaders'}); nothing was uploaded")
        release = {"versions": [{k: item.get(k) for k in ("id", "name", "version_type", "status", "loaders",
                                                          "game_versions")} for item in found]}
        return Holdings(exists=bool(found), release=release, files=files, conflicts=conflicts)

    def publish(self, ctx, plan: dict, sources: list, notes: str, receipt: Receipt):
        primary = next(i for i, f in enumerate(plan["files"]) if f["primary"])
        data = {"name": plan["name"], "version_number": plan["version"], "changelog": notes,
                "dependencies": [{"project_id": d["project"], "dependency_type": d["type"]}
                                 for d in plan["dependencies"]],
                "game_versions": plan["game_versions"], "version_type": plan["release_type"],
                "loaders": plan["loaders"], "featured": False, "status": MODRINTH_STATUS[plan["visibility"]],
                "project_id": self.channel.project, "file_parts": [f"file{i}" for i in range(len(sources))],
                "primary_file": f"file{primary}"}
        form = Form()
        form.field("data", _json(data))
        for index, source in enumerate(sources):
            form.file(f"file{index}", source.name, source.path, content_type(source.name))
        ctx.progress("upload", 0.0, f"version {plan['version']} with {len(sources)} file(s) in one request")
        created = self.http.form("POST", f"{self.api}/v2/version", form, headers=self._headers()).json()
        if not isinstance(created, dict) or not created.get("id"):
            raise ChannelError(f"modrinth created no version: {created!r}"[:300])
        receipt.release = {"id": created["id"], "url": self.channel.page(id=created["id"], version=plan["version"]),
                           "version_number": created.get("version_number")}
        remote = {f.get("filename"): f for f in created.get("files") or [] if isinstance(f, dict)}
        for source in sources:
            entry = remote.get(source.name)
            hashes = (entry or {}).get("hashes") or {}
            receipt.add(source, url=(entry or {}).get("url"), listed=entry is not None,
                        remote={"sha512": hashes.get("sha512"), "sha1": hashes.get("sha1"),
                                "bytes": (entry or {}).get("size")})


# ---------------------------------------------------------------------------------------------
# CurseForge: the upload API publishes; the Core API (optional) says what a project holds

class CurseForge(_Client):
    def _headers(self) -> dict:
        return {"X-Api-Token": self.token} if self.token else {}

    def game_version_ids(self, game_versions: list[str], loaders: list[str]) -> list[int]:
        """CurseForge's ids for version and loader names (a number is taken as an id); a Minecraft version is
        preferred over a same-named one of another game, a loader over a same-named version."""
        types_ = self.http.json("GET", f"{self.api}/api/game/version-types", headers=self._headers())
        versions = self.http.json("GET", f"{self.api}/api/game/versions", headers=self._headers())
        if not isinstance(types_, list) or not isinstance(versions, list):
            raise ChannelError("CurseForge answered the game version lists with something else")
        slug = {t.get("id"): str(t.get("slug") or "") for t in types_ if isinstance(t, dict)}
        ids = []
        for value, prefer in [(v, "minecraft") for v in game_versions] + [(v, "modloader") for v in loaders]:
            if str(value).isdigit():
                ids.append(int(value))
                continue
            wanted = str(value).lower()
            matches = [v for v in versions if isinstance(v, dict)
                       and wanted in (str(v.get("name", "")).lower(), str(v.get("slug", "")).lower())]
            chosen = [v for v in matches if slug.get(v.get("gameVersionTypeID"), "").startswith(prefer)] or matches
            if not chosen:
                raise ParamError(f"CurseForge knows no game version or loader {value!r}")
            if len(chosen) > 1:
                kinds = ", ".join(f"{slug.get(v.get('gameVersionTypeID'), '?')} {v.get('id')}" for v in chosen)
                raise ParamError(f"CurseForge has {len(chosen)} versions named {value!r} ({kinds}); give its id")
            ids.append(int(chosen[0]["id"]))
        return list(dict.fromkeys(ids))

    def _upload(self, source, metadata: dict) -> int:
        form = Form()
        form.field("metadata", _json(metadata))
        form.file("file", source.name, source.path, content_type(source.name))
        answer = self.http.form("POST", f"{self.api}/api/projects/{self.channel.project}/upload-file", form,
                                headers=self._headers()).json()
        file_id = answer.get("id") if isinstance(answer, dict) else None
        if not isinstance(file_id, int):
            raise ChannelError(f"CurseForge answered the upload of {source.name} without a file id: {answer!r}"[:300])
        return file_id

    def publish(self, ctx, plan: dict, sources: list, notes: str, receipt: Receipt):
        ctx.progress("resolve", msg="looking up CurseForge's ids for the game versions and loaders")
        ids = self.game_version_ids(plan["game_versions"], plan["loaders"])
        primary = next(i for i, f in enumerate(plan["files"]) if f["primary"])
        main, others = sources[primary], [s for i, s in enumerate(sources) if i != primary]
        metadata = {"changelog": notes, "changelogType": plan["changelog_type"], "displayName": plan["name"],
                    "gameVersions": ids, "releaseType": plan["release_type"]}
        if plan["dependencies"]:
            metadata["relations"] = {"projects": [{"slug": d["project"], "type": CURSEFORGE_RELATIONS[d["type"]]}
                                                  for d in plan["dependencies"]]}
        ctx.progress("upload", 0.0, f"{main.name} ({main.bytes} bytes)")
        main_id = self._upload(main, metadata)
        receipt.release = {"id": main_id, "url": self.channel.page(id=main_id, version=plan["version"]),
                           "game_version_ids": ids}
        receipt.add(main, id=main_id, url=receipt.release["url"])
        for index, source in enumerate(others, start=1):
            ctx.check_cancel()
            ctx.progress("upload", index / len(sources), f"{source.name} ({source.bytes} bytes)")
            child = {"changelog": notes, "changelogType": plan["changelog_type"], "parentFileID": main_id,
                     "releaseType": plan["release_type"]}
            file_id = self._upload(source, child)
            receipt.add(source, id=file_id, url=self.channel.page(id=file_id, version=plan["version"]))

    def holdings(self, version: str, settings: dict, names: list[str]) -> Holdings:
        status_url = self.channel.settings.get("status_url")
        if not status_url:
            raise EnvironmentProblem(f"CurseForge's upload API lists no files, so {self.channel.name} cannot be asked "
                                     f"what it holds: set {self.channel.where}.status_url (the Core API) and "
                                     "status_secret (its key)")
        if not self.status_token:
            raise EnvironmentProblem(f"{self.channel.where}.status_secret is not set or not mounted")
        headers = {"x-api-key": self.status_token}
        listed = []
        for index in range(0, 10_000, 50):
            page = self.http.json("GET", f"{status_url}/v1/mods/{self.channel.project}/files?index={index}"
                                  "&pageSize=50", headers=headers)
            data = page.get("data") if isinstance(page, dict) else None
            if not isinstance(data, list):
                raise ChannelError(f"the CurseForge Core API answered with {excerpt(repr(page).encode())}")
            listed += [f for f in data if isinstance(f, dict)]
            total = int(((page.get("pagination") or {}).get("totalCount")) or 0)
            if len(data) < 50 or index + 50 >= total:
                break
        wanted = set(names)
        matched = [f for f in listed if f.get("fileName") in wanted or f.get("displayName") == settings.get("name")
                   or rulebook.carries(f.get("fileName"), version)]
        files = []
        for f in matched:
            sha1 = next((h.get("value") for h in f.get("hashes") or [] if isinstance(h, dict) and h.get("algo") == 1),
                        None)
            files.append({"name": f.get("fileName"), "bytes": f.get("fileLength"), "sha1": sha1, "id": f.get("id"),
                          "url": f.get("downloadUrl"), "display_name": f.get("displayName"),
                          "release_type": CURSEFORGE_TYPES.get(f.get("releaseType")), "status": f.get("fileStatus")})
        conflicts = [f"{self.channel.name} already holds {f['name']} (file {f['id']}); nothing was uploaded"
                     for f in files if f["name"] in wanted]
        return Holdings(exists=bool(files), release=None, files=files, conflicts=conflicts)


# ---------------------------------------------------------------------------------------------
# Maven repositories

class Maven(_Client):
    def __init__(self, *args):
        super().__init__(*args)
        self.group, self.artifact = self.channel.project.split(":", 1)
        self.root = f"{self.api}/{self.group.replace('.', '/')}/{self.artifact}"

    def _headers(self) -> dict:
        if not self.token:
            return {}
        user = self.channel.settings.get("username")
        password = self.token
        if not user:
            user, sep, password = self.token.partition(":")
            if not sep:
                raise EnvironmentProblem(f"{self.channel.name}'s secret must be user:password, or set "
                                         f"{self.channel.where}.username")
        return {"Authorization": basic(user, password)}

    def _exists(self, url: str) -> dict | None:
        try:
            answer = self.http.request("HEAD", url, headers=self._headers(), missing=True)
        except ChannelError as error:
            if error.status not in (405, 501):
                raise
            answer = self.http.request("GET", url, headers=self._headers(), missing=True)
        if answer.status == 404:
            return None
        size = {k.lower(): v for k, v in answer.headers.items()}.get("content-length")
        return {"bytes": int(size)} if size and size.isdigit() else {}

    def versions(self) -> list[str] | None:
        answer = self.http.request("GET", f"{self.root}/maven-metadata.xml", headers=self._headers(), missing=True)
        if answer.status == 404:
            return None
        try:
            root = ElementTree.fromstring(answer.body)
        except ElementTree.ParseError as error:
            raise ChannelError(f"{self.root}/maven-metadata.xml is not XML: {error}") from None
        return [v.text.strip() for v in root.findall("versioning/versions/version") if v.text and v.text.strip()]

    def holdings(self, version: str, settings: dict, names: list[str]) -> Holdings:
        folder = f"{self.root}/{version}"
        files, conflicts = [], []
        for name in names or [f"{self.artifact}-{version}.pom", f"{self.artifact}-{version}.jar"]:
            url = f"{folder}/{name}"
            held = self._exists(url)
            if held is None:
                continue
            entry = {"name": name, "url": url, **held}
            for algo in ("sha256", "sha1"):
                answer = self.http.request("GET", f"{url}.{algo}", headers=self._headers(), missing=True)
                if answer.status != 404:
                    entry[algo] = answer.body.decode("ascii", "replace").split()[0].lower() if answer.body.strip() \
                        else None
            files.append(entry)
            conflicts.append(f"{self.channel.name} already holds {name} at {url}; nothing was uploaded")
        listed = self.versions()
        release = {"coordinates": f"{self.group}:{self.artifact}:{version}", "folder": folder,
                   "in_metadata": version in (listed or [])}
        return Holdings(exists=bool(files) or release["in_metadata"], release=release, files=files,
                        conflicts=conflicts)

    def _put(self, url: str, body: bytes, content: str):
        self.http.request("PUT", url, headers={**self._headers(), "Content-Type": content}, body=body,
                          length=len(body))

    def publish(self, ctx, plan: dict, sources: list, notes: str, receipt: Receipt):
        folder = f"{self.root}/{plan['version']}"
        algos = plan["maven"]["checksums"]
        receipt.release = {"coordinates": f"{self.group}:{self.artifact}:{plan['version']}", "url": folder}
        for index, source in enumerate(sources):
            ctx.check_cancel()
            ctx.progress("upload", index / len(sources), f"{source.name} ({source.bytes} bytes)")
            url = f"{folder}/{source.name}"
            self.http.upload("PUT", url, source.path, headers=self._headers(), content_type=content_type(source.name))
            for algo in algos:
                self._put(f"{url}.{algo}", getattr(source, algo).encode("ascii"), "text/plain")
            receipt.add(source, url=url)
        if plan["maven"]["metadata"]:
            ctx.progress("metadata", 1.0, "maven-metadata.xml")
            listed = self.versions() or []
            body = metadata_xml(self.group, self.artifact, listed, plan["version"])
            url = f"{self.root}/maven-metadata.xml"
            self._put(url, body, "application/xml")
            for algo in algos:
                self._put(f"{url}.{algo}", _hex(algo, body).encode("ascii"), "text/plain")
            receipt.release["metadata"] = url


def metadata_xml(group: str, artifact: str, versions: list[str], version: str) -> bytes:
    """maven-metadata.xml with ``version`` added, as latest and release (as Gradle and Maven write it)."""
    listed = list(dict.fromkeys([*versions, version]))
    root = ElementTree.Element("metadata")
    ElementTree.SubElement(root, "groupId").text = group
    ElementTree.SubElement(root, "artifactId").text = artifact
    versioning = ElementTree.SubElement(root, "versioning")
    ElementTree.SubElement(versioning, "latest").text = version
    ElementTree.SubElement(versioning, "release").text = version
    holder = ElementTree.SubElement(versioning, "versions")
    for item in listed:
        ElementTree.SubElement(holder, "version").text = item
    ElementTree.SubElement(versioning, "lastUpdated").text = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    ElementTree.indent(root)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ElementTree.tostring(root, encoding="utf-8") + b"\n"


def _hex(algo: str, data: bytes) -> str:
    return hashlib.new(algo, data, usedforsecurity=False).hexdigest()


def _json(value) -> str:
    return json.dumps(value, separators=(",", ":"))
