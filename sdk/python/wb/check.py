"""What ``wb check`` runs where: the container checks it was asked for go to ci.run, the host checks to ci.host-run.

A host check (``on = "host"``, or ``gpu = true``) never runs in the container. Named checks and workflows (``all``
names every check) are expanded by the commit's own project.toml, with what they need, and split: the host checks
among them run on the host, the rest in the container. When none of them is a host check, the names go to ci.run as
given. With no names ``wb check`` runs the gate: ci.run as it always has, and ci.host-run for the host checks the gate
lists.

A commit with no project.toml has no checks to run: ci.run refuses it and says so.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path


def gate(workspace, project, commit: str) -> dict[str, list[str]]:
    """The gate list of ``commit`` by where each check runs: ``{"container": [...], "host": [...]}``. Both empty when
    there is no jobs file to read (ci.run then says what is wrong)."""
    actions = workspace.engine()
    with tempfile.TemporaryDirectory(prefix="wb-check-") as scratch:
        try:
            config = workspace.config_at(project, commit, Path(scratch))
            if config is None:
                return {"container": [], "host": []}
            required = list(config.required())
        except actions.ToolError:
            return {"container": [], "host": []}
        host = [name for name in required if actions.on_host(config.jobs.get(name) or {})]
    return {"container": [name for name in required if name not in host], "host": host}


def split(workspace, project, commit: str, names: list[str]) -> dict[str, list[str]]:
    """``{"container": [...], "host": [...]}`` for ``names`` at ``commit``. Without a jobs file to read, or with a
    name it does not know, everything goes to ci.run, which says what is wrong. No names is the gate: nothing named
    when it lists no host check (ci.run runs the gate when it is given no name), else both halves by name."""
    names = [str(name) for name in names]
    if not names:
        listed = gate(workspace, project, commit)
        return listed if listed["host"] else {"container": [], "host": []}
    actions = workspace.engine()
    with tempfile.TemporaryDirectory(prefix="wb-check-") as scratch:
        try:
            config = workspace.config_at(project, commit, Path(scratch))
        except actions.ToolError:
            config = None
        if config is None:
            return {"container": names, "host": []}
        try:
            ordered = actions.resolve(config, names)
        except actions.ToolError:
            return {"container": names, "host": []}
        jobs = config.jobs
    host = [name for name in ordered if actions.on_host(jobs[name])]
    if not host:
        return {"container": names, "host": []}
    return {"container": [name for name in ordered if name not in host], "host": host}


def host_by_tree(workspace, project, commit: str) -> list[str]:
    """The host checks ``commit`` declares whose pass is for a whole tree (they name no ``inputs``). Only a pass
    recorded for the commit's own tree stands for one of these, so ci.status answers whether it ran. A host check keyed
    by its input files may stand on a pass another tree earned, which ci.status does not say, and is left out."""
    actions = workspace.engine()
    with tempfile.TemporaryDirectory(prefix="wb-check-") as scratch:
        try:
            config = workspace.config_at(project, commit, Path(scratch))
        except actions.ToolError:
            return []
        if config is None:
            return []
        return [name for name, job in config.jobs.items() if actions.on_host(job) and not job.get("inputs")]


def _env() -> dict:
    return {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}


def _carries(repo: Path, commit: str, name: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{commit}:{name}"], cwd=repo, capture_output=True,
                          env=_env()).returncode == 0
