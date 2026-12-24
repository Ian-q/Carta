"""CLAUDE.md's "Carta surface" tables must name every CLI subcommand and MCP tool (#189).

CLAUDE.md is the single hand-maintained reference for the CLI and MCP surface; AGENTS.md
and the README point to it. Hand-maintained tables drift, so this test reads the real
surface and fails when a name is missing:

- every subcommand of `carta.cli.build_parser()` has a row in the CLI table, and every
  sub-subcommand (`graph holdout`, `sessions import-claude-mem`, ...) appears in that table
  in backticks with its parent (`` `graph holdout` ``);
- every tool `carta/mcp/server.py` registers (`@mcp_server.tool()` or
  `mcp_server.add_tool(fn)`) has a row in the MCP table, and each of its parameters is
  named in that row.

The server is read with `ast`, not imported, so the test needs neither the `mcp` package
nor a running service. To fix a failure, add the missing name to CLAUDE.md.
"""

import argparse
import ast
import re
from pathlib import Path

import pytest

from carta.cli import build_parser

REPO_ROOT = Path(__file__).resolve().parents[2]
CLAUDE_MD = REPO_ROOT / "CLAUDE.md"
SERVER = REPO_ROOT / "carta" / "mcp" / "server.py"

pytestmark = pytest.mark.skipif(
    not CLAUDE_MD.is_file(), reason="CLAUDE.md not present (installed package, not a checkout)"
)


def _section(text: str, heading_prefix: str) -> str:
    """Return the body of the `### <heading_prefix>...` section, up to the next heading."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("### " + heading_prefix):
            body = []
            for nxt in lines[i + 1:]:
                if nxt.startswith("#"):
                    break
                body.append(nxt)
            return "\n".join(body)
    raise AssertionError(f"CLAUDE.md has no '### {heading_prefix}' section")


def _table_rows(section: str) -> list[str]:
    return [ln for ln in section.splitlines() if ln.startswith("| ") and not ln.startswith("|--")]


def _first_cell(row: str) -> str:
    return row.split("|")[1]


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _cli_surface() -> list[tuple[str, list[str]]]:
    """[(command, [subcommand, ...]), ...] from the real parser."""
    return [(name, sorted(_subparsers(sp))) for name, sp in _subparsers(build_parser()).items()]


def _mcp_tools() -> dict[str, list[str]]:
    """{tool name: [parameter, ...]} for every tool the server registers."""
    tree = ast.parse(SERVER.read_text())
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    registered: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if isinstance(target, ast.Attribute) and target.attr == "tool":
                    registered.append(node.name)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            func = node.value.func
            if isinstance(func, ast.Attribute) and func.attr == "add_tool":
                arg = node.value.args[0]
                if isinstance(arg, ast.Name):
                    registered.append(arg.id)
    return {
        name: [a.arg for a in functions[name].args.args + functions[name].args.kwonlyargs]
        for name in registered
    }


def test_parser_and_server_are_read():
    """Guard the guards: an empty surface would make every check below pass vacuously."""
    commands = dict(_cli_surface())
    assert {"search", "embed", "graph", "sessions"} <= set(commands)
    assert "holdout" in commands["graph"]
    assert len(_mcp_tools()) >= 7
    assert "carta_search" in _mcp_tools() and "carta_focus" in _mcp_tools()


def test_every_cli_command_has_a_row():
    rows = _table_rows(_section(CLAUDE_MD.read_text(), "CLI"))
    first_cells = " ".join(_first_cell(r) for r in rows)
    missing = [cmd for cmd, _ in _cli_surface() if f"`{cmd}`" not in first_cells]
    assert not missing, f"CLAUDE.md CLI table has no row for: {missing}"


def test_every_cli_subcommand_is_named():
    table = "\n".join(_table_rows(_section(CLAUDE_MD.read_text(), "CLI")))
    missing = [
        f"{cmd} {sub}"
        for cmd, subs in _cli_surface()
        for sub in subs
        if not re.search(r"`" + re.escape(f"{cmd} {sub}") + r"(?![\w-])", table)
    ]
    assert not missing, f"CLAUDE.md CLI table does not name (as `cmd sub`): {missing}"


def test_every_mcp_tool_and_parameter_is_listed():
    rows = _table_rows(_section(CLAUDE_MD.read_text(), "MCP"))
    by_tool = {}
    for row in rows:
        m = re.search(r"`(carta_\w+)`", _first_cell(row))
        if m:
            by_tool[m.group(1)] = row
    problems = []
    for tool, params in _mcp_tools().items():
        row = by_tool.get(tool)
        if row is None:
            problems.append(f"{tool}: no row")
            continue
        problems += [f"{tool}: parameter {p!r} not named" for p in params if f"`{p}`" not in row]
    assert not problems, "CLAUDE.md MCP table is out of date:\n" + "\n".join(problems)


def test_no_mcp_row_for_a_tool_that_does_not_exist():
    rows = _table_rows(_section(CLAUDE_MD.read_text(), "MCP"))
    listed = {m.group(1) for r in rows if (m := re.search(r"`(carta_\w+)`", _first_cell(r)))}
    stale = listed - set(_mcp_tools())
    assert not stale, f"CLAUDE.md MCP table lists tools the server does not register: {stale}"
