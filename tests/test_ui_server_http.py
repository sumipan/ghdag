"""HTTP-level tests for ghdag.ui.server against a real 127.0.0.1 server."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from ghdag.ui.server import _Handler

UUID_A = "aaaaaaaa-0000-0000-0000-000000000001"
UUID_B = "bbbbbbbb-0000-0000-0000-000000000002"
UUID_C = "cccccccc-0000-0000-0000-000000000003"

CMDS = {
    UUID_A: "cat jobs/20260101000000-order-a.md | run",
    UUID_B: "cat jobs/20260102000000-order-b.md | run",
    UUID_C: "cat jobs/20260103000000-order-c.md | run",
}
TOOL = "Edit"
TOOL_PATH = "/tmp/some/file.py"


@pytest.fixture
def served(tmp_path):
    jobs = tmp_path / "jobs"
    for sub in ("done", "running", "events"):
        (jobs / sub).mkdir(parents=True)
    records = [
        {"uuid": UUID_C, "command": CMDS[UUID_C], "depends": [UUID_B]},
        {"uuid": UUID_A, "command": CMDS[UUID_A], "depends": []},
        {"uuid": UUID_B, "command": CMDS[UUID_B], "depends": [UUID_A]},
    ]
    (jobs / "exec.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8",
    )
    (jobs / "done" / UUID_A).write_text("0", encoding="utf-8")
    (jobs / "running" / f"{UUID_B}.json").write_text("{}", encoding="utf-8")
    events = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": TOOL, "input": {"file_path": TOOL_PATH}},
        ]}},
    ]
    (jobs / "events" / f"{UUID_B}.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8",
    )

    class Handler(_Handler):
        repo_root = tmp_path
        poll_interval = 0.05
        max_visible = 30
        github_base_url = None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", Handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def base_url(served):
    return served[0]


def _get_json(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def _post(base, path, body, *, content_type="application/json", headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method="POST")
    req.add_header("Content-Type", content_type)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code


def test_api_rows_returns_all_rows(base_url):
    status, rows = _get_json(base_url + "/api/rows")
    assert status == 200
    assert isinstance(rows, list)
    assert {r["uuid"] for r in rows} == {UUID_A, UUID_B, UUID_C}
    assert all("state_id" in r and "cmd_preview" in r for r in rows)


def test_api_rows_max_visible(base_url):
    _, rows = _get_json(base_url + "/api/rows?max_visible=1")
    assert len(rows) == 1


def test_api_rows_invalid_max_visible_falls_back_to_default(base_url):
    _, rows = _get_json(base_url + "/api/rows?max_visible=x")
    assert len(rows) == 3


def test_stop_running_creates_cancel_file(base_url, tmp_path):
    assert _post(base_url, "/api/stop", {"uuid": UUID_B}) == 200
    assert (tmp_path / "jobs" / "cancel" / UUID_B).exists()


def test_stop_not_running_returns_404(base_url, tmp_path):
    assert _post(base_url, "/api/stop", {"uuid": UUID_A}) == 404
    assert not (tmp_path / "jobs" / "cancel" / UUID_A).exists()


def test_retry_removes_done_marker_once(base_url, tmp_path):
    done = tmp_path / "jobs" / "done" / UUID_A
    assert _post(base_url, "/api/retry", {"uuid": UUID_A}) == 200
    assert not done.exists()
    assert _post(base_url, "/api/retry", {"uuid": UUID_A}) == 404


@pytest.mark.parametrize("path", ["/api/stop", "/api/retry"])
def test_missing_uuid_returns_400(base_url, path):
    assert _post(base_url, path, {}) == 400


def test_foreign_origin_is_forbidden(base_url, tmp_path):
    status = _post(base_url, "/api/stop", {"uuid": UUID_B},
                   headers={"Origin": "http://other.invalid"})
    assert status == 403
    assert not (tmp_path / "jobs" / "cancel" / UUID_B).exists()


def test_non_json_content_type_is_rejected(base_url):
    status = _post(base_url, "/api/stop", b'{"uuid": "%s"}' % UUID_B.encode(),
                   content_type="text/plain")
    assert status == 415


def test_stream_first_event_includes_progress(base_url):
    resp = urllib.request.urlopen(base_url + "/api/stream", timeout=5)
    try:
        line = b""
        while not line.startswith(b"data:"):
            line = resp.readline()
            assert line, "stream closed before any data line"
    finally:
        resp.close()
    rows = json.loads(line[len(b"data:"):].decode("utf-8"))
    by = {r["uuid"]: r for r in rows}
    assert by[UUID_B]["progress"]["tool"] == TOOL
    assert by[UUID_B]["progress"]["path"] == TOOL_PATH


def test_api_rows_state_filter_and_unknown_route(base_url):
    _, rows = _get_json(base_url + "/api/rows?state=running")
    assert [r["uuid"] for r in rows] == [UUID_B]
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(base_url + "/nope", timeout=5)
    exc.value.close()
    assert exc.value.code == 404
    assert _post(base_url, "/nope", {}) == 404


def _post_with_host(base, path, body, host, extra=None):
    """POST with an explicit Host header (urllib keeps a caller-set Host)."""
    return _post(base, path, body, headers={"Host": host, **(extra or {})})


@pytest.mark.parametrize("with_origin", [True, False])
def test_foreign_host_retry_is_forbidden(base_url, tmp_path, with_origin):
    done = tmp_path / "jobs" / "done" / UUID_A
    extra = {"Origin": "http://evil.example:8080"} if with_origin else None
    status = _post_with_host(base_url, "/api/retry", {"uuid": UUID_A},
                             "evil.example:8080", extra)
    assert status == 403
    assert done.exists()


@pytest.mark.parametrize("with_origin", [True, False])
def test_foreign_host_stop_is_forbidden(base_url, tmp_path, with_origin):
    extra = {"Origin": "http://evil.example:8080"} if with_origin else None
    status = _post_with_host(base_url, "/api/stop", {"uuid": UUID_B},
                             "evil.example:8080", extra)
    assert status == 403
    assert not (tmp_path / "jobs" / "cancel" / UUID_B).exists()


@pytest.mark.parametrize("host", ["[::1", "host:abc", "::1", ":80", "[::1]x"])
def test_malformed_host_is_forbidden(base_url, tmp_path, host):
    assert _post_with_host(base_url, "/api/stop", {"uuid": UUID_B}, host) == 403
    assert not (tmp_path / "jobs" / "cancel" / UUID_B).exists()


@pytest.mark.parametrize(
    "host", ["127.0.0.1:8080", "localhost:8080", "LOCALHOST", "[::1]:8080", "127.0.0.5"],
)
def test_loopback_host_is_allowed(base_url, tmp_path, host):
    assert _post_with_host(base_url, "/api/stop", {"uuid": UUID_B}, host) == 200
    assert (tmp_path / "jobs" / "cancel" / UUID_B).exists()


def test_configured_bind_host_is_allowed(served, tmp_path):
    base, handler = served
    handler.bind_host = "ghdag.internal"
    assert _post_with_host(base, "/api/stop", {"uuid": UUID_B}, "ghdag.internal:9000") == 200
    assert _post_with_host(base, "/api/retry", {"uuid": UUID_A}, "evil.example") == 403


@pytest.mark.parametrize("wildcard", ["0.0.0.0", "::", ""])
def test_wildcard_bind_host_does_not_widen(served, tmp_path, wildcard):
    base, handler = served
    handler.bind_host = wildcard
    assert _post_with_host(base, "/api/stop", {"uuid": UUID_B}, wildcard or "evil.example") == 403
    assert _post_with_host(base, "/api/stop", {"uuid": UUID_B}, "evil.example") == 403
    assert _post_with_host(base, "/api/stop", {"uuid": UUID_B}, "127.0.0.1") == 200


def test_api_rows_skips_null_command_record(base_url, tmp_path):
    exec_path = tmp_path / "jobs" / "exec.jsonl"
    with exec_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"uuid": "dddddddd-0000-0000-0000-000000000004", "command": None}) + "\n")
    status, rows = _get_json(base_url + "/api/rows")
    assert status == 200
    assert {r["uuid"] for r in rows} == {UUID_A, UUID_B, UUID_C}
