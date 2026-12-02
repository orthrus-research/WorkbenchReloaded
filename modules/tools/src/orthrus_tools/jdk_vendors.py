"""Where a JDK build comes from: one vendor's build of a Java version for a platform, found through the vendor's own
metadata, and installed only once its SHA-256 matches.

Two vendors, Temurin first:

- **Temurin** (Eclipse Adoptium): its API answers a version, a named release or an early-access feature release with
  the package's link and SHA-256 in one response.
- **Amazon Corretto**, the fallback where Temurin has no build: its ``latest`` link redirects to the exact versioned
  file and ``latest_sha256`` gives that file's checksum. These are two requests that a new release could fall
  between, so a Corretto build is hashed after download before it is trusted (``verify``).

A build is named by ``key`` (``"26"``, ``"8"``, ``"28-ea"``), ``vendor`` and ``platform`` (``linux-x64``,
``linux-aarch64``, ``windows-x64``, ``mac-aarch64``, ``mac-x64``). A project that pins its toolchain's vendor (Gradle's
``JvmVendorSpec.ADOPTIUM``) is only served by that vendor's build, so a lock records which vendor each build is from
and nothing here swaps one for another.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path

VENDORS = ("temurin", "corretto")
PLATFORMS = ("linux-x64", "linux-aarch64", "windows-x64", "mac-aarch64", "mac-x64")
ADOPTIUM = "https://api.adoptium.net/v3"
CORRETTO = "https://corretto.aws/downloads"
USER_AGENT = "orthrus-jdk"
SHA256 = re.compile(r"^[0-9a-f]{64}$")
KEY = re.compile(r"^(\d+)(-ea)?$")


class ResolveError(Exception):
    """A build that cannot be found or trusted; the message says which and why."""


@dataclass(frozen=True)
class Build:
    key: str            # "26", "8", "28-ea"
    vendor: str         # temurin | corretto
    platform: str       # linux-x64, linux-aarch64, ...
    version: str        # the vendor's own version string: "26.0.2.1+1", "1.8.0_514-b01", "26.0.2.11.1"
    url: str
    sha256: str
    release: str = ""   # Temurin's release name ("jdk-26.0.2.1+1"), which pins another platform to the same build

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v != ""}

    @classmethod
    def from_dict(cls, data: dict) -> "Build":
        return cls(**{k: str(data[k]) for k in ("key", "vendor", "platform", "version", "url", "sha256")},
                   release=str(data.get("release") or ""))

    @property
    def folder(self) -> str:
        """The folder a native install goes in, under a JDK root: ``temurin-26.0.2.1+1``. Its name starts with the
        vendor and the major, which is how Workbench's JDK lookup reads a key from a folder name; a version that does
        not start with its major (Java 8's ``1.8.0_514-b01``) gets the major first: ``temurin-8-1.8.0_514-b01``."""
        major = str(_major(self.key)[0])
        if re.match(rf"^{major}(?:\D|$)", self.version):
            return f"{self.vendor}-{self.version}"
        return f"{self.vendor}-{major}-{self.version}"


def split(platform: str) -> tuple[str, str]:
    if platform not in PLATFORMS:
        raise ResolveError(f"platform {platform!r}: one of {', '.join(PLATFORMS)}")
    system, arch = platform.split("-")
    return system, arch


def _major(key: str) -> tuple[int, bool]:
    match = KEY.match(key)
    if not match:
        raise ResolveError(f"JDK key {key!r}: a major version such as 26, or 28-ea for an early-access build")
    return int(match.group(1)), bool(match.group(2))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        raise ResolveError(f"{url}: HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        raise ResolveError(f"{url}: {error}") from None


def _redirect(url: str) -> str:
    """Where ``url`` redirects, without following it."""
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=60) as response:
            raise ResolveError(f"{url}: expected a redirect to the versioned file, got HTTP {response.status}")
    except urllib.error.HTTPError as error:
        if error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
            return urllib.parse.urljoin(url, error.headers["Location"])
        raise ResolveError(f"{url}: HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        raise ResolveError(f"{url}: {error}") from None


def _json(url: str):
    try:
        return json.loads(_get(url))
    except ValueError:
        raise ResolveError(f"{url}: the answer is not JSON") from None


def _checked(sha: str, where: str) -> str:
    sha = (sha or "").strip().lower()
    if not SHA256.match(sha):
        raise ResolveError(f"{where}: no SHA-256 given")
    return sha


def temurin(key: str, platform: str, release: str = "") -> Build:
    """Temurin's build of ``key`` for ``platform``: the latest GA release of the major, the latest early-access build
    for an ``-ea`` key, or exactly ``release`` (a release name, such as ``jdk-26.0.2.1+1``) when given."""
    major, early = _major(key)
    system, arch = split(platform)
    query = urllib.parse.urlencode({"architecture": arch, "image_type": "jdk", "os": system, "vendor": "eclipse"})
    if release:
        data = _json(f"{ADOPTIUM}/assets/release_name/eclipse/{urllib.parse.quote(release, safe='')}?{query}")
        binaries, name, version = data.get("binaries") or [], data.get("release_name"), data.get("version_data") or {}
    elif early:
        found = _json(f"{ADOPTIUM}/assets/feature_releases/{major}/ea?{query}&page_size=1&sort_order=DESC")
        if not found:
            raise ResolveError(f"Temurin has no early-access build of {major} for {platform}")
        binaries, name, version = found[0].get("binaries") or [], found[0].get("release_name"), \
            found[0].get("version_data") or {}
    else:
        found = _json(f"{ADOPTIUM}/assets/latest/{major}/hotspot?{query}")
        if not found:
            raise ResolveError(f"Temurin has no build of {major} for {platform}")
        binaries, name, version = [found[0].get("binary") or {}], found[0].get("release_name"), \
            found[0].get("version") or {}
    package = next((b.get("package") or {} for b in binaries
                    if (b.get("os"), b.get("architecture"), b.get("image_type")) in ((system, arch, "jdk"), (None,) * 3)),
                   {})
    if not package.get("link"):
        raise ResolveError(f"Temurin has no {platform} build in {release or name or key}")
    return Build(key=key, vendor="temurin", platform=platform, version=str(version.get("openjdk_version") or name),
                 url=package["link"], sha256=_checked(package.get("checksum"), f"Temurin {name} {platform}"),
                 release=str(name or ""))


def corretto(key: str, platform: str) -> Build:
    """Corretto's latest build of ``key`` for ``platform``: the versioned file its ``latest`` link redirects to, and
    that file's SHA-256. The two answers come from two requests, so ``verify`` the build before trusting it."""
    major, early = _major(key)
    if early:
        raise ResolveError("Corretto publishes no early-access builds")
    system, arch = split(platform)
    name = f"amazon-corretto-{major}-{arch}-{'macos' if system == 'mac' else system}-jdk." + \
        ("zip" if system == "windows" else "tar.gz")
    url = _redirect(f"{CORRETTO}/latest/{name}")
    found = re.search(r"/resources/([^/]+)/", urllib.parse.urlparse(url).path)
    if not found:
        raise ResolveError(f"Corretto's latest {name} redirects to {url}, which names no version")
    sha = _checked(_get(f"{CORRETTO}/latest_sha256/{name}").decode("ascii", "replace"), f"Corretto {name}")
    return Build(key=key, vendor="corretto", platform=platform, version=found.group(1), url=url, sha256=sha)


def resolve(key: str, vendor: str, platform: str, release: str = "") -> Build:
    if vendor == "temurin":
        return temurin(key, platform, release)
    if vendor == "corretto":
        if release:
            raise ResolveError("a Corretto build is resolved from its latest release only")
        return corretto(key, platform)
    raise ResolveError(f"vendor {vendor!r}: one of {', '.join(VENDORS)}")


LOCK_FIELDS = "key platform vendor version sha256 url release"


def read_lock(text: str) -> list[Build]:
    """The builds of a JDK lock: one per line, ``key platform vendor version sha256 url release`` (release ``-`` when
    there is none), ``#`` comments and blank lines skipped."""
    builds = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split()
        if len(fields) != 7:
            raise ResolveError(f"line {number}: {len(fields)} fields, expected {LOCK_FIELDS}")
        key, platform, vendor, version, sha, url, release = fields
        if vendor not in VENDORS or platform not in PLATFORMS or not SHA256.match(sha):
            raise ResolveError(f"line {number}: not a JDK build: {line}")
        builds.append(Build(key, vendor, platform, version, url, sha, "" if release == "-" else release))
    return builds


def _order(build: Build) -> tuple:
    major, early = _major(build.key)
    return major, early, PLATFORMS.index(build.platform)


def write_lock(builds: list[Build], header: str) -> str:
    lines = [f"# {header}: {LOCK_FIELDS}"]
    for b in sorted(builds, key=_order):
        lines.append(" ".join([b.key, b.platform, b.vendor, b.version, b.sha256, b.url, b.release or "-"]))
    return "\n".join(lines) + "\n"


def this_platform() -> str:
    """The platform name of the machine running this."""
    import platform as host
    system = {"Linux": "linux", "Windows": "windows", "Darwin": "mac"}.get(host.system(), host.system().lower())
    machine = host.machine().lower()
    arch = "aarch64" if machine in ("aarch64", "arm64") else "x64" if machine in ("x86_64", "amd64") else machine
    return f"{system}-{arch}"


def release_of(url: str) -> str:
    """A Temurin download URL's release name (``.../download/jdk-26.0.2.1%2B1/...`` -> ``jdk-26.0.2.1+1``); ""
    when the URL is not a Temurin release's."""
    found = re.search(r"/releases/download/([^/]+)/", url)
    return urllib.parse.unquote(found.group(1)) if found else ""


def verify(build: Build) -> None:
    """Downloads the build and checks its bytes against its SHA-256; raises ResolveError when they differ."""
    digest = hashlib.sha256()
    request = urllib.request.Request(build.url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            for block in iter(lambda: response.read(1 << 20), b""):
                digest.update(block)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        raise ResolveError(f"{build.url}: {error}") from None
    if digest.hexdigest() != build.sha256:
        raise ResolveError(f"{build.url}: SHA-256 {digest.hexdigest()} is not the {build.sha256} the vendor gave; "
                           "a new release may have come out between the two answers, so resolve it again")


def _members_inside(names: list[str]) -> None:
    for name in names:
        normal = posixpath.normpath(name.replace("\\", "/"))
        if normal.startswith(("/", "../")) or normal == ".." or re.match(r"^[A-Za-z]:", normal):
            raise ResolveError(f"the archive holds {name}, which would be written outside its folder")


def unpack(archive: Path, home: Path) -> Path:
    """Unpacks a JDK archive (``.tar.gz`` or ``.zip``) into ``home``, dropping its one top folder, and returns the JDK
    home: ``home`` itself, or ``home/Contents/Home`` for a macOS bundle. Nothing is written outside ``home``."""
    home.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="jdk-unpack-", dir=home.parent))
    try:
        if archive.name.endswith(".zip"):
            with zipfile.ZipFile(archive) as packed:
                _members_inside(packed.namelist())
                packed.extractall(work)
        else:
            with tarfile.open(archive) as packed:
                _members_inside(packed.getnames())
                packed.extractall(work, filter="data")
        entries = list(work.iterdir())
        top = entries[0] if len(entries) == 1 and entries[0].is_dir() else work
        if home.exists():
            shutil.rmtree(home)
        shutil.move(str(top), str(home))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    bundle = home / "Contents" / "Home"
    return bundle if (bundle / "bin").is_dir() else home


def install(build: Build, root: Path) -> Path:
    """Installs ``build`` under ``root`` in its own folder (``Build.folder``), downloading through the pin cache when
    there is one and refusing bytes that do not match. Returns the JDK home; an install already there is kept."""
    from .pins import download, from_cache, to_cache
    root.mkdir(parents=True, exist_ok=True)
    home = root / build.folder
    java = home / "bin" / ("java.exe" if build.platform.startswith("windows") else "java")
    bundle = home / "Contents" / "Home"
    if java.is_file() or (bundle / "bin" / "java").is_file():
        return bundle if bundle.is_dir() else home
    archive = root / f".{build.folder}.{'zip' if build.url.endswith('.zip') else 'tar.gz'}"
    try:
        if not from_cache(build.sha256, archive):
            download(build.url, archive, build.sha256)
            to_cache(archive, build.sha256)
        return unpack(archive, home)
    finally:
        archive.unlink(missing_ok=True)
