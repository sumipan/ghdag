"""Transport behavior of GitHubClient against a local HTTP server."""

from __future__ import annotations

import http.client
import io
import json
import threading
import zipfile
import contextlib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from ghdag.core.exceptions import (
    AuthError,
    GitHubApiError,
    NetworkError,
    PermissionDeniedError,
    RateLimitError,
)
from ghdag import github_client
from ghdag.github_client import GitHubClient

DROP = "drop"
Reply = Any  # (status, headers, body) or DROP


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
    script: list[Reply] = field(default_factory=list)
    responder: Callable[[Seen], Reply] | None = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def ok(body: Any, headers: dict[str, str] | None = None) -> Reply:
    return (200, headers or {}, json.dumps(body).encode())


def status(code: int, headers: dict[str, str] | None = None, body: Any = None) -> Reply:
    return (code, headers or {}, json.dumps(body or {"message": "m"}).encode())


@contextlib.contextmanager
def _serve() -> Any:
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

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _handle

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state = Fake(port=server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def fake() -> Any:
    with _serve() as state:
        yield state


@pytest.fixture
def other() -> Any:
    with _serve() as state:
        yield state


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def make_client(fake: Fake, tmp_path: Path, waits: list[float], **kw: Any) -> GitHubClient:
    return GitHubClient(
        token="tok-" + "x" * 8,
        repo="o/r",
        etag_cache_path=tmp_path / "etag",
        api_base=fake.base,
        sleep=waits.append,
        **kw,
    )


def test_defaults_target_github_and_retry_waits_through_injected_sleep(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    urls: list[str] = []
    slept: list[float] = []

    class Resp:
        def __init__(self, body: bytes) -> None:
            self._body = body
            self.headers = http.client.HTTPMessage()

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> Resp:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

    replies: list[Any] = [
        urllib.error.HTTPError("u", 503, "x", http.client.HTTPMessage(), io.BytesIO(b"")),
        Resp(b'{"a": 1}'),
        Resp(b'{"data": {"k": 2}}'),
    ]

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> Any:
        urls.append(req.full_url)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(github_client, "_urlopen", fake_urlopen)
    client = GitHubClient(
        token="tok-abcdefgh",
        repo="o/r",
        etag_cache_path=tmp_path / "e",
        sleep=slept.append,
    )
    assert client._request("GET", "/thing") == {"a": 1}
    assert client.graphql("query { x }") == {"k": 2}
    assert urls == [
        "https://api.github.com/thing",
        "https://api.github.com/thing",
        "https://api.github.com/graphql",
    ]
    assert len(slept) == 1


def test_get_returns_json_and_sends_auth(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"x": [1, 2]})]
    client = make_client(fake, tmp_path, [])
    assert client._request("GET", "/things") == {"x": [1, 2]}
    assert fake.seen[0].path == "/things"
    assert "tok-xxxxxxxx" in fake.seen[0].headers["authorization"]


def test_404_raises_api_error_with_status(fake: Fake, tmp_path: Path) -> None:
    fake.script = [status(404)]
    with pytest.raises(GitHubApiError) as ei:
        make_client(fake, tmp_path, [])._request("GET", "/nope")
    assert ei.value.status_code == 404


def test_401_raises_auth_error(fake: Fake, tmp_path: Path) -> None:
    fake.script = [status(401)]
    with pytest.raises(AuthError):
        make_client(fake, tmp_path, [])._request("GET", "/nope")


def test_transient_503_is_retried_then_succeeds(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = [status(503), ok({"ok": True})]
    assert make_client(fake, tmp_path, waits)._request("GET", "/a") == {"ok": True}
    assert len(fake.seen) == 2
    assert len(waits) == 1


def test_dropped_connection_is_retried_then_succeeds(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = [DROP, ok({"ok": True})]
    assert make_client(fake, tmp_path, waits)._request("GET", "/a") == {"ok": True}
    assert len(waits) == 1


def test_retry_after_on_503_is_used_as_wait(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = [status(503, {"Retry-After": "2"}), ok({})]
    make_client(fake, tmp_path, waits)._request("GET", "/a")
    assert waits == [2.0]


def test_persistent_transient_failures_raise_after_same_attempts(
    fake: Fake, tmp_path: Path
) -> None:
    waits: list[float] = []
    fake.responder = lambda s: status(503)
    with pytest.raises(GitHubApiError):
        make_client(fake, tmp_path, waits)._request("GET", "/a")
    http_attempts = len(fake.seen)
    fake.seen.clear()
    fake.responder = lambda s: DROP
    with pytest.raises(NetworkError):
        make_client(fake, tmp_path, waits)._request("GET", "/a")
    assert http_attempts > 1
    assert len(fake.seen) == http_attempts
    assert waits


def test_rate_limit_waits_then_retries_once(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    fake.script = [
        status(403, {"X-RateLimit-Remaining": "0", "Retry-After": "5"}),
        ok({"after": "wait"}),
    ]
    assert make_client(fake, tmp_path, waits)._request("GET", "/a") == {"after": "wait"}
    assert waits == [5.0]
    assert len(fake.seen) == 2


def test_rate_limit_beyond_max_wait_raises_with_reset(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    reset = 4102444800
    fake.script = [
        status(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)})
    ]
    client = make_client(fake, tmp_path, waits, rate_limit_max_wait_sec=10)
    with pytest.raises(RateLimitError) as ei:
        client._request("GET", "/a")
    assert ei.value.reset_at == reset
    assert waits == []
    assert len(fake.seen) == 1


def test_etag_is_sent_back_and_304_returns_cached_body(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"v": 1}, {"ETag": '"v1"'}), (304, {}, b"")]
    client = make_client(fake, tmp_path, [])
    assert client._request("GET", "/e") == {"v": 1}
    assert "if-none-match" not in fake.seen[0].headers
    assert client._request("GET", "/e") == {"v": 1}
    assert fake.seen[1].headers["if-none-match"] == '"v1"'
    assert any((tmp_path / "etag").iterdir())


def test_pagination_follows_next_links(fake: Fake, tmp_path: Path) -> None:
    def pr(n: int) -> dict[str, Any]:
        return {"number": n, "head": {"ref": f"b{n}"}}

    def link(page: int) -> dict[str, str]:
        return {"Link": f'<{fake.base}/repos/o/r/pulls?page={page}>; rel="next"'}

    fake.script = [ok([pr(1)], link(2)), ok([pr(2)], link(3)), ok([pr(3)])]
    result = make_client(fake, tmp_path, []).pr_list()
    assert [p["number"] for p in result] == [1, 2, 3]
    assert len(fake.seen) == 3


def test_pagination_stops_at_limit(fake: Fake, tmp_path: Path) -> None:
    def link(page: int) -> dict[str, str]:
        return {"Link": f'<{fake.base}/repos/o/r/pulls?page={page}>; rel="next"'}

    fake.script = [ok([{"number": 1}, {"number": 2}], link(2)), ok([{"number": 3}])]
    result = make_client(fake, tmp_path, [])._paginate(
        "/repos/o/r/pulls", max_items=2
    )
    assert len(result) == 2
    assert len(fake.seen) == 1


def test_graphql_posts_to_instance_url_and_returns_data(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"data": {"viewer": "me"}})]
    out = make_client(fake, tmp_path, []).graphql("query { v }", {"a": 1})
    assert out == {"viewer": "me"}
    assert fake.seen[0].method == "POST"
    assert fake.seen[0].path == "/graphql"
    assert fake.seen[0].body["variables"] == {"a": 1}


def test_graphql_errors_raise_api_error(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"errors": [{"message": "bad"}]})]
    with pytest.raises(GitHubApiError):
        make_client(fake, tmp_path, []).graphql("query { v }")


def _now() -> float:
    import time

    return time.time()


def test_redirect_to_other_origin_drops_authorization(
    fake: Fake, other: Fake, tmp_path: Path
) -> None:
    fake.script = [(302, {"Location": f"{other.base}/x"}, b"")]
    other.script = [ok({"a": 1})]
    client = make_client(fake, tmp_path, [])
    assert client._request("GET", "/thing") == {"a": 1}
    assert "authorization" in fake.seen[0].headers
    assert "authorization" not in other.seen[0].headers


def test_redirect_same_origin_keeps_authorization(fake: Fake, tmp_path: Path) -> None:
    fake.script = [(302, {"Location": f"{fake.base}/y"}, b""), ok({"a": 1})]
    client = make_client(fake, tmp_path, [])
    assert client._request("GET", "/thing") == {"a": 1}
    assert len(fake.seen) == 2
    assert all("authorization" in s.headers for s in fake.seen)


def test_run_logs_failed_redirect_drops_authorization(
    fake: Fake, other: Fake, tmp_path: Path
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("build/1.txt", "boom line\n")

    def responder(seen: Seen) -> Reply:
        if seen.path.endswith("/logs"):
            return (302, {"Location": f"{other.base}/zip"}, b"")
        return ok({"jobs": [{"id": 5, "name": "build", "conclusion": "failure"}]})

    fake.responder = responder
    other.script = [(200, {}, buf.getvalue())]
    client = make_client(fake, tmp_path, [])
    text = client.run_logs_failed(1)
    assert "boom line" in text
    assert "authorization" not in other.seen[0].headers


@pytest.mark.parametrize("head_repo", [{"full_name": "fork/r"}, None])
def test_pr_merge_skips_delete_for_fork_and_deleted_fork(
    fake: Fake, tmp_path: Path, head_repo: Any
) -> None:
    fake.script = [ok({"merged": True}), ok({"head": {"ref": "feat", "repo": head_repo}})]
    client = make_client(fake, tmp_path, [])
    assert client.pr_merge(3) is None
    assert [s.method for s in fake.seen] == ["PUT", "GET"]


def test_pr_merge_deletes_same_repo_branch(fake: Fake, tmp_path: Path) -> None:
    fake.script = [
        ok({"merged": True}),
        ok({"head": {"ref": "feat", "repo": {"full_name": "O/R"}}}),
        (204, {}, b""),
    ]
    client = make_client(fake, tmp_path, [])
    client.pr_merge(3)
    assert fake.seen[-1].method == "DELETE"
    assert fake.seen[-1].path == "/repos/o/r/git/refs/heads/feat"


@pytest.mark.parametrize("call", ["issue_create", "issue_comment"])
@pytest.mark.parametrize("reply", [502, 503, 504, DROP])
def test_create_calls_not_repeated_on_unknown_outcome(
    fake: Fake, tmp_path: Path, call: str, reply: Any
) -> None:
    fake.script = [reply if reply == DROP else status(reply)] * 3
    waits: list[float] = []
    client = make_client(fake, tmp_path, waits)
    with pytest.raises((GitHubApiError, NetworkError)) as ei:
        if call == "issue_create":
            client.issue_create("t", "b")
        else:
            client.issue_comment(1, "b")
    assert len(fake.seen) == 1
    assert waits == []
    assert "may have been applied" in (ei.value.hint or "")
    if reply != DROP:
        assert ei.value.status_code == reply


def test_replay_safe_calls_still_retried(fake: Fake, tmp_path: Path) -> None:
    waits: list[float] = []
    client = make_client(fake, tmp_path, waits)
    fake.script = [status(503), ok({"data": {"x": 1}})]
    assert client.graphql("query { x }") == {"x": 1}
    assert len(fake.seen) == 2
    fake.seen.clear()
    fake.script = [status(503), ok([])]
    client._converge_labels(1, ["a"], [])
    assert len(fake.seen) == 2
    fake.seen.clear()
    fake.script = [status(503), status(503), status(503)]
    with pytest.raises(GitHubApiError):
        client.graphql("mutation { x }")
    assert len(fake.seen) == 1


@pytest.mark.parametrize("code", [403, 429])
def test_secondary_rate_limit_403_and_429_wait_and_retry(
    fake: Fake, tmp_path: Path, code: int
) -> None:
    headers = {"Retry-After": "5"}
    if code == 403:
        headers["X-RateLimit-Remaining"] = "10"
    fake.script = [status(code, headers), ok({"a": 1})]
    waits: list[float] = []
    client = make_client(fake, tmp_path, waits)
    assert client._request("GET", "/thing") == {"a": 1}
    assert waits == [5.0]
    assert len(fake.seen) == 2


@pytest.mark.parametrize("code", [403, 429])
def test_secondary_rate_limit_beyond_max_wait_raises(
    fake: Fake, tmp_path: Path, code: int
) -> None:
    fake.script = [status(code, {"Retry-After": "60"})]
    waits: list[float] = []
    client = make_client(fake, tmp_path, waits, rate_limit_max_wait_sec=10)
    before = _now()
    with pytest.raises(RateLimitError) as ei:
        client._request("GET", "/thing")
    assert ei.value.status_code == code
    assert ei.value.reset_at is not None
    assert before + 60 <= ei.value.reset_at <= before + 62
    assert len(fake.seen) == 1
    assert waits == []


def test_secondary_rate_limit_on_post_retries_once(fake: Fake, tmp_path: Path) -> None:
    fake.script = [status(403, {"Retry-After": "1"}), (201, {}, b'{"number": 1}')]
    waits: list[float] = []
    client = make_client(fake, tmp_path, waits)
    assert client.issue_create("t", "b") == 1
    assert len(fake.seen) == 2


def test_403_without_retry_after_is_permission_denied(fake: Fake, tmp_path: Path) -> None:
    fake.script = [status(403, {"X-RateLimit-Remaining": "10"})]
    client = make_client(fake, tmp_path, [])
    with pytest.raises(PermissionDeniedError):
        client._request("GET", "/thing")
    assert len(fake.seen) == 1
