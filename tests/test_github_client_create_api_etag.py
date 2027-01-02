"""Create/API/ETag-limit/rate-limit behavior of GitHubClient against a local HTTP server."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from ghdag import github_client
from ghdag.core.exceptions import (
    AuthError,
    GitHubApiError,
    PermissionDeniedError,
    RateLimitError,
)
from ghdag.github_client import GitHubClient

DROP = "drop"


@dataclass
class Seen:
    method: str
    path: str
    headers: dict[str, str]
    body: Any


@dataclass
class Fake:
    port: int
    seen: list[Seen] = field(default_factory=list)
    script: list[Any] = field(default_factory=list)
    responder: Callable[[Seen], Any] | None = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def ok(body: Any, headers: dict[str, str] | None = None) -> Any:
    return (200, headers or {}, json.dumps(body).encode())


def status(code: int, headers: dict[str, str] | None = None, body: Any = None) -> Any:
    return (code, headers or {}, json.dumps(body or {"message": "m"}).encode())


@pytest.fixture
def fake() -> Any:
    state: Fake

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            seen = Seen(
                self.command,
                self.path,
                {k.lower(): v for k, v in self.headers.items()},
                json.loads(raw) if raw else None,
            )
            state.seen.append(seen)
            if state.responder is not None:
                reply = state.responder(seen)
            else:
                reply = state.script.pop(0)
            if reply == DROP:
                self.close_connection = True
                self.connection.close()
                return
            code, headers, body = reply
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PATCH = do_DELETE = _handle

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state = Fake(port=server.server_address[1])
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def make_client(
    fake: Fake, tmp_path: Path, waits: list[float] | None = None, **kw: Any
) -> GitHubClient:
    kw.setdefault("etag_cache_path", tmp_path / "etag")
    return GitHubClient(
        token="tok-" + "x" * 8,
        repo="o/r",
        api_base=fake.base,
        sleep=(waits if waits is not None else []).append,
        **kw,
    )


# --- 1. issue_create ---


def test_issue_create_sends_all_fields_then_minimal(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"number": "12"}), ok({"number": 13})]
    c = make_client(fake, tmp_path)
    assert c.issue_create("t", "b", labels=["x"], milestone=3) == 12
    assert c.issue_create("t2", "b2") == 13
    assert (fake.seen[0].method, fake.seen[0].path) == ("POST", "/repos/o/r/issues")
    assert fake.seen[0].body == {"title": "t", "body": "b", "labels": ["x"], "milestone": 3}
    assert fake.seen[1].body == {"title": "t2", "body": "b2"}


# --- 2. add_sub_issue ---


def test_add_sub_issue_success_422_and_403(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"number": 1}), status(422), status(403)]
    c = make_client(fake, tmp_path)
    assert c.add_sub_issue(1, 99) == {"number": 1}
    assert (fake.seen[0].method, fake.seen[0].path) == ("POST", "/repos/o/r/issues/1/sub_issues")
    assert fake.seen[0].body == {"sub_issue_id": 99}
    assert c.add_sub_issue(1, 99) is None
    with pytest.raises(PermissionDeniedError, match="child_id must be the Issue id"):
        c.add_sub_issue(1, 99)


# --- 3. repo_exists ---


def test_repo_exists_true_and_false(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({}), status(404)]
    c = make_client(fake, tmp_path)
    assert c.repo_exists("x/y") is True
    assert c.repo_exists("x/y") is False
    assert [(s.method, s.path) for s in fake.seen] == [("GET", "/repos/x/y")] * 2


def test_repo_exists_raises_on_server_error(fake: Fake, tmp_path: Path) -> None:
    fake.responder = lambda _s: status(500)
    c = make_client(fake, tmp_path)
    with pytest.raises(GitHubApiError):
        c.repo_exists("x/y")


def test_repo_exists_raises_auth_error_on_401(fake: Fake, tmp_path: Path) -> None:
    fake.responder = lambda _s: status(401)
    c = make_client(fake, tmp_path)
    with pytest.raises(AuthError):
        c.repo_exists("x/y")


def test_repo_exists_raises_permission_denied_on_403(fake: Fake, tmp_path: Path) -> None:
    fake.responder = lambda _s: status(403)
    c = make_client(fake, tmp_path)
    with pytest.raises(PermissionDeniedError):
        c.repo_exists("x/y")


def test_repo_exists_raises_rate_limit_error(fake: Fake, tmp_path: Path) -> None:
    reset = str(int(time.time()) + 3600)
    fake.responder = lambda _s: status(
        403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset}
    )
    c = make_client(fake, tmp_path, rate_limit_max_wait_sec=0)
    with pytest.raises(RateLimitError):
        c.repo_exists("x/y")


# --- 4. api_request ---


def test_api_request_post_fields_and_path_expansion(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({}), ok({}), ok({})]
    c = make_client(fake, tmp_path)
    c.api_request("/repos/:owner/:repo/labels", method="POST", fields={"name": "n"})
    c.api_request("issues/1")
    c.api_request("issues/1", repo="a/b")
    assert (fake.seen[0].method, fake.seen[0].path) == ("POST", "/repos/o/r/labels")
    assert fake.seen[0].body == {"name": "n"}
    assert fake.seen[1].path == "/repos/o/r/issues/1"
    assert fake.seen[2].path == "/repos/a/b/issues/1"


def test_api_request_paginate_joins_pages(fake: Fake, tmp_path: Path) -> None:
    nxt = f'<{fake.base}/repos/o/r/things?page=2>; rel="next"'
    fake.script = [ok([1, 2], {"Link": nxt}), ok([3])]
    c = make_client(fake, tmp_path)
    assert c.api_request("things", paginate=True) == [1, 2, 3]
    assert fake.seen[1].path == "/repos/o/r/things?page=2"


# --- 5. ETag store limits ---


def test_memory_etag_store_evicts_oldest(
    fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_client, "_ETAG_MEMORY_MAX_ENTRIES", 2)
    fake.responder = lambda s: ok({"p": s.path}, {"ETag": '"e' + s.path[-1] + '"'})
    c = make_client(fake, tmp_path, etag_cache_path=None)
    for n in "abc":
        c._request("GET", f"/u/{n}")
    fake.seen.clear()
    c._request("GET", "/u/b")
    c._request("GET", "/u/a")
    assert fake.seen[0].headers["if-none-match"] == '"eb"'
    assert "if-none-match" not in fake.seen[1].headers


def test_disk_etag_store_prunes_oldest_files(
    fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_client, "_ETAG_DISK_MAX_BYTES", 1000)
    fake.script = [ok({"a": 1}, {"ETag": '"e"'})]
    c = make_client(fake, tmp_path)
    cache = tmp_path / "etag"
    old = time.time() - 1000
    files = []
    for i in range(4):
        p = cache / f"old{i}.bin"
        with open(p, "wb") as f:
            f.truncate(400)
        os.utime(p, (old + i, old + i))
        files.append(p)
    c._request("GET", "/u/x")
    remaining = [p for p in files if p.exists()]
    assert remaining == files[-2:] or remaining == files[-1:]
    assert not files[0].exists() and not files[1].exists()
    assert files[3].exists()
    sizes = [p.stat().st_size for p in cache.iterdir()]
    assert len(sizes) > len(remaining)  # the new entry stays
    assert sum(sizes) <= 1000


# --- 6. rate-limit headers ---

RL = {"X-RateLimit-Remaining": "4", "X-RateLimit-Limit": "5", "X-RateLimit-Reset": "99"}


def test_rate_limit_headers_stored_and_preserved(fake: Fake, tmp_path: Path) -> None:
    fake.script = [
        ok({}),
        ok({}, {**RL, "X-RateLimit-Used": "1"}),
        ok({}, {**RL, "X-RateLimit-Remaining": "x"}),
        ok({}, {"X-RateLimit-Remaining": "1", "X-RateLimit-Limit": "5"}),
    ]
    c = make_client(fake, tmp_path)
    assert c.get_last_rate_limit() is None
    c._request("GET", "/a")
    assert c.get_last_rate_limit() is None
    c._request("GET", "/b")
    want = {"remaining": 4, "limit": 5, "reset": 99, "used": 1}
    assert c.get_last_rate_limit() == want
    c._request("GET", "/c")
    c._request("GET", "/d")
    assert c.get_last_rate_limit() == want


def test_rate_limit_headers_without_used(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({}, RL)]
    c = make_client(fake, tmp_path)
    c._request("GET", "/a")
    assert c.get_last_rate_limit() == {"remaining": 4, "limit": 5, "reset": 99}


# --- 7. rate-limit wait ---


def _limited(headers: dict[str, str]) -> list[Any]:
    return [status(403, {"X-RateLimit-Remaining": "0", **headers}), ok({"k": 1})]


def test_wait_uses_retry_after(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = _limited({"Retry-After": "7"})
    c = make_client(fake, tmp_path, waits, rate_limit_max_wait_sec=10000)
    assert c._request("GET", "/a") == {"k": 1}
    assert waits == [7.0]


def test_wait_uses_reset_time(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = _limited({"X-RateLimit-Reset": str(int(time.time()) + 100)})
    c = make_client(fake, tmp_path, waits, rate_limit_max_wait_sec=10000)
    c._request("GET", "/a")
    assert len(waits) == 1 and 97 <= waits[0] <= 101


def test_wait_bad_retry_after_falls_back_to_reset(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = _limited(
        {"Retry-After": "soon", "X-RateLimit-Reset": str(int(time.time()) + 50)}
    )
    c = make_client(fake, tmp_path, waits, rate_limit_max_wait_sec=10000)
    c._request("GET", "/a")
    assert len(waits) == 1 and 47 <= waits[0] <= 51


def test_wait_bad_reset_retries_without_wait(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = _limited({"X-RateLimit-Reset": "soon"})
    c = make_client(fake, tmp_path, waits, rate_limit_max_wait_sec=10000)
    assert c._request("GET", "/a") == {"k": 1}
    assert waits == []
    assert len(fake.seen) == 2


# --- 8. thin wrappers ---


def test_wrappers_requests(fake: Fake, tmp_path: Path) -> None:
    fake.responder = lambda s: ok(
        {"number": 5, "sub_issues_summary": {"total": 3, "completed": 1, "percent_completed": 33}}
        if s.path == "/repos/o/r/issues/4"
        else [{"id": 1, "user": {"login": "u"}, "created_at": "t", "body": "b"}]
        if s.path.startswith("/repos/o/r/issues/4/comments")
        else {"number": 5}
        if s.method == "POST" and s.path.endswith("milestones")
        else [] if s.method == "GET" else {}
    )
    c = make_client(fake, tmp_path)

    def last() -> tuple[str, str, Any]:
        s = fake.seen[-1]
        return s.method, s.path, s.body

    c.issue_timeline(4)
    assert last()[:2] == ("GET", "/repos/o/r/issues/4/timeline")
    c.milestone_list()
    assert last()[:2] == ("GET", "/repos/o/r/milestones?state=all&per_page=100")
    assert c.milestone_create("m", "d") == 5
    assert last() == ("POST", "/repos/o/r/milestones", {"title": "m", "description": "d"})
    c.list_sub_issues(4)
    assert last()[:2] == ("GET", "/repos/o/r/issues/4/sub_issues")
    c.remove_sub_issue(4, 9)
    assert last() == ("DELETE", "/repos/o/r/issues/4/sub_issue", {"sub_issue_id": 9})
    assert c.sub_issues_summary(4) == {"total": 3, "completed": 1, "percent_completed": 33}
    c.list_issues("lab", "closed")
    assert last()[:2] == ("GET", "/repos/o/r/issues?labels=lab&state=closed&per_page=100")
    c.list_all_issues()
    assert last()[:2] == ("GET", "/repos/o/r/issues?state=open&per_page=100")
    assert c.get_issue_comments(4) == [
        {"id": 1, "author": "u", "created_at": "t", "body": "b"}
    ]
    c.dispatch_event("ev", {"a": 1})
    assert last() == (
        "POST",
        "/repos/o/r/dispatches",
        {"event_type": "ev", "client_payload": {"a": 1}},
    )
    c.get_rate_limit()
    assert last()[:2] == ("GET", "/rate_limit")


def test_sub_issues_summary_zero_when_absent(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"number": 4})]
    c = make_client(fake, tmp_path)
    assert c.sub_issues_summary(4) == {"total": 0, "completed": 0, "percent_completed": 0}


def test_update_and_remove_label_requests(fake: Fake, tmp_path: Path) -> None:
    fake.responder = lambda _s: ok([])
    c = make_client(fake, tmp_path)
    c.update_label(4, "old", "new")
    c.remove_label(4, "gone")
    got = [(s.method, s.path, s.body) for s in fake.seen]
    assert got == [
        ("POST", "/repos/o/r/issues/4/labels", ["new"]),
        ("DELETE", "/repos/o/r/issues/4/labels/old", None),
        ("DELETE", "/repos/o/r/issues/4/labels/gone", None),
    ]


def test_wait_retry_after_with_bad_reset(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = _limited({"Retry-After": "3", "X-RateLimit-Reset": "soon"})
    c = make_client(fake, tmp_path, waits, rate_limit_max_wait_sec=10000)
    assert c._request("GET", "/a") == {"k": 1}
    assert waits == [3.0]


def test_add_sub_issue_other_error_propagates(fake: Fake, tmp_path: Path) -> None:
    fake.script = [status(404)]
    c = make_client(fake, tmp_path)
    with pytest.raises(GitHubApiError) as info:
        c.add_sub_issue(1, 99)
    assert info.value.status_code == 404


def test_oversized_disk_etag_entry_is_not_stored(
    fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_client, "_ETAG_ENTRY_MAX_BYTES", 10)
    fake.responder = lambda _s: ok({"big": "x" * 100}, {"ETag": '"e"'})
    c = make_client(fake, tmp_path)
    c._request("GET", "/u/a")
    c._request("GET", "/u/a")
    assert "if-none-match" not in fake.seen[1].headers


def test_api_request_post_not_repeated_on_503(fake: Fake, tmp_path: Path) -> None:
    fake.script = [status(503)] * 3
    waits: list[float] = []
    c = make_client(fake, tmp_path, waits)
    with pytest.raises(GitHubApiError) as info:
        c.api_request("/repos/o/r/issues", method="POST", fields={"title": "t"})
    assert len(fake.seen) == 1
    assert waits == []
    assert "may have been applied" in (info.value.hint or "")


def test_add_sub_issue_not_repeated_on_drop(fake: Fake, tmp_path: Path) -> None:
    from ghdag.core.exceptions import NetworkError

    fake.script = [DROP] * 3
    waits: list[float] = []
    c = make_client(fake, tmp_path, waits)
    with pytest.raises(NetworkError) as info:
        c.add_sub_issue(1, 99)
    assert len(fake.seen) == 1
    assert waits == []
    assert "may have been applied" in (info.value.hint or "")
