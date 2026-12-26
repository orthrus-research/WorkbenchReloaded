"""Path translation between the caller's host paths and the container's mounts (spec 4.3).

Callers pass absolute POSIX paths: a host path under a root (``/srv/work/x``) or the container path it is mounted at
(``/mnt/work/x``). Each maps to the root it falls under; a path under no root is refused. Results report host paths.
On Linux the two spellings look alike, so a root's host folder is tried first, then its mount.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass

from .settings import Root


class PathError(Exception):
    """A path no root takes as asked. ``fix`` says what to do instead."""

    def __init__(self, message: str, fix: str = "add a root under [paths.roots]"):
        super().__init__(message)
        self.fix = fix


def under(path: str, root: str) -> str | None:
    """The relative part of ``path`` under ``root``, or None."""
    p, r = posixpath.normpath(path), posixpath.normpath(root)
    if p == r:
        return ""
    prefix = r if r.endswith("/") else r + "/"
    return p[len(prefix):] if p.startswith(prefix) else None


@dataclass
class Resolved:
    container: str
    root: Root
    relative: str


class PathMap:
    def __init__(self, roots: list[Root]):
        self.roots = roots

    def resolve(self, value: str, *, need_write: bool = False) -> Resolved:
        if not isinstance(value, str) or not value:
            raise PathError("expected a path")
        if not value.startswith("/"):
            raise PathError(f"{value!r} is not an absolute POSIX path; pass one")
        if ".." in value.split("/"):
            raise PathError(f"{value!r} names a parent folder (..); pass the path it means")
        for root in sorted(self.roots, key=lambda r: -len(r.host)):
            relative = under(value, root.host)
            if relative is None:
                relative = under(value, root.container)
            if relative is None:
                continue
            if need_write and root.mode != "rw":
                writable = [r for r in self.roots if r.mode == "rw"]
                named = ", ".join(f"{r.host} ({r.name})" for r in writable)
                raise PathError(f"{value!r} is under root {root.name}, which is read-only"
                                + (f"; write under {named}" if writable else ""),
                                fix=f"give a folder under {named}" if writable else
                                "add a read-write root under [paths.roots]")
            container = posixpath.join(root.container, relative) if relative else root.container
            return Resolved(container=container, root=root, relative=relative)
        raise PathError(f"{value!r} is under no configured root (see [paths.roots]; "
                        f"{'roots: ' + ', '.join(r.name for r in self.roots) if self.roots else 'none configured'})")

    def to_host(self, container_path: str) -> str:
        """The host path of a container path; unchanged if under no root."""
        for root in sorted(self.roots, key=lambda r: -len(r.container)):
            relative = under(container_path, root.container)
            if relative is not None:
                return posixpath.join(root.host, relative) if relative else root.host
        return container_path
