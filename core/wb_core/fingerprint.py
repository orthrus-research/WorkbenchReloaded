"""What a deterministic command's result depends on besides its params, inputs and config: the toolchain it ran
with. The image digest names all of it inside a built image, but a daemon run from a checkout, a JDK found on the
host or a tool on PATH is not in any image, so the cache key also covers:

- the Python packages the worker's interpreter carries (every distribution and its version: numpy, pillow and
  the rest), read again at most once a minute;
- for each JDK the command requires, that JDK's build (its ``release`` file, or its ``java`` binary's size and time
  when it has none);
- for each binary the command requires, the SHA-256 of the file PATH finds for it (re-read only when its size or
  time changes);
- the interpreter's version and the machine's architecture.

A change to any of them is a cache miss: the command runs again rather than answer from another toolchain."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

PACKAGES_TTL = 60.0
_lock = threading.Lock()
_packages: dict[str, tuple[float, str]] = {}
_files: dict[tuple, str] = {}

_LIST = ("import importlib.metadata as m, json; print(json.dumps(sorted({(d.metadata['Name'] or '').lower(): "
         "d.version for d in m.distributions()}.items())))")


def packages(python: str | None = None) -> str:
    """A digest of every Python distribution (name and version) the interpreter ``python`` imports from."""
    python = python or sys.executable
    now = time.monotonic()
    with _lock:
        cached = _packages.get(python)
        if cached and now - cached[0] < PACKAGES_TTL:
            return cached[1]
    if os.path.realpath(python) == os.path.realpath(sys.executable):
        import importlib.metadata as metadata
        listed = json.dumps(sorted({(d.metadata["Name"] or "").lower(): d.version
                                    for d in metadata.distributions()}.items()))
    else:
        try:
            listed = subprocess.run([python, "-I", "-c", _LIST], capture_output=True, text=True, timeout=30,
                                    check=True).stdout
        except (OSError, subprocess.SubprocessError) as error:
            listed = f"unreadable: {type(error).__name__}"
    digest = hashlib.sha256(listed.encode()).hexdigest()[:16]
    with _lock:
        _packages[python] = (now, digest)
    return digest


def _file_digest(path: Path) -> str | None:
    try:
        info = path.stat()
    except OSError:
        return None
    key = (str(path), info.st_size, info.st_mtime_ns)
    with _lock:
        if key in _files:
            return _files[key]
    sha = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                sha.update(block)
    except OSError:
        return None
    digest = sha.hexdigest()[:16]
    with _lock:
        if len(_files) > 4096:
            _files.clear()
        _files[key] = digest
    return digest


def jdk_build(home: str) -> str | None:
    """The build of the JDK at ``home``: its release file, which names the vendor, version and build."""
    folder = Path(home)
    release = folder / "release"
    if release.is_file():
        return _file_digest(release)
    java = folder / "bin" / "java"
    try:
        info = java.stat()
    except OSError:
        return None
    return f"java:{info.st_size}:{info.st_mtime_ns}"


def binary(name: str) -> str | None:
    """The SHA-256 (16 hex digits) of the file PATH finds for ``name``, or None when there is none."""
    found = shutil.which(name)
    return _file_digest(Path(found).resolve()) if found else None


def toolchain(requires: dict, jdks: dict[str, str], python: str | None = None) -> dict:
    """The toolchain identity of a command with these merged ``requires``, on this machine."""
    return {"python": platform.python_version(), "arch": platform.machine(), "packages": packages(python),
            "jdks": {str(v): jdk_build(jdks[str(v)]) if str(v) in jdks else None
                     for v in sorted(map(str, requires.get("jdk") or []))},
            "binaries": {n: binary(n) for n in sorted(requires.get("binary") or [])}}
