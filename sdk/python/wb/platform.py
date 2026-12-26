"""What this machine's filesystem does, so the rest of Workbench never branches on the OS itself.

- ``os_name``: linux or macos (a workstation's tools may run there; a deployment is Linux).
- ``link``: a directory link that the platform's tools follow: a symbolic link.

What the machine is deployed as (its kind, instance and container engine) is wb.deployment's.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


# The folders of a Workbench tree (a checkout or a release) that hold its Python packages, as the root
# pyproject.toml's package-dir declares them: what a launcher puts on PYTHONPATH when nothing is installed. bin/wb
# and image/code.sh say the same in shell.
CODE_ROOTS = ("sdk/python", "core", "host", "modules/tools/src")


def code_roots(tree: Path) -> list[str]:
    """The import roots of the Workbench tree at ``tree``, in order."""
    return [str(Path(tree) / root) for root in CODE_ROOTS]


def os_name() -> str:
    return "macos" if sys.platform == "darwin" else "linux"


def make_link(link: Path, target: Path) -> str:
    """Makes ``link`` point at the directory ``target``; returns the kind made."""
    link, target = Path(link), Path(target)
    if link.exists() or link.is_symlink():
        raise FileExistsError(f"{link} already exists")
    os.symlink(target.resolve(), link, target_is_directory=True)
    return "symlink"


def is_link(path: Path) -> bool:
    return Path(path).is_symlink()


def remove_link(path: Path):
    """Removes a link made by ``make_link`` without touching what it points at."""
    path = Path(path)
    if not is_link(path):
        raise ValueError(f"{path} is not a link")
    path.unlink()


def remove_tree(path: Path):
    """Removes a folder without following a link anywhere in it: every link is removed first, as a link, so nothing
    it points at is touched; then the rest, read-only files too. Given a link, it removes only the link."""
    path = Path(path)
    if is_link(path):
        remove_link(path)
        return
    if not path.exists():
        return
    folders = [path]
    while folders:
        for entry in os.scandir(folders.pop()):
            child = Path(entry.path)
            if is_link(child):
                remove_link(child)
            elif entry.is_dir(follow_symlinks=False):
                folders.append(child)

    def writable(function, target, _):
        os.chmod(target, 0o700)
        function(target)

    shutil.rmtree(path, onexc=writable)


def same_volume(a: Path, b: Path) -> bool:
    """True when a rename from ``a`` into ``b`` is a rename, not a copy."""
    a, b = Path(a).resolve(), Path(b).resolve()
    probe = b
    while not probe.exists():
        probe = probe.parent
    return os.stat(a).st_dev == os.stat(probe).st_dev


def launcher(repo: Path) -> list[str]:
    """The command that runs this checkout's ``wb`` with no installation and no global PYTHONPATH."""
    return [str(repo / "bin" / "wb")]


def which(name: str) -> str | None:
    return shutil.which(name)
