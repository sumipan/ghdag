"""Tests for GitHubClient ETag conditional requests (#3070).

Measured headers (2026-09-10, GET /repos/o/r/issues?state=open&per_page=1):
  ETag: '"fe991d6a950abb80cb7059ab6aaaca5636b5be168ac6fa515f1ab09de77934e8"'
304 returns the cached body without consuming rate limit.
"""

from __future__ import annotations

from typing import Any

import pytest

from ghdag.github_client import GitHubClient

_REALISTIC_ETAG = '"fe991d6a950abb80cb7059ab6aaaca5636b5be168ac6fa515f1ab09de77934e8"'
_ETAG = 'W/"abc"'


def _make_client() -> GitHubClient:
    return GitHubClient(token="token", repo="owner/repo")


def _inm(req: Any) -> str | None:
    return {k.lower(): v for k, v in req.headers.items()}.get("if-none-match")


@pytest.fixture(autouse=True)
def _no_env_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GHDAG_ETAG_CACHE", raising=False)


def test_304_returns_cached_body_without_updating_rate_limit(
    github_http: Any,
) -> None:
    """On HTTP 304, return cached body and do not update _last_rate_limit."""
    client = _make_client()
    github_http.enqueue(
        [{"number": 42, "title": "cached"}],
        headers={
            "ETag": _REALISTIC_ETAG,
            "X-RateLimit-Remaining": "100",
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Used": "4900",
            "X-RateLimit-Reset": "1700003600",
        },
    )
    github_http.enqueue(None, status=304, headers={"ETag": _REALISTIC_ETAG})

    client._request("GET", "/repos/owner/repo/issues", etag=True)
    assert client.get_last_rate_limit() is not None
    assert client.get_last_rate_limit()["remaining"] == 100

    result = client._request("GET", "/repos/owner/repo/issues", etag=True)
    assert result == [{"number": 42, "title": "cached"}]
    assert client.get_last_rate_limit()["remaining"] == 100
    assert len(github_http.requests) == 2


def test_list_all_issues_uses_etag(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_all_issues calls _request with etag=True."""
    client = _make_client()
    seen: list[bool] = []

    def fake_request(method, path, **kwargs):
        seen.append(bool(kwargs.get("etag")))
        if kwargs.get("return_link_header"):
            return [{"number": 1, "labels": []}], None
        return [{"number": 1, "labels": []}]

    monkeypatch.setattr(client, "_request", fake_request)
    result = client.list_all_issues("open")
    assert result == [{"number": 1, "labels": []}]
    assert any(seen)


def test_issue_get_sends_if_none_match_and_uses_304_body(
    github_http: Any,
) -> None:
    """Refs nexus #8987 (consolidated from test_github_client_etag_all_gets)."""
    issue = {"number": 7, "state": "open", "labels": [{"name": "design:done"}]}
    github_http.enqueue(issue, headers={"ETag": _ETAG, "X-RateLimit-Remaining": "4999"})
    github_http.enqueue(None, status=304)
    client = GitHubClient(token="tok", repo="owner/repo")

    first = client.issue_get(7, fields=["state", "labels"])
    second = client.issue_get(7, fields=["state", "labels"])

    assert first == second == {"state": "OPEN", "labels": [{"name": "design:done"}]}
    assert _inm(github_http.requests[0]) is None
    assert _inm(github_http.requests[1]) == _ETAG


def test_paginated_reads_use_etag(github_http: Any) -> None:
    comments = [{"user": {"login": "a"}, "created_at": "t", "body": "b"}]
    github_http.enqueue(comments, headers={"ETag": _ETAG, "X-RateLimit-Remaining": "4999"})
    github_http.enqueue(None, status=304)
    client = GitHubClient(token="tok", repo="owner/repo")

    assert client.get_issue_comments(1) == client.get_issue_comments(1)
    assert _inm(github_http.requests[1]) == _ETAG


def test_raw_get_does_not_use_etag(github_http: Any) -> None:
    github_http.enqueue("d", headers={"ETag": _ETAG})
    github_http.enqueue("d", headers={"ETag": _ETAG})
    client = GitHubClient(token="tok", repo="owner/repo")

    client._request("GET", "/repos/owner/repo/pulls/1", raw=True)
    client._request("GET", "/repos/owner/repo/pulls/1", raw=True)

    assert _inm(github_http.requests[1]) is None
