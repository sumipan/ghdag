"""Unit tests for ghdag.github_client (urllib-based GitHubClient)."""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.parse
from typing import Any
from unittest import mock

import pytest

from ghdag.github_client import (
    API_BASE,
    GRAPHQL_URL,
    GitHubClient,
    _resolve_repo,
)


def test_module_exports_importable() -> None:
    from ghdag.github_client import GitHubClient as GC  # noqa: F401

    assert API_BASE == "https://api.github.com"
    assert GRAPHQL_URL == "https://api.github.com/graphql"


def test_default_repo_is_not_exposed() -> None:
    import ghdag.forge
    import ghdag.github_client

    with pytest.raises(ImportError):
        from ghdag.github_client import DEFAULT_REPO  # noqa: F401

    with pytest.raises(ImportError):
        from ghdag.forge import DEFAULT_REPO  # noqa: F401

    assert not hasattr(ghdag.github_client, "DEFAULT_REPO")
    assert "DEFAULT_REPO" not in ghdag.forge.__all__
    assert not hasattr(ghdag.forge, "DEFAULT_REPO")


def test_client_repo_property() -> None:
    client = GitHubClient(token="t", repo="o/r")
    assert client.repo == "o/r"


def test_user_agent_header() -> None:
    client = GitHubClient(token="t", repo="o/r")
    assert client._headers()["User-Agent"] == "ghdag-github-client"


def test_resolve_repo_invalid_format() -> None:
    from ghdag.core.exceptions import ConfigError

    with pytest.raises(ConfigError) as exc_info:
        GitHubClient(token="x", repo="no-slash")
    assert exc_info.value.code == "FORGE_REPO_INVALID"
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.hint

    with pytest.raises(ValueError, match="Invalid repo format"):
        _resolve_repo("not-a-repo")


def test_resolve_repo_missing_env_raises_ghdag_error() -> None:
    """GITHUB_REPOSITORIES unset and repo=None → GhdagError (no implicit default repository)."""
    from ghdag.core.exceptions import GhdagError

    with mock.patch.dict(os.environ, {}, clear=True):
        with pytest.raises(
            GhdagError,
            match="GITHUB_REPOSITORIES is not set and no repo was specified",
        ):
            _resolve_repo(None)
        with pytest.raises(
            GhdagError,
            match="GITHUB_REPOSITORIES is not set and no repo was specified",
        ):
            GitHubClient(token="t")


def test_resolve_repo_from_github_repositories_env() -> None:
    with mock.patch.dict(
        os.environ, {"GITHUB_REPOSITORIES": "acme/widgets,other/repo"}, clear=False
    ):
        assert _resolve_repo(None) == ("acme", "widgets")


# Real Link header shape (2026-09-10 probe via urllib against api.github.com):
#   '<https://api.github.com/repositories/1206558072/issues?per_page=1&state=all&after=...&page=2>; rel="next"'
_REAL_LINK_NEXT = (
    '<https://api.github.com/repositories/1206558072/issues?'
    'per_page=1&state=all&after=Y3Vyc29yOnYyOpLPAAABoIdganDPAAAAAUINI3I%3D&page=2>; '
    'rel="next"'
)
_NEXT_URL = (
    "https://api.github.com/repositories/1206558072/issues?"
    "per_page=1&state=all&after=Y3Vyc29yOnYyOpLPAAABoIdganDPAAAAAUINI3I%3D&page=2"
)


def _req_path(req: urllib.request.Request) -> str:
    return urllib.parse.urlparse(req.full_url).path


def _req_json(req: urllib.request.Request) -> object | None:
    if not req.data:
        return None
    return json.loads(req.data.decode())


def test_issue_get_fields_body(github_http: Any) -> None:
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"body": "issue body", "labels": []})
    assert client.issue_get(1, fields=["body"]) == {"body": "issue body"}


def test_issue_get_fields_comments(github_http: Any) -> None:
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"number": 1})
    github_http.reply(
        [
            {
                "body": "hi",
                "user": {"login": "alice"},
                "created_at": "2026-01-01T00:00:00Z",
            }
        ]
    )
    assert client.issue_get(1, fields=["comments"]) == {
        "comments": [
            {
                "body": "hi",
                "author": {"login": "alice"},
                "createdAt": "2026-01-01T00:00:00Z",
            }
        ]
    }


def test_issue_update_body_labels(github_http: Any) -> None:
    client = GitHubClient(token="tok", repo="o/r")
    for _ in range(3):
        github_http.reply({})
    client.issue_update(
        5,
        body="new body",
        labels_remove=["old"],
        labels_add=["new"],
    )
    calls = [(r.get_method(), _req_path(r), _req_json(r)) for r in github_http.requests]
    methods = [c[0] for c in calls]
    paths = [c[1] for c in calls]
    assert "PATCH" in methods
    assert any("issues/5" in p and "labels" not in p for p in paths)
    assert any(c[0] == "DELETE" and "labels/old" in c[1] for c in calls)
    assert any(c[0] == "POST" and c[1].endswith("/issues/5/labels") for c in calls)
    patch_call = next(c for c in calls if c[0] == "PATCH")
    assert patch_call[2] == {"body": "new body"}


def test_pr_create_slash_branch_builds_owner_head_ref(github_http: Any) -> None:
    """feat/xxx branch (contains /) still gets the owner: prefix."""
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"html_url": "https://github.com/o/r/pull/2"})
    client.pr_create("main", "feat/issue-1759-abcd1234", "title", "body")
    assert _req_json(github_http.requests[0]) == {
        "title": "title",
        "body": "body",
        "head": "o:feat/issue-1759-abcd1234",
        "base": "main",
    }


def test_pr_list_slash_branch_passes_owner_prefix(github_http: Any) -> None:
    """pr_list on feat/xxx passes owner:branch form to the API."""
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply([])
    client.pr_list(head="feat/issue-1759-abcd1234")
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(github_http.requests[0].full_url).query)
    assert qs.get("head", [""])[0] == "o:feat/issue-1759-abcd1234"


def test_pr_ready_sends_graphql_mutation(github_http: Any) -> None:
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"node_id": "PR_node_123"})
    github_http.reply({"data": {"markPullRequestReadyForReview": {}}})
    client.pr_ready(7)
    assert len(github_http.requests) == 2
    assert _req_path(github_http.requests[0]).endswith("/pulls/7")
    req = github_http.requests[1]
    assert req.full_url == GRAPHQL_URL
    payload = json.loads(req.data.decode())
    assert "markPullRequestReadyForReview" in payload["query"]
    assert payload["variables"] == {"id": "PR_node_123"}


def test_api_request_expands_owner_repo_placeholder(github_http: Any) -> None:
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"ok": True})
    client.api_request("repos/:owner/:repo/pulls/1")
    assert [_req_path(github_http.requests[0])] == ["/repos/o/r/pulls/1"]


# --- limited retry on transient faults + label idempotent convergence (host#2563) ---


def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ghdag.github_client.time.sleep", lambda *_: None)


def test_transient_exhausted_raises_network_error(
    monkeypatch: pytest.MonkeyPatch, github_http: Any
) -> None:
    from ghdag.core.exceptions import NetworkError

    _no_sleep(monkeypatch)
    client = GitHubClient(token="tok", repo="o/r")
    for _ in range(3):
        github_http.reply_raise(http.client.RemoteDisconnected("gone"))
    with pytest.raises(NetworkError):
        client._request("GET", "/repos/o/r/issues/1")
    assert len(github_http.requests) == 3


def test_http_502_retried_then_success(
    monkeypatch: pytest.MonkeyPatch, github_http: Any
) -> None:
    _no_sleep(monkeypatch)
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({}, status=502)
    github_http.reply({"ok": True})
    assert client._request("GET", "/repos/o/r/issues/1") == {"ok": True}
    assert len(github_http.requests) == 2


def test_issue_update_tolerates_delete_404(github_http: Any) -> None:
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"message": "missing"}, status=404)
    github_http.reply({})
    client.issue_update(1, labels_remove=["old"], labels_add=["new"])
    calls = [(r.get_method(), _req_path(r)) for r in github_http.requests]
    assert ("DELETE", "/repos/o/r/issues/1/labels/old") in calls
    assert ("POST", "/repos/o/r/issues/1/labels") in calls


def _reply_post_network_fail(github_http: Any) -> None:
    for _ in range(3):
        github_http.reply_raise(http.client.RemoteDisconnected("gone"))


def test_issue_update_converges_when_target_already_applied(
    monkeypatch: pytest.MonkeyPatch,
    github_http: Any,
) -> None:
    """POST already applied and only response lost → refetch confirms target state as success"""
    _no_sleep(monkeypatch)
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({})
    _reply_post_network_fail(github_http)
    github_http.reply({"number": 1, "labels": [{"name": "new"}]})
    client.issue_update(1, labels_remove=["old"], labels_add=["new"])


def test_issue_update_reraises_when_not_converged(github_http: Any) -> None:
    from ghdag.core.exceptions import NetworkError

    client = GitHubClient(token="tok", repo="o/r")
    issue = {"number": 1, "labels": [{"name": "old"}]}
    github_http.reply_raise(NetworkError("down"))
    github_http.reply(issue)
    github_http.reply_raise(NetworkError("down"))
    github_http.reply(issue)
    with pytest.raises(NetworkError):
        client.issue_update(1, labels_remove=["old"], labels_add=["new"])


# --- rate_limit_max_wait_sec / GHDAG_RATE_LIMIT_MAX_WAIT_SEC (#3752) ---


def test_rate_limit_max_wait_from_env(
    monkeypatch: pytest.MonkeyPatch, github_http: Any
) -> None:
    """AC-4: GHDAG_RATE_LIMIT_MAX_WAIT_SEC=5 is used as the limit."""
    import time

    from ghdag.core.exceptions import RateLimitError

    monkeypatch.setenv("GHDAG_RATE_LIMIT_MAX_WAIT_SEC", "5")
    now = 1_700_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    client = GitHubClient(token="tok", repo="o/r")
    assert client._rate_limit_max_wait_sec == 5
    github_http.reply(
        {"message": "API rate limit exceeded"},
        status=403,
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(now + 6),
        },
    )

    with pytest.raises(RateLimitError):
        client._request("GET", "/repos/o/r/issues/1")
    assert slept == []
    assert len(github_http.requests) == 1


def test_rate_limit_max_wait_default_when_env_unset_or_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GHDAG_RATE_LIMIT_MAX_WAIT_SEC", raising=False)
    assert GitHubClient(token="tok", repo="o/r")._rate_limit_max_wait_sec == 900
    monkeypatch.setenv("GHDAG_RATE_LIMIT_MAX_WAIT_SEC", "abc")
    assert GitHubClient(token="tok", repo="o/r")._rate_limit_max_wait_sec == 900


def test_graphql_passes_variables(github_http: Any) -> None:
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"data": None})
    assert client.graphql("query($n: Int!) { x(n: $n) }", {"n": 1}) == {}
    payload = json.loads(github_http.requests[0].data.decode())
    assert payload["variables"] == {"n": 1}


def test_graphql_errors_raise_github_api_error(github_http: Any) -> None:
    from ghdag.core.exceptions import GitHubApiError

    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"errors": [{"message": "boom"}]})
    with pytest.raises(GitHubApiError, match="boom"):
        client.graphql("query { x }")


def test_issue_close_sends_state_reason(github_http: Any) -> None:
    """Issue #7952 AC5: PATCH includes state and state_reason."""
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({})
    client.issue_close(3, reason="not_planned")
    req = github_http.requests[0]
    assert req.get_method() == "PATCH"
    assert _req_path(req) == "/repos/o/r/issues/3"
    assert _req_json(req) == {"state": "closed", "state_reason": "not_planned"}


def test_issue_close_invalid_reason_raises_without_request(github_http: Any) -> None:
    """Issue #7952 AC6: invalid reason does not call _request."""
    from ghdag.core.exceptions import ConfigError

    client = GitHubClient(token="tok", repo="o/r")
    with pytest.raises(ConfigError) as exc_info:
        client.issue_close(1, reason="bogus")
    assert exc_info.value.code == "FORGE_CLOSE_REASON_INVALID"
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.hint
    assert github_http.requests == []


def test_issue_get_state_reason_none_when_open(github_http: Any) -> None:
    """Issue #7952 AC7: open issues expose state_reason None even if API says reopened."""
    client = GitHubClient(token="tok", repo="o/r")
    github_http.reply({"state": "open", "state_reason": "reopened"})
    github_http.reply({"state": "closed", "state_reason": "not_planned"})
    assert client.issue_get(1, fields=["state_reason"]) == {"state_reason": None}
    assert client.issue_get(2, fields=["state_reason"]) == {
        "state_reason": "not_planned"
    }


def test_graphql_rate_limit_beyond_wait_raises(github_http: Any) -> None:
    import time as _time

    from ghdag.core.exceptions import RateLimitError

    client = GitHubClient(token="tok", repo="o/r", rate_limit_max_wait_sec=1)
    reset = str(int(_time.time()) + 3600)
    github_http.reply(
        {"message": "rate limit exceeded"},
        status=403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset},
    )
    with pytest.raises(RateLimitError) as exc_info:
        client.graphql("query { ok }")
    assert exc_info.value.reset_at == int(reset)
