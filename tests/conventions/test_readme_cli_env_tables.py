"""README tables for commands and environment variables match the code."""

from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

import pytest

from ghdag.cli.main import _build_parser
from ghdag.config.env import MOVED_ENV

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")

COMMANDS = "### Commands"
ENVIRONMENT = "### Environment variables"
TASK_ENV = "### Task environment"
MOVED = "### Moved environment variables"

ENV_SOURCE = "src/ghdag/config/env.py"
TASK_SOURCES = (
    "src/ghdag/dag/task_launcher.py",
    "src/ghdag/dag/_process_host.py",
    "src/ghdag/dag/redo_manager.py",
)

_SPAN = re.compile(r"`([^`\n]+)`")
_VAR = re.compile(r"[A-Z][A-Z0-9_]*[A-Z0-9]")
_COMMAND = re.compile(r"ghdag((?: [a-z][a-z0-9-]*)+)")
_GHDAG_VAR = re.compile(r"(?<![A-Za-z0-9_])GHDAG_[A-Z0-9_]*[A-Z0-9](?![A-Za-z0-9_])")


def _split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def readme_table_first_column(readme: str, heading: str) -> list[str]:
    lines = readme.splitlines()
    try:
        start = lines.index(heading)
    except ValueError:
        raise AssertionError(f"README has no heading {heading!r}") from None
    cells: list[str] = []
    in_table = False
    for line in lines[start + 1 :]:
        if line.startswith("#"):
            break
        if line.lstrip().startswith("|"):
            in_table = True
            cells.append(_split_row(line)[0])
        elif in_table:
            break
    # drop the header row and the separator row
    return [c for c in cells[2:]]


def cell_names(cells: list[str], pattern: re.Pattern[str]) -> set[str]:
    names: set[str] = set()
    for cell in cells:
        for span in _SPAN.findall(cell):
            if pattern.fullmatch(span):
                names.add(span)
    return names


def leaf_commands(parser: argparse.ArgumentParser, prefix: str = "") -> set[str]:
    subs = [
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    ]
    if not subs:
        return {prefix} if prefix else set()
    found: set[str] = set()
    for action in subs:
        for name, child in action.choices.items():
            found |= leaf_commands(child, f"{prefix} {name}".strip())
    return found


def readme_commands(readme: str) -> set[str]:
    names: set[str] = set()
    for cell in readme_table_first_column(readme, COMMANDS):
        for span in _SPAN.findall(cell):
            m = _COMMAND.fullmatch(span) or _COMMAND.match(span)
            if m:
                names.add(m.group(1).strip())
    return names


def _is_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _str_const(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def env_reads(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        name: str | None = None
        if isinstance(node, ast.Call) and node.args:
            f = node.func
            if isinstance(f, ast.Attribute) and (
                (f.attr in {"get", "pop"} and _is_environ(f.value))
                or (f.attr == "getenv" and isinstance(f.value, ast.Name) and f.value.id == "os")
            ):
                name = _str_const(node.args[0])
        elif isinstance(node, ast.Subscript) and _is_environ(node.value):
            name = _str_const(node.slice)
        elif isinstance(node, ast.Compare) and len(node.ops) == 1:
            if isinstance(node.ops[0], (ast.In, ast.NotIn)) and _is_environ(node.comparators[0]):
                name = _str_const(node.left)
        if name is not None:
            names.add(name)
    return names


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                ids.add(id(body[0].value))
    return ids


def task_env_names(sources: dict[str, str]) -> set[str]:
    names: set[str] = set()
    for path, source in sources.items():
        tree = ast.parse(source)
        if Path(path).name == "redo_manager.py":
            for node in tree.body:
                if not isinstance(node, ast.Assign):
                    continue
                value = _str_const(node.value)
                if value is None:
                    continue
                if any(isinstance(t, ast.Name) and t.id.startswith("ENV_") for t in node.targets):
                    names.update(_GHDAG_VAR.findall(value))
            continue
        skip = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in skip
            ):
                names.update(_GHDAG_VAR.findall(node.value))
    return names


def table_diff(code: set[str], table: set[str], section: str, source: str) -> list[str]:
    msgs = [
        f"{n}: set/read in {source} but missing from README section '{section}'; add a row"
        for n in code - table
    ]
    msgs += [
        f"{n}: listed in README section '{section}' but not found in {source}; "
        "remove the row or fix the code"
        for n in table - code
    ]
    return sorted(msgs)


def command_diff(code: set[str], readme: str) -> list[str]:
    return sorted(
        f"ghdag {c}: registered in the parser but missing from README section "
        f"'{COMMANDS}'; add a row under {COMMANDS}"
        for c in code - readme_commands(readme)
    )


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _table_names(readme: str, heading: str) -> set[str]:
    return cell_names(readme_table_first_column(readme, heading), _VAR)


def _task_sources() -> dict[str, str]:
    return {p: _read(p) for p in TASK_SOURCES}


# (heading, code-side names, source label)
def _env_cases() -> list[tuple[str, set[str], str]]:
    return [
        (ENVIRONMENT, env_reads(_read(ENV_SOURCE)), ENV_SOURCE),
        (MOVED, set(MOVED_ENV), "MOVED_ENV"),
        (TASK_ENV, task_env_names(_task_sources()), ", ".join(TASK_SOURCES)),
    ]


def test_every_leaf_command_has_a_commands_row() -> None:
    assert command_diff(leaf_commands(_build_parser()), README) == []


def test_environment_variables_table_matches_env_reads() -> None:
    code = env_reads(_read(ENV_SOURCE))
    assert table_diff(code, _table_names(README, ENVIRONMENT), ENVIRONMENT, ENV_SOURCE) == []


def test_moved_environment_variables_table_matches_moved_env() -> None:
    assert table_diff(set(MOVED_ENV), _table_names(README, MOVED), MOVED, "MOVED_ENV") == []


def test_task_environment_table_matches_launch_code() -> None:
    code = task_env_names(_task_sources())
    assert table_diff(code, _table_names(README, TASK_ENV), TASK_ENV, ", ".join(TASK_SOURCES)) == []


def test_sources_and_tables_are_not_empty() -> None:
    assert readme_commands(README)
    for heading, code, _ in _env_cases():
        assert _table_names(README, heading), heading
        assert code, heading
    assert leaf_commands(_build_parser())
    with pytest.raises(AssertionError, match="### Nope"):
        readme_table_first_column(README, "### Nope")


def test_missing_command_row_is_reported() -> None:
    msgs = command_diff(leaf_commands(_build_parser()) | {"frobnicate"}, README)
    assert len(msgs) == 1
    assert "frobnicate" in msgs[0] and COMMANDS in msgs[0]


def test_missing_variable_row_is_reported() -> None:
    for heading, code, source in _env_cases():
        msgs = table_diff(code | {"GHDAG_FROBNICATE"}, _table_names(README, heading), heading, source)
        assert len(msgs) == 1
        assert "GHDAG_FROBNICATE" in msgs[0] and heading in msgs[0]


def test_stale_variable_row_is_reported() -> None:
    row = "| `GHDAG_STALE` | x | x | x |"
    for heading, code, source in _env_cases():
        lines = README.splitlines()
        start = lines.index(heading)
        last = start
        in_table = False
        for i in range(start + 1, len(lines)):
            if lines[i].startswith("#"):
                break
            if lines[i].lstrip().startswith("|"):
                in_table = True
                last = i
            elif in_table:
                break
        lines.insert(last + 1, row)
        patched = "\n".join(lines)
        msgs = table_diff(code, _table_names(patched, heading), heading, source)
        assert len(msgs) == 1
        assert "GHDAG_STALE" in msgs[0] and heading in msgs[0]


def test_collectors_ignore_docstrings_comments_and_prefixes() -> None:
    snippet = '''"""Mentions GHDAG_DOC."""
# GHDAG_COMMENT
P = "GHDAG_REDO_"
s = 'export GHDAG_X="1"'
'''
    assert task_env_names({"task_launcher.py": snippet}) == {"GHDAG_X"}
    redo = 'ENV_PREFIX = "GHDAG_REDO_"\nENV_A = "GHDAG_REDO_A"\nOTHER = "GHDAG_NO"\n'
    assert task_env_names({"redo_manager.py": redo}) == {"GHDAG_REDO_A"}
    env = (
        'import os\nos.environ.get("A")\nos.environ["B"]\n'
        '"C" in os.environ\nn in os.environ\n'
    )
    assert env_reads(env) == {"A", "B", "C"}
