"""Public ``ghdag.mcp.McpServer`` surface: export, instructions, tool errors."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

import ghdag.mcp
from ghdag.config.env import resolve_runtime_paths
from ghdag.core.exceptions import ConfigError
from ghdag.mcp import McpServer
from ghdag.mcp.tools import McpRuntime, McpToolRegistry
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue


class _Registry:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def list_tools(self) -> list[dict[str, Any]]:
        return []

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        raise self._exc


class _ValueRegistry:
    def __init__(self, value: Any) -> None:
        self._value = value

    def list_tools(self) -> list[dict[str, Any]]:
        return []

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> Any:
        return self._value


def _call(server: McpServer, name: str, arguments: dict[str, Any] | None = None) -> dict:
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
    )
    assert reply is not None
    return reply


def _real_registry(tmp_path) -> McpToolRegistry:
    exec_jsonl = tmp_path / "exec.jsonl"
    paths = resolve_runtime_paths(exec_jsonl)
    task_queue = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=str(paths.queue_dir),
    )
    runtime = McpRuntime(
        task_queue=task_queue,
        queue_dir=str(paths.queue_dir),
        done_dir=paths.done_dir,
        running_dir=paths.running_dir,
        repo_root=tmp_path,
        read_paths=frozenset({"note.txt"}),
    )
    return McpToolRegistry(runtime)


def test_public_export() -> None:
    assert "McpServer" in ghdag.mcp.__all__


def test_initialize_instructions() -> None:
    req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    with_instr = McpServer(_Registry(RuntimeError("x")), instructions="use ghdag_status")
    assert with_instr.handle(req)["result"]["instructions"] == "use ghdag_status"
    plain = McpServer(_Registry(RuntimeError("x")))
    assert "instructions" not in plain.handle(req)["result"]


def test_generic_exception_becomes_error_result() -> None:
    reply = _call(McpServer(_Registry(RuntimeError("boom"))), "t")
    assert "error" not in reply
    result = reply["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith("error[TOOL_FAILED]: RuntimeError: boom")
    assert result["structuredContent"]["code"] == "TOOL_FAILED"


def test_foreign_key_error_is_not_unknown_tool() -> None:
    reply = _call(McpServer(_Registry(KeyError("other"))), "t")
    assert "error" not in reply
    assert reply["result"]["isError"] is True


def test_ghdag_error_shape_unchanged() -> None:
    exc = ConfigError("bad", code="X", hint="h")
    result = _call(McpServer(_Registry(exc)), "t")["result"]
    assert result["content"][0]["text"] == "error[X]: bad\nhint: h"
    assert result["structuredContent"] == exc.to_dict()
    assert result["isError"] is True


@pytest.mark.parametrize("value", [[{"a": 1}, 2], []])
def test_list_result_has_no_structured_content(value: Any) -> None:
    result = _call(McpServer(_ValueRegistry(value)), "t")["result"]
    assert "structuredContent" not in result
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == value


def test_dict_result_keeps_structured_content() -> None:
    value = {"a": 1, "b": "é"}
    result = _call(McpServer(_ValueRegistry(value)), "t")["result"]
    assert result["structuredContent"] == value
    assert result["isError"] is False
    assert result["content"][0]["text"] == json.dumps(value, ensure_ascii=False)


def test_unknown_tool_is_jsonrpc_error(tmp_path) -> None:
    reply = _call(McpServer(_real_registry(tmp_path)), "no_such_tool")
    assert reply["error"]["code"] == -32602


def test_builtin_tool_success_payloads_unchanged(tmp_path) -> None:
    registry = _real_registry(tmp_path)
    server = McpServer(registry)
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")

    read = _call(server, "ghdag_read", {"path": "note.txt"})["result"]
    assert read["isError"] is False
    assert read["structuredContent"] == {
        "path": "note.txt",
        "content": "hello",
        "truncated": False,
        "reason": None,
    }

    args = {"uuids": [str(uuid.uuid4())]}
    status = _call(server, "ghdag_status", args)["result"]
    assert status["isError"] is False
    assert status["structuredContent"] == registry.call_tool("ghdag_status", args)
