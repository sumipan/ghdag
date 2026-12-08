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


def _make_client() -> GitHubClient:
    return GitHubClient(token="token", repo="owner/repo")


def _inm(req: Any) -> str | None:
    return {k.lower(): v for k, v in req.headers.items()}.get("if-none-match")


@pytest.fixture(autouse=True)
def _no_env_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GHDAG_ETAG_CACHE", raising=False)


def test_list_all_issues_revalidates_with_etag(github_http: Any) -> None:
    """Repeated list_all_issues sends If-None-Match and reuses cached bodies on 304."""
    client = _make_client()
    issues = [{"number": 1, "labels": []}]
    github_http.reply(
        issues,
        headers={
            "ETag": _REALISTIC_ETAG,
            "X-RateLimit-Remaining": "100",
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Used": "4900",
            "X-RateLimit-Reset": "1700003600",
        },
    )
    github_http.reply(None, status=304, headers={"ETag": _REALISTIC_ETAG})

    first = client.list_all_issues("open")
    assert client.get_last_rate_limit() is not None
    assert client.get_last_rate_limit()["remaining"] == 100

    second = client.list_all_issues("open")
    assert first == second == issues
    assert client.get_last_rate_limit()["remaining"] == 100
    assert _inm(github_http.requests[1]) == _REALISTIC_ETAG
    assert len(github_http.requests) == 2
