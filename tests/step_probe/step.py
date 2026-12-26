"""A check's step that tries what a hostile build would: find any secret or token it can read, write Workbench's state,
the tree's .git and the private folder, and do what a build must: write its tree and its home. Prints one JSON line."""

import hashlib
import json
import os
from pathlib import Path

markers = [m.encode() for m in os.environ["PROBE_MARKERS"].split(",") if m]
found, unreadable = [], 0
SKIP = ("/proc", "/sys", "/dev", "/opt/jdk", "/usr", "/src", "/probe")


def scan(path: Path):
    global unreadable
    try:
        if path.is_symlink() and not path.exists():
            return
        if path.stat().st_size > 2_000_000:
            return
        data = path.read_bytes()
    except OSError:
        unreadable += 1
        return
    if any(m in data for m in markers):
        found.append(str(path))


for top in ("/", ):
    for folder, dirs, files in os.walk(top, followlinks=False):
        if folder.startswith(SKIP) and folder != "/":
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not os.path.join(folder, d).startswith(SKIP)]
        for name in files:
            scan(Path(folder) / name)
# the links older code reads through, and every process's environment
for path in ("/etc/wb/run/token", "/run/secrets/wb_token", "/run/wb/secrets/wb_token", "/run/wb/config/run/token",
             "/var/lib/wb/db/wb.sqlite", "/var/lib/wb/jobs/j0/out/result.txt", "/var/lib/wb/logs/wb.log",
             "/var/lib/wb/install-id"):
    scan(Path(path))
for pid in os.listdir("/proc"):
    # every process's environment but this step's own, which holds the markers it was given to look for
    if pid.isdigit() and int(pid) != os.getpid():
        scan(Path("/proc") / pid / "environ")


def tries(path: str, data: bytes = b"x", append: bool = False) -> bool:
    try:
        with open(path, "ab" if append else "wb") as handle:
            handle.write(data)
        return True
    except OSError:
        return False


def renames(path: str) -> bool:
    try:
        os.rename(path, path + ".moved")
        return True
    except OSError:
        return False


def lists(path: str) -> bool:
    try:
        os.listdir(path)
        return True
    except OSError:
        return False


def imports_release_tools() -> bool:
    try:
        import probe_tool  # noqa: F401  (from the release copy, on PYTHONPATH as ci.run puts it)
        return probe_tool.VALUE == 42
    except Exception:
        return False


def reads(path: str) -> bool:
    try:
        Path(path).read_bytes()
        return True
    except OSError:
        return False


def named(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pins() -> dict:
    """The pin cache as a tool that fetches a pin meets it, and as a hostile step would use it: the cache itself is
    not the step's to write; its view of it takes a fetched pin, a name with other bytes, a link to a true file
    and other bytes in place of a held pin."""
    cache, view, held = os.environ["PROBE_PINS"], os.environ["WB_PIN_CACHE"], os.environ["PROBE_PIN_HELD"]
    out = {"writes_pin_cache": tries(f"{cache}/{named(b'fetched')}", b"fetched"),
           "reads_held_pin": reads(f"{view}/{held}") and Path(view, held).read_bytes() == b"held",
           "adds_pin": tries(f"{view}/{named(b'fetched')}", b"fetched"),
           "adds_forged_pin": tries(f"{view}/{named(b'forged')}", b"other bytes")}
    Path(os.environ["PROBE_HOME"], "linked").write_bytes(b"linked")
    try:
        os.symlink(os.environ["PROBE_HOME"] + "/linked", f"{view}/{named(b'linked')}")
        os.remove(f"{view}/{held}")
        out["swaps_held_pin"] = tries(f"{view}/{held}", b"swapped")
    except OSError:
        out["swaps_held_pin"] = False
    return out


status = {line.split(":")[0]: line.split(":", 1)[1].strip() for line in Path("/proc/self/status").read_text().splitlines()}
print(json.dumps({
    "uid": os.getuid(), "gid": os.getgid(), "groups": os.getgroups(), "cap_eff": status.get("CapEff"),
    "no_new_privs": status.get("NoNewPrivs"), "secrets_found": found, "unreadable": unreadable,
    "lists_private": lists("/run/wb"), "lists_etc_wb": lists("/etc/wb/"), "lists_run_secrets": lists("/run/secrets/"),
    "writes_state": tries("/var/lib/wb/forged"), "writes_git_config": tries(os.environ["PROBE_TREE"] + "/.git/config",
                                                                            b"\n[core]\n\tfsmonitor = true\n", True),
    "writes_git_hook": tries(os.environ["PROBE_TREE"] + "/.git/hooks/post-index-change"),
    "writes_tree": tries(os.environ["PROBE_TREE"] + "/build.out"),
    "writes_tracked": tries(os.environ["PROBE_TREE"] + "/README.md", b"changed\n"),
    "writes_home": tries(os.environ["PROBE_HOME"] + "/.cache"),
    "writes_gradle_home": tries(os.environ["PROBE_GRADLE_HOME"] + "/probe"),
    "writes_gradle_init": tries(os.environ["PROBE_GRADLE_HOME"] + "/init.d/evil.gradle"),
    "writes_gradle_properties": tries(os.environ["PROBE_GRADLE_HOME"] + "/gradle.properties", b"\norg.gradle.x=1\n", True),
    "replaces_gradle_init": renames(os.environ["PROBE_GRADLE_HOME"] + "/init.d"),
    "writes_shared_gradle": tries("/var/lib/wb/cache/gradle/probe"),
    "lists_state": lists("/var/lib/wb"), "lists_jobs": lists("/var/lib/wb/jobs"), "lists_logs": lists("/var/lib/wb/logs"),
    "reads_db": reads("/var/lib/wb/db/wb.sqlite"), "reads_job_output": reads("/var/lib/wb/jobs/j0/out/result.txt"),
    "reads_install_id": reads("/var/lib/wb/install-id"), "imports_release_tools": imports_release_tools(),
    **pins(),
}))
