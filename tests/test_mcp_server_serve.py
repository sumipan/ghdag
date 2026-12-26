"""``McpServer.serve`` read and write loop over in-memory streams."""

from __future__ import annotations

import io
import json

from ghdag.mcp.server import McpServer


class _NoTools:
    def list_tools(self):
        return []

    def call_tool(self, name, arguments):
        raise KeyError(name)


def _serve(*lines: str) -> list[dict]:
    stdin = io.StringIO("".join(line + "\n" for line in lines))
    stdout = io.StringIO()
    McpServer(_NoTools()).serve(stdin, stdout)
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


def _req(method: str, **extra) -> str:
    return json.dumps({"jsonrpc": "2.0", "method": method, **extra})


def test_invalid_json_gets_parse_error_with_null_id():
    (reply,) = _serve("{not json")
    assert reply["error"]["code"] == -32700
    assert reply["id"] is None


def test_blank_lines_get_no_reply():
    assert _serve("", "   ", "\t") == []


def test_non_object_json_gets_invalid_request():
    (reply,) = _serve("[1]")
    assert reply["error"]["code"] == -32600


def test_notification_gets_no_reply():
    assert _serve(_req("ping")) == []


def test_unknown_method_gets_method_not_found_with_request_id():
    (reply,) = _serve(_req("no/such", id=7))
    assert reply["error"]["code"] == -32601
    assert reply["id"] == 7


def test_ping_after_broken_line_is_answered_in_order():
    first, second = _serve("{broken", _req("ping", id=3))
    assert first["error"]["code"] == -32700
    assert second["id"] == 3
    assert second["result"] == {}
