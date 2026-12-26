"""The command tables of README.md and docs/commands.md, generated from the module manifests
(modules/*/wb_*/module.toml): each module's summary and command names, and each command's summary and where it runs.
A command a manifest leaves out of listings (``listed = false``, or ``internal`` to its owner) is in none of those
tables but in one Plumbing table at the end of docs/commands.md. A command filed under a primary name of another prefix
(``primary = "store.verify"``) is listed in that prefix's section (store, set), which names its owning module; a
former name a submit may still use (``aliases``) is shown beside it. A module with no commands of its own has no row.
And the start skill's list of the verbs the MCP ``cli`` tool runs, from ``wb.mcp.CLI_VERBS``, the one list the
server's instructions and the tool's description name too, so the skill cannot teach another set.

    python tools/command_tables.py            rewrite the generated sections
    python tools/command_tables.py --check    exit 1, naming each file, when a section differs from the manifests

A generated section lies between a begin and an end marker line; everything outside them is hand-written and kept.
A hand edit inside a section, or a command added to a manifest without running this, fails the check (and the test
that runs it)."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BEGIN = "<!-- begin generated {name}: python tools/command_tables.py writes this {what} -->"
END = "<!-- end generated {name} -->"
WHAT = {"cli-verbs": "list from wb.mcp.CLI_VERBS"}  # what writes a section, where it is not the manifests' table
RUNS_ON = {"container": "container", "host": "host"}


def manifests(repo: Path = REPO) -> list[dict]:
    """Every module's manifest, by module name."""
    found = []
    for path in sorted(repo.glob("modules/*/wb_*/module.toml")):
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        found.append({"name": data["module"]["name"], "summary": data["module"].get("summary", ""),
                      "commands": data.get("command") or [], "path": path.relative_to(repo).as_posix()})
    return sorted(found, key=lambda m: m["name"])


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def listed(command: dict) -> bool:
    """Whether listings show the command: not ``listed = false``, and nobody's plumbing (``internal``)."""
    return command.get("listed", True) is not False and not command.get("internal")


# What a prefix that no module owns holds: commands filed there by their primary name (store.verify), each owned by
# the module its section names.
GROUPS = {"store": "The Store's commands: what it keeps, checked, refilled, carried and fetched.",
          "set": "The Set's commands: a landing and what it would reach, plumbing of wb land."}


def full(module: dict, command: dict) -> str:
    """The name a command is filed and run under: its primary name, else ``<module>.<name>``."""
    return command.get("primary") or f"{module['name']}.{command['name']}"


def sections(found: list[dict]) -> list[dict]:
    """The listing's sections in name order: each module with the commands filed under its own name, and each prefix
    another module files commands under (store, set), with ``owners`` naming those modules. A module with no
    commands of its own (tools: the engine and its adapter, no commands) has none."""
    out: dict[str, dict] = {}
    for module in found:
        own = [c for c in module["commands"] if full(module, c).partition(".")[0] == module["name"]]
        if own:
            out[module["name"]] = {**module, "commands": [(module, c) for c in own], "owners": []}
        for command in module["commands"]:
            prefix = full(module, command).partition(".")[0]
            if prefix == module["name"]:
                continue
            group = out.setdefault(prefix, {"name": prefix, "summary": GROUPS.get(prefix, ""), "commands": [],
                                            "owners": [], "path": ""})
            group["commands"].append((module, command))
            if module["name"] not in group["owners"]:
                group["owners"].append(module["name"])
    return [out[name] for name in sorted(out)]


def _owned(section: dict) -> str:
    """What a section is: its summary, and its manifest or the modules whose commands it holds."""
    if not section["owners"]:
        return f"{_cell(section['summary'])} ({section['path']})"
    owners = ", ".join(f"`{name}`" for name in section["owners"])
    return f"{_cell(section['summary'])} Each is a command of {owners}, filed under `{section['name']}.`."


def modules_table(found: list[dict]) -> str:
    lines = ["| Module | What it does | Commands |", "|---|---|---|"]
    for section in sections(found):
        names = ", ".join(f"`{full(m, c).partition('.')[2]}`" for m, c in section["commands"] if listed(c)) \
            or "none listed (plumbing: docs/commands.md)"
        what = _cell(section["summary"]) if not section["owners"] else \
            f"{_cell(section['summary'])} Commands of {', '.join(f'`{o}`' for o in section['owners'])}."
        lines.append(f"| `{section['name']}` | {what} | {names} |")
    return "\n".join(lines)


def _row(module: dict, command: dict) -> str:
    where = ", ".join(RUNS_ON.get(m, m) for m in command.get("runs_on") or ["container"])
    former = [a for a in command.get("aliases") or [] if a != full(module, command)]
    also = f" Also as {', '.join(f'`{a}`' for a in former)}, a former name." if former else ""
    if command.get("primary"):
        also = f" A command of `{module['name']}`." + also
    owner = command.get("internal")
    if owner:
        owner = owner if "." in owner else f"wb {owner}"
        also += f" Plumbing of `{owner}`, refused from anywhere else."
    return f"| `{full(module, command)}` | {where} | {_cell(command.get('summary', ''))}{also} |"


def commands_table(found: list[dict]) -> str:
    parts = []
    for section in sections(found):
        parts.append(f"### `{section['name']}`\n\n{_owned(section)}\n")
        shown = [(m, c) for m, c in section["commands"] if listed(c)]
        if not shown:
            parts.append("Its commands are plumbing: see [Plumbing](#plumbing).\n")
            continue
        rows = ["| Command | Runs on | Summary |", "|---|---|---|"]
        rows += [_row(module, command) for module, command in shown]
        parts.append("\n".join(rows) + "\n")
    return "\n".join(parts).rstrip("\n")


def plumbing_table(found: list[dict]) -> str:
    rows = ["| Command | Runs on | Summary |", "|---|---|---|"]
    rows += [_row(module, command) for section in sections(found) for module, command in section["commands"]
             if not listed(command)]
    return "\n".join(rows) if len(rows) > 2 else "No command is unlisted."


def cli_verbs(found: list[dict]) -> str:
    """The verbs the MCP ``cli`` tool runs, as the start skill names them."""
    sys.path.insert(0, str(REPO / "sdk" / "python"))
    try:
        from wb import mcp
    finally:
        sys.path.pop(0)
    return ", ".join(f"`{verb}`" for verb in mcp.CLI_VERBS) + "."


SECTIONS = {
    "README.md": {"modules": modules_table},
    "docs/commands.md": {"commands": commands_table, "plumbing": plumbing_table},
    "sdk/python/wb/skills/start/SKILL.md": {"cli-verbs": cli_verbs},
}


def render(text: str, name: str, body: str, file: str) -> str:
    begin = BEGIN.format(name=name, what=WHAT.get(name, "table from the module manifests"))
    end = END.format(name=name)
    if begin not in text or end not in text:
        raise SystemExit(f"{file}: no generated section {name} (its marker lines are missing)")
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    return f"{head}{begin}\n{body}\n{end}{tail}"


def expected(repo: Path = REPO) -> dict[str, str]:
    """Each file's text with its sections as the manifests make them."""
    found = manifests(repo)
    out = {}
    for file, sections in SECTIONS.items():
        text = (repo / file).read_text(encoding="utf-8")
        for name, make in sections.items():
            text = render(text, name, make(found), file)
        out[file] = text
    return out


def stale(repo: Path = REPO) -> list[str]:
    return [file for file, text in expected(repo).items() if (repo / file).read_text(encoding="utf-8") != text]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write or check the command tables generated from the manifests.")
    parser.add_argument("--check", action="store_true", help="change nothing; exit 1 when a table is stale")
    args = parser.parse_args(argv)
    if args.check:
        files = stale()
        for file in files:
            print(f"{file}: its command table differs from the module manifests; run python tools/command_tables.py")
        if not files:
            print("command tables match the manifests")
        return 1 if files else 0
    for file, text in expected().items():
        (REPO / file).write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {', '.join(SECTIONS)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
