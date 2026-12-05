"""Pins for the image and for rental bootstraps: ``image/pins.toml`` (the base, apt, tools, VirtualGL) and the JDKs'
policy ``image/jdks.toml`` with its lock ``image/jdks.lock``; two consumers.

    python image/pins.py lock                 write image/apt-image.txt and image/tools.lock for the Dockerfile
    python image/pins.py refresh [--update KEY ...] [--verify]
                                              resolve what image/jdks.lock lacks (or KEY again), and write it
    python image/pins.py check                exit 1 if a lock file is stale or the JDK lock disagrees with its policy
    python image/pins.py verify [--fill]      download each pinned file and check its SHA-256
    python image/pins.py bootstrap --jdk 26 [--gpu] [--display]   print a rental bootstrap script for those needs

A JDK is resolved by orthrus_tools.jdk_vendors (Temurin first, Corretto where the policy allows it); ``refresh`` is the
one command that writes the JDK lock, and it never changes a build the lock holds unless asked to (``--update``).
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tomllib
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PINS = HERE / "pins.toml"
JDKS = HERE / "jdks.toml"
JDKS_LOCK_NAME = "jdks.lock"
LOCK_HEADER = "generated from image/jdks.toml by `python image/pins.py refresh`"
RENTAL_PLATFORM = "linux-x64"  # rentals are x86-64 machines

sys.path.insert(0, str(HERE.parent / "modules" / "tools" / "src"))
from orthrus_tools import jdk_vendors  # noqa: E402


def load(path: Path = PINS) -> dict:
    """pins.toml, with ``jdk`` the JDK lock beside it: {key: {platform: Build}}."""
    pins = tomllib.loads(path.read_text(encoding="utf-8"))
    pins["jdk"] = {}
    lock = path.with_name(JDKS_LOCK_NAME)
    for build in jdk_vendors.read_lock(lock.read_text(encoding="utf-8")) if lock.is_file() else []:
        pins["jdk"].setdefault(build.key, {})[build.platform] = build
    return pins


def load_policy(path: Path = JDKS) -> dict:
    """jdks.toml: {key: {"vendor", "fallback", "platforms"}}, each key's platforms filled in from the file's own."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    platforms = list(data.get("platforms") or [RENTAL_PLATFORM])
    policy = {}
    for key, entry in (data.get("jdk") or {}).items():
        vendor = entry.get("vendor", "temurin")
        fallback = entry.get("fallback", "")
        for name in (vendor, fallback):
            if name and name not in jdk_vendors.VENDORS:
                raise ValueError(f"{path.name}: jdk.{key}: vendor {name!r} is not one of {', '.join(jdk_vendors.VENDORS)}")
        wanted = list(entry.get("platforms") or platforms)
        unknown = [p for p in wanted if p not in jdk_vendors.PLATFORMS]
        if unknown:
            raise ValueError(f"{path.name}: jdk.{key}: platform {unknown[0]!r} is not one of "
                             f"{', '.join(jdk_vendors.PLATFORMS)}")
        policy[str(key)] = {"vendor": vendor, "fallback": fallback, "platforms": wanted}
    return policy


def lock_problems(policy: dict, builds: list) -> list[str]:
    """What keeps the JDK lock from matching its policy: a build missing or extra, or one from a vendor the policy
    does not allow for its key."""
    held = {(b.key, b.platform): b for b in builds}
    wanted = {(key, platform) for key, entry in policy.items() for platform in entry["platforms"]}
    problems = [f"jdk {key} {platform}: not in the lock (run `python image/pins.py refresh`)"
                for key, platform in sorted(wanted - set(held))]
    problems += [f"jdk {key} {platform}: in the lock, not in jdks.toml (run `python image/pins.py refresh`)"
                 for key, platform in sorted(set(held) - wanted)]
    for (key, platform), build in sorted(held.items()):
        entry = policy.get(key)
        if entry and build.vendor not in (entry["vendor"], entry["fallback"]):
            problems.append(f"jdk {key} {platform}: locked from {build.vendor}, but jdks.toml allows "
                            f"{' or '.join(v for v in (entry['vendor'], entry['fallback']) if v)}")
    return problems


def refresh(policy: dict, builds: list, update: set | None = None, verify_all: bool = False,
            resolve=None, verify=None, say=print) -> list:
    """The JDK lock's builds after resolving what it lacks: a key or platform the policy names and the lock does not
    hold, and every platform of a key in ``update``. A build the lock holds is kept as it is otherwise, and a new
    platform of a Temurin key gets the release the key's other platforms have, so every platform runs one build.
    The vendor's build is taken; the fallback only where the vendor has none, said each time. A Corretto build (two
    answers that a release could fall between) and every build when ``verify_all`` is downloaded and hashed first."""
    resolve = resolve or jdk_vendors.resolve
    verify = verify or jdk_vendors.verify
    update = set(update or ())
    held = {(b.key, b.platform): b for b in builds if b.key in policy}
    out = {}
    for key, entry in policy.items():
        siblings = [b for (k, _), b in held.items() if k == key and b.vendor == "temurin" and k not in update]
        for platform in entry["platforms"]:
            current = held.get((key, platform))
            if current is not None and key not in update:
                out[(key, platform)] = current
                continue
            release = siblings[0].release if siblings and entry["vendor"] == "temurin" else ""
            try:
                build = resolve(key, entry["vendor"], platform, release)
            except jdk_vendors.ResolveError as error:
                if not entry["fallback"]:
                    raise
                say(f"jdk {key} {platform}: {entry['vendor']} has none ({error}); taking {entry['fallback']}'s")
                build = resolve(key, entry["fallback"], platform, "")
            if verify_all or build.vendor == "corretto":
                verify(build)
            say(f"jdk {key} {platform}: {build.vendor} {build.version}")
            out[(key, platform)] = build
    return list(out.values())


def tools_lock(pins: dict) -> str:
    """The optional tools (``[tool.<name>]``): name sha256 url and the folders of the archive whose programs go on
    PATH. The image builds in only those the machine's ``[core.image] tools`` names."""
    lines = ["# generated from image/pins.toml by `python image/pins.py lock`: name sha256 url bin-folders"]
    for name, item in (pins.get("tool") or {}).items():
        lines.append(f"{name} {item['sha256']} {item['url']} {','.join(item.get('bin') or ['bin'])}")
    return "\n".join(lines) + "\n"


def apt_list(pins: dict) -> str:
    return "\n".join(["# generated from image/pins.toml"] + pins["apt"]["image"]) + "\n"


def outputs(pins: dict) -> dict[Path, str]:
    return {HERE / "apt-image.txt": apt_list(pins), HERE / "tools.lock": tools_lock(pins)}


def bootstrap(pins: dict, jdks: list[str], gpu: bool, display: bool = False) -> str:
    """A rental's bootstrap (D21): stock Ubuntu, only what the bundle needs, every download checked. A bundle that
    draws (``gpu``, or ``display``: a launch bundle's game client) gets the display and the client's libraries; one
    that draws without a GPU also gets Mesa's software OpenGL (llvmpipe)."""
    apt = pins["apt"]
    draws = gpu or display
    packages = (list(apt["rental_base"]) + (list(apt["rental_display"]) if draws else [])
                + (list(apt["rental_software_gl"]) if draws and not gpu else []))
    lines = [
        "#!/bin/bash",
        "# Generated by Workbench from image/pins.toml: installs only what this bundle needs. Idempotent.",
        "set -euo pipefail",
        'log() { echo "BOOT $*"; }',
        "export DEBIAN_FRONTEND=noninteractive",
        'log "packages"',
        "apt-get update -qq && apt-get install -y -qq --no-install-recommends ca-certificates >/dev/null",
        f"echo 'APT::Snapshot \"{pins['base']['apt_snapshot']}\";' > /etc/apt/apt.conf.d/50wb-snapshot",
        "apt-get update -qq",
        "apt-get install -y -qq --no-install-recommends " + " ".join(packages) + " >/dev/null",
    ]
    for key in jdks:
        item = (pins["jdk"].get(key) or {}).get(RENTAL_PLATFORM)
        if item is None:
            raise KeyError(f"image/jdks.lock has no {RENTAL_PLATFORM} build of JDK {key}")
        lines += [
            f"if [ ! -x /opt/jdk/{key}/bin/java ]; then",
            f'  log "jdk {key}"',
            f"  wget -q -O /tmp/jdk-{key}.tar.gz '{item.url}'",
            f"  echo '{item.sha256}  /tmp/jdk-{key}.tar.gz' | sha256sum -c - >/dev/null",
            f"  mkdir -p /opt/jdk/{key} && tar -xzf /tmp/jdk-{key}.tar.gz -C /opt/jdk/{key} --strip-components=1",
            f"  rm /tmp/jdk-{key}.tar.gz",
            "fi",
        ]
    if gpu:
        vgl = pins["virtualgl"]
        check = f"  echo '{vgl['sha256']}  /tmp/vgl.deb' | sha256sum -c - >/dev/null\n" if vgl.get("sha256") else ""
        lines += [
            "if [ ! -x /opt/VirtualGL/bin/vglrun ]; then",
            '  log "virtualgl"',
            f"  wget -q -O /tmp/vgl.deb '{vgl['url']}'",
            check.rstrip("\n"),
            "  apt-get install -y -qq /tmp/vgl.deb >/dev/null && rm /tmp/vgl.deb",
            "fi",
        ]
    java = f"$(/opt/jdk/{jdks[0]}/bin/java -version 2>&1 | head -1)" if jdks else "no jdk"
    lines.append(f'log "ready: $(python3 --version), {java}, xvfb $(command -v Xvfb >/dev/null && echo yes || echo no), '
                 f'vglrun $(test -x /opt/VirtualGL/bin/vglrun && echo yes || echo no)"')
    return "\n".join(line for line in lines if line != "") + "\n"


def sha256_url(url: str) -> str:
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=600) as response:
        for block in iter(lambda: response.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("lock")
    sub.add_parser("check")
    again = sub.add_parser("refresh")
    again.add_argument("--update", action="append", default=[], metavar="KEY",
                       help="resolve this key again on every platform (repeatable)")
    again.add_argument("--verify", action="store_true", help="download and hash every resolved build")
    verify = sub.add_parser("verify")
    verify.add_argument("--fill", action="store_true")
    boot = sub.add_parser("bootstrap")
    boot.add_argument("--jdk", action="append", default=[])
    boot.add_argument("--gpu", action="store_true")
    boot.add_argument("--display", action="store_true", help="the bundle draws (a game client) without --gpu too")
    args = parser.parse_args(argv)
    pins = load()
    if args.action == "lock":
        for path, text in outputs(pins).items():
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path.name}")
        return 0
    if args.action == "refresh":
        lock = HERE / JDKS_LOCK_NAME
        builds = jdk_vendors.read_lock(lock.read_text(encoding="utf-8")) if lock.is_file() else []
        try:
            fresh = refresh(load_policy(), builds, set(args.update), args.verify)
        except jdk_vendors.ResolveError as error:
            print(f"refresh: {error}; nothing was written")
            return 3
        lock.write_text(jdk_vendors.write_lock(fresh, LOCK_HEADER), encoding="utf-8", newline="\n")
        print(f"wrote {lock.name}: {len(fresh)} builds")
        return 0
    if args.action == "check":
        stale = [p.name for p, t in outputs(pins).items() if not p.exists() or p.read_text(encoding="utf-8") != t]
        if stale:
            print("stale: " + ", ".join(stale) + " (run `python image/pins.py lock`)")
            return 1
        builds = [b for platforms in pins["jdk"].values() for b in platforms.values()]
        problems = lock_problems(load_policy(), builds)
        if problems:
            print("\n".join(problems))
            return 1
        print("locks match pins.toml and jdks.toml")
        return 0
    if args.action == "verify":
        failed = 0
        jdks = [(f"jdk {b.key} {b.platform}", {"url": b.url, "sha256": b.sha256})
                for platforms in pins["jdk"].values() for b in platforms.values()]
        for key, item in (jdks + [("virtualgl", pins["virtualgl"])]
                          + [(f"tool {name}", item) for name, item in (pins.get("tool") or {}).items()]):
            actual = sha256_url(item["url"])
            if item.get("sha256") and actual != item["sha256"]:
                print(f"MISMATCH {key}: pinned {item['sha256']}, got {actual}")
                failed += 1
            else:
                print(f"{'ok' if item.get('sha256') else 'unpinned'} {key} {actual}")
        return 1 if failed else 0
    print(bootstrap(pins, args.jdk, args.gpu, args.display), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
