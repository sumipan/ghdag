"""HTTP tests for routing, query parameters, body checks and progress in ghdag.ui.server."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import pytest

from ghdag.ui.server import _Handler, _get_github_base_url

UUID_R = "aaaaaaaa-0000-0000-0000-000000000001"
BASE_URL = "https://github.com/o/r"


def _iso(ago_sec: float) -> str:
    return datetime.fromtimestamp(time.time() - ago_sec, tz=timezone.utc).isoformat()


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows),
        encoding="utf-8",
    )


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    jobs = tmp_path / "jobs"
    (jobs / "running").mkdir(parents=True)
    (jobs / "events").mkdir()
    _write_jsonl(jobs / "exec.jsonl", [
        {"uuid": UUID_R, "command": "cat jobs/20260101000000-order-a.md | run",
         "depends": []},
    ])
    (jobs / "running" / f"{UUID_R}.json").write_text("{}", encoding="utf-8")
    return jobs


@pytest.fixture
def base_url(jobs, tmp_path):
    class Handler(_Handler):
        repo_root = tmp_path
        poll_interval = 0.05
        max_visible = 30
        github_base_url = BASE_URL

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.headers, resp.read()


def _get_json(url):
    status, _, body = _get(url)
    return status, json.loads(body)


def _post(base, path, body):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        finally:
            e.close()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, http.client.RemoteDisconnected, ConnectionError):
        return None, None


def _status_of(url):
    """Return the HTTP status, or None when the connection was dropped."""
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code
    except (urllib.error.URLError, http.client.RemoteDisconnected, ConnectionError):
        return None


def _span_min(window):
    start = datetime.fromisoformat(window["start"]).timestamp()
    end = datetime.fromisoformat(window["end"]).timestamp()
    return (end - start) / 60


# --- dashboard query parameters ---


def test_dashboard_status_since(base_url, jobs):
    _write_jsonl(jobs / "audit.jsonl", [
        {"timestamp": _iso(600), "event_type": "task_failed", "status": "failed",
         "failure_class": "TIMEOUT"},
        {"timestamp": _iso(7200), "event_type": "task_complete", "status": "ok"},
        {"timestamp": _iso(600), "event_type": "other", "status": "ok"},
    ])
    _, narrow = _get_json(base_url + "/api/dashboard/status?since=3600")
    assert narrow["by_status"] == {"failed": 1}
    assert narrow["by_failure_class"] == {"TIMEOUT": 1}
    _, default = _get_json(base_url + "/api/dashboard/status?since=abc")
    assert default["by_status"] == {"failed": 1, "ok": 1}


def test_dashboard_tokens_since(base_url, jobs):
    now = time.time()
    _write_jsonl(jobs / "metrics.jsonl", [
        {"uuid": "u1", "finished_at": now - 600, "correlation_id": "c1", "cost_usd": 1},
        {"uuid": "u2", "finished_at": now - 7200, "correlation_id": "c2", "cost_usd": 2},
    ])
    _, narrow = _get_json(base_url + "/api/dashboard/tokens?since=3600")
    assert [r["correlation_id"] for r in narrow["by_correlation"]] == ["c1"]
    _, default = _get_json(base_url + "/api/dashboard/tokens")
    assert [r["correlation_id"] for r in default["by_correlation"]] == ["c2", "c1"]


def test_dashboard_cb_firing_window(base_url, jobs):
    _write_jsonl(jobs / "audit.jsonl", [
        {"timestamp": _iso(600), "event_type": "task_failed", "failure_class": "X"},
    ])
    _, custom = _get_json(base_url + "/api/dashboard/cb-firing?since=7200&window=30")
    assert _span_min(custom["windows"][0]) == 30
    status, fallback = _get_json(base_url + "/api/dashboard/cb-firing?window=x")
    assert status == 200
    assert _span_min(fallback["windows"][0]) == 60


def test_correlation_bursts_counts_in_period(base_url, jobs):
    _write_jsonl(jobs / "audit.jsonl", [
        {"timestamp": _iso(600), "event_type": "task_failed", "correlation_id": "c1"},
        {"timestamp": _iso(700), "event_type": "task_failed", "correlation_id": "c1"},
        {"timestamp": _iso(7200), "event_type": "task_failed", "correlation_id": "c1"},
    ])
    _, data = _get_json(base_url + "/api/correlation-bursts?hours=1&top_n=5")
    assert [(b["correlation_id"], b["count"]) for b in data["bursts"]] == [("c1", 2)]


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ("hours=x", "Invalid hours"),
        ("hours=-1", "Invalid hours"),
        ("hours=nan", "Invalid hours"),
        ("top_n=x", "Invalid top_n"),
        ("top_n=-1", "Invalid top_n"),
    ],
)
def test_correlation_bursts_malformed_param_is_400(base_url, query, error):
    try:
        urllib.request.urlopen(base_url + "/api/correlation-bursts?" + query, timeout=5)
    except urllib.error.HTTPError as e:
        try:
            status, data = e.code, json.loads(e.read())
        finally:
            e.close()
    else:
        pytest.fail("expected HTTP 400")
    assert status == 400
    assert data == {"ok": False, "error": error}


# --- routing ---


def test_root_serves_html(base_url):
    status, headers, body = _get(base_url + "/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    assert body


def test_config_route(base_url):
    status, data = _get_json(base_url + "/api/config")
    assert status == 200
    assert data["github_base_url"] == BASE_URL
    assert isinstance(data["i18n"]["ui"], dict)
    assert isinstance(data["i18n"]["state_labels"], dict)


def test_unknown_post_path_is_404(base_url):
    status, _ = _post(base_url, "/api/nope", {})
    assert status == 404


# --- POST body checks ---


@pytest.mark.parametrize("body, error", [
    (b"{bad", "Invalid JSON"),
    (b'{"uuid": 5}', "Invalid UUID"),
    (b'{"uuid": "zz"}', "Invalid UUID"),
])
def test_stop_rejects_bad_bodies(base_url, body, error):
    status, data = _post(base_url, "/api/stop", body)
    assert status == 400
    assert data["error"] == error


@pytest.mark.parametrize("path", ["/api/retry", "/api/stop"])
@pytest.mark.parametrize("body", [b"[]", b"5"])
def test_non_object_body_is_400(base_url, path, body):
    status, data = _post(base_url, path, body)
    assert status == 400
    assert data["error"] == "Invalid JSON"


# --- progress in /api/rows ---


def _events(jobs, extra=()):
    rows = [
        {"type": "tool_use", "input": {"path": "/x"}},
        {"type": "assistant", "message": {"content": [
            "s",
            {"type": "tool_use", "name": "Edit", "input": {"filePath": "/y"}},
            {"type": "text", "text": "z" * 300},
        ]}},
        {"type": "assistant", "message": "plain"},
        {"type": "user", "message": {"content": []}},
        [1, 2],
        "{broken",
        "",
        *extra,
    ]
    _write_jsonl(jobs / "events" / f"{UUID_R}.jsonl", rows)


def _progress(base_url):
    _, rows = _get_json(base_url + "/api/rows")
    return next(r for r in rows if r["uuid"] == UUID_R).get("progress")


def test_rows_progress_from_assistant_events(base_url, jobs):
    _events(jobs)
    assert _progress(base_url) == {"tool": "Edit", "path": "/y", "assistant_text": "z" * 200}


def test_rows_progress_from_result_event(base_url, jobs):
    _events(jobs, extra=[{"type": "result", "result": "done"}])
    assert _progress(base_url) == {"assistant_text": "done"}


# --- GitHub base URL ---


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clean_git_env(monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not available")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)


def test_github_base_url_without_repo_or_remote(clean_git_env, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _get_github_base_url(plain) is None
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    assert _get_github_base_url(repo) is None


@pytest.mark.parametrize("remote, expected", [
    ("git@github.com:o/r.git", "https://github.com/o/r"),
    ("https://github.com/o/r.git", "https://github.com/o/r"),
    ("https://example.com/o/r", None),
])
def test_github_base_url_from_origin(clean_git_env, tmp_path, remote, expected):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("remote", "add", "origin", remote, cwd=repo)
    assert _get_github_base_url(repo) == expected
