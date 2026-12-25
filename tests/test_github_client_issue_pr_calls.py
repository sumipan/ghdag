"""Issue, label and PR calls of GitHubClient against a local HTTP server."""

from __future__ import annotations

import io
import json
import threading
import zipfile
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from ghdag.core.exceptions import (
    GitHubGraphQLError,
    NetworkError,
)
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
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES"):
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



def test_issue_get_returns_raw_issue(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"number": 7, "title": "t"})]
    assert make_client(fake, tmp_path, []).issue_get(7) == {"number": 7, "title": "t"}
    assert fake.seen[0].path == "/repos/o/r/issues/7"


def test_issue_get_maps_fields_and_reads_comments(fake: Fake, tmp_path: Path) -> None:
    fake.script = [
        ok({"state": "open", "labels": [{"name": "a"}], "user": {"login": "u1"}}),
        ok([{"body": "hi", "user": {"login": "c1"}, "created_at": "T"}]),
    ]
    out = make_client(fake, tmp_path, []).issue_get(
        7, fields=["state", "labels", "author", "comments"]
    )
    assert out == {
        "state": "OPEN",
        "labels": [{"name": "a"}],
        "author": {"login": "u1"},
        "comments": [{"body": "hi", "author": {"login": "c1"}, "createdAt": "T"}],
    }
    assert fake.seen[1].path.startswith("/repos/o/r/issues/7/comments")


def test_issue_update_patches_only_given_keys(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({})]
    make_client(fake, tmp_path, []).issue_update(3, title="T", body="B")
    assert len(fake.seen) == 1
    assert fake.seen[0].method == "PATCH"
    assert fake.seen[0].path == "/repos/o/r/issues/3"
    assert fake.seen[0].body == {"title": "T", "body": "B"}


class LabelState:
    def __init__(self, labels: set[str], drop_deletes: int = 0, gone: bool = False) -> None:
        self.labels = labels
        self.drop_deletes = drop_deletes
        self.gone = gone

    def __call__(self, req: Seen) -> Reply:
        base = "/repos/o/r/issues/5"
        if req.method == "POST" and req.path == f"{base}/labels":
            self.labels |= set(req.body)
            return ok([{"name": n} for n in sorted(self.labels)])
        if req.method == "DELETE" and req.path.startswith(f"{base}/labels/"):
            if self.drop_deletes > 0:
                self.drop_deletes -= 1
                return DROP
            if self.gone:
                return status(404)
            self.labels.discard(req.path.rsplit("/", 1)[1])
            return ok([])
        if req.method == "GET" and req.path == base:
            return ok({"labels": [{"name": n} for n in sorted(self.labels)]})
        return status(500)


def test_label_swap_applies_add_and_remove(fake: Fake, tmp_path: Path) -> None:
    state = LabelState({"old"})
    fake.responder = state
    make_client(fake, tmp_path, []).issue_update(5, labels_add=["new"], labels_remove=["old"])
    assert state.labels == {"new"}


def test_label_swap_recovers_when_delete_connection_drops(fake: Fake, tmp_path: Path) -> None:
    state = LabelState({"old"}, drop_deletes=10**6)
    fake.responder = state
    client = make_client(fake, tmp_path, [])
    # Learn how many DELETE attempts one round makes, then drop exactly that many.
    with pytest.raises(NetworkError):
        client.issue_update(5, labels_remove=["old"])
    attempts_per_round = sum(1 for s in fake.seen if s.method == "DELETE") // 2
    assert attempts_per_round > 1
    fake.seen.clear()
    state.drop_deletes = attempts_per_round
    client.issue_update(5, labels_add=["new"], labels_remove=["old"])
    assert state.labels == {"new"}


def test_label_delete_404_counts_as_done(fake: Fake, tmp_path: Path) -> None:
    state = LabelState({"keep"}, gone=True)
    fake.responder = state
    make_client(fake, tmp_path, []).issue_update(5, labels_add=["new"], labels_remove=["old"])
    assert state.labels == {"keep", "new"}


def test_pr_list_head_filter_adds_owner_prefix(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok([{"number": 1, "head": {"ref": "b"}, "state": "open"}])]
    out = make_client(fake, tmp_path, []).pr_list(head="b")
    assert "head=o%3Ab" in fake.seen[0].path
    assert out[0]["number"] == 1
    assert out[0]["headRefName"] == "b"
    assert out[0]["state"] == "OPEN"


def test_pr_checks_reads_head_sha_then_check_runs(fake: Fake, tmp_path: Path) -> None:
    sha = "abc123"
    fake.script = [
        ok({"head": {"sha": sha}}),
        ok({"check_runs": [{"name": "ci", "status": "completed"}]}),
    ]
    out = make_client(fake, tmp_path, []).pr_checks(9)
    assert out == [{"name": "ci", "status": "completed"}]
    assert fake.seen[0].path == "/repos/o/r/pulls/9"
    assert fake.seen[1].path.startswith(f"/repos/o/r/commits/{sha}/check-runs")


def test_pr_checks_falls_back_to_actions_runs_on_permission_denied(
    fake: Fake, tmp_path: Path
) -> None:
    sha = "def456"
    fake.script = [
        ok({"head": {"sha": sha}}),
        status(403),
        ok({"workflow_runs": [{"name": "wf", "status": "completed", "conclusion": "success"}]}),
    ]
    out = make_client(fake, tmp_path, []).pr_checks(9)
    assert [r["name"] for r in out] == ["wf"]
    assert out[0]["conclusion"] == "success"
    assert fake.seen[2].path.startswith("/repos/o/r/actions/runs")
    assert f"head_sha={sha}" in fake.seen[2].path


def test_pr_ready_posts_node_id_to_instance_graphql(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"node_id": "NODE1"}), ok({"data": {}})]
    make_client(fake, tmp_path, []).pr_ready(4)
    assert fake.seen[1].method == "POST"
    assert fake.seen[1].path == "/graphql"
    assert fake.seen[1].body["variables"] == {"id": "NODE1"}


def test_pr_ready_graphql_errors_raise(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"node_id": "N"}), ok({"errors": [{"message": "no"}]})]
    with pytest.raises(GitHubGraphQLError):
        make_client(fake, tmp_path, []).pr_ready(4)


def test_run_logs_failed_returns_failed_job_log(fake: Fake, tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("build/1_step.txt", "build-log-text")
        zf.writestr("lint/1_step.txt", "lint-log-text")
    zip_bytes = buf.getvalue()

    def respond(req: Seen) -> Reply:
        if req.path.startswith("/repos/o/r/actions/runs/12/jobs"):
            return ok({"jobs": [
                {"name": "build", "conclusion": "failure"},
                {"name": "lint", "conclusion": "success"},
            ]})
        if req.path == "/repos/o/r/actions/runs/12/logs":
            return (200, {}, zip_bytes)
        return status(500)

    fake.responder = respond
    out = make_client(fake, tmp_path, []).run_logs_failed(12)
    assert out == "build-log-text"
    assert fake.seen[-1].path == "/repos/o/r/actions/runs/12/logs"


def test_issue_get_maps_remaining_fields(fake: Fake, tmp_path: Path) -> None:
    fake.script = [
        ok(
            {
                "state": "closed",
                "state_reason": "completed",
                "milestone": {"number": 2, "title": "m", "extra": 1},
                "closed_at": "C",
                "created_at": "R",
                "updated_at": "U",
                "html_url": "http://h/1",
                "assignees": [{"login": "a1"}],
                "title": "T",
            }
        )
    ]
    fields = [
        "milestone", "closed", "closedAt", "createdAt", "updatedAt", "url",
        "assignees", "stateReason", "state_reason", "sub_issues_summary", "title",
    ]  # fmt: skip
    out = make_client(fake, tmp_path, []).issue_get(1, fields=fields)
    assert out["milestone"] == {"number": 2, "title": "m"}
    assert out["closed"] is True
    assert (out["closedAt"], out["createdAt"], out["updatedAt"]) == ("C", "R", "U")
    assert out["url"] == "http://h/1"
    assert out["assignees"] == [{"login": "a1"}]
    assert out["stateReason"] == "COMPLETED"
    assert out["state_reason"] == "completed"
    assert out["sub_issues_summary"]["total"] == 0
    assert out["title"] == "T"


def test_issue_get_open_issue_has_no_state_reason(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"state": "open", "state_reason": "reopened", "milestone": None})]
    out = make_client(fake, tmp_path, []).issue_get(
        1, fields=["stateReason", "state_reason", "milestone"]
    )
    assert out == {"stateReason": None, "state_reason": None, "milestone": None}


def test_issue_comment_close_and_reopen_send_expected_requests(
    fake: Fake, tmp_path: Path
) -> None:
    fake.script = [ok({"id": 1}), ok({}), ok({}), ok({}), ok({}), ok({})]
    client = make_client(fake, tmp_path, [])
    assert client.issue_comment(2, "hello") == {"id": 1}
    client.issue_comment_update(2, 40, "edited")
    client.issue_comment_delete(2, 40)
    client.issue_close(2, reason="not_planned")
    client.reopen_issue(2)
    client.pr_update(3, title="P")
    sent = [(s.method, s.path, s.body) for s in fake.seen]
    assert sent == [
        ("POST", "/repos/o/r/issues/2/comments", {"body": "hello"}),
        ("PATCH", "/repos/o/r/issues/comments/40", {"body": "edited"}),
        ("DELETE", "/repos/o/r/issues/comments/40", None),
        ("PATCH", "/repos/o/r/issues/2", {"state": "closed", "state_reason": "not_planned"}),
        ("PATCH", "/repos/o/r/issues/2", {"state": "open"}),
        ("PATCH", "/repos/o/r/pulls/3", {"title": "P"}),
    ]


def test_run_logs_failed_without_failed_jobs_is_empty(fake: Fake, tmp_path: Path) -> None:
    fake.script = [ok({"jobs": [{"name": "build", "conclusion": "success"}]})]
    assert make_client(fake, tmp_path, []).run_logs_failed(3) == ""
    assert len(fake.seen) == 1
