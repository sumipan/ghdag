"""Operations table stays aligned with CLI leaf commands and MCP tools."""

from __future__ import annotations

import argparse

import pytest

from ghdag.cli.main import _build_parser
from ghdag.config.env import resolve_runtime_paths
from ghdag.mcp.tools import McpRuntime, McpToolRegistry
from ghdag.operations import OPERATIONS, Operation, mcp_operations
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue


def _iter_leaf_paths(
    parser: argparse.ArgumentParser,
    prefix: tuple[str, ...] = (),
) -> list[tuple[str, ...]]:
    paths: list[tuple[str, ...]] = []
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, subparser in action.choices.items():
            segment = prefix + (name,)
            if any(
                isinstance(a, argparse._SubParsersAction) for a in subparser._actions
            ):
                paths.extend(_iter_leaf_paths(subparser, segment))
            else:
                paths.append(segment)
    return paths


def test_cli_leaf_commands_match_operations_table() -> None:
    parser_paths = set(_iter_leaf_paths(_build_parser()))
    table_paths = {op.cli_path for op in OPERATIONS if op.cli_path is not None}
    missing = sorted(parser_paths - table_paths)
    extra = sorted(table_paths - parser_paths)
    assert not missing and not extra, (
        f"CLI/parser vs operations table mismatch: "
        f"missing from table {missing}; extra in table {extra}"
    )


def _check_row(op: Operation, names: set[str], cli_paths: set, mcp_tools: set) -> None:
    assert op.cli_path is not None or op.mcp_tool is not None
    assert op.name not in names, f"duplicate operation name: {op.name!r}"
    names.add(op.name)
    if op.cli_path is not None:
        assert op.cli_path not in cli_paths, f"duplicate cli_path: {op.cli_path!r}"
        cli_paths.add(op.cli_path)
    else:
        assert op.no_cli_reason
    if op.mcp_tool is not None:
        assert op.mcp_tool not in mcp_tools, f"duplicate mcp_tool: {op.mcp_tool!r}"
        mcp_tools.add(op.mcp_tool)
        assert op.mcp_description
    else:
        assert op.not_exposed_reason


def test_operations_table_rows_are_consistent() -> None:
    names: set[str] = set()
    cli_paths: set[tuple[str, ...]] = set()
    mcp_tools: set[str] = set()
    for op in OPERATIONS:
        _check_row(op, names, cli_paths, mcp_tools)


def test_row_without_cli_and_reason_fails_check() -> None:
    op = Operation(name="x", cli_path=None, mcp_tool="t", mcp_description="d")
    with pytest.raises(AssertionError):
        _check_row(op, set(), set(), set())


def test_mcp_registry_serves_table_tools(tmp_path) -> None:
    root = tmp_path
    exec_jsonl = root / "exec.jsonl"
    paths = resolve_runtime_paths(exec_jsonl)
    task_queue = TaskQueue(
        state_dir=root / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=str(paths.queue_dir),
    )
    runtime = McpRuntime(
        task_queue=task_queue,
        queue_dir=str(paths.queue_dir),
        done_dir=paths.done_dir,
        running_dir=paths.running_dir,
        repo_root=root,
    )
    registry = McpToolRegistry(runtime)
    expected_names = [op.mcp_tool for op in mcp_operations()]
    assert [t["name"] for t in registry.list_tools()] == expected_names
    with pytest.raises(KeyError):
        registry.call_tool("no_such_tool", {})