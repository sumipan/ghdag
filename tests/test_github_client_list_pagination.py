"""Pagination tests for GitHubClient list methods.

Two-page fixture: page 1 returns 100 items (or 30 for issue_get comments),
page 2 returns 50 (or 28 for issue_get comments) items via a Link header.
"""

from __future__ import annotations

import io
import zipfile
from typing import Any

import pytest

from ghdag.github_client import GitHubClient

_LINK_NEXT = '<https://api.github.com/fake-next?page=2>; rel="next"'
_NEXT_URL = "https://api.github.com/fake-next?page=2"


def _items(n: int, key: str = "number", start: int = 1) -> list[dict]:
    return [{key: i} for i in range(start, start + n)]


def _pr_items(n: int, start: int = 1) -> list[dict]:
    return [
        {
            "number": i,
            "title": f"PR {i}",
            "html_url": f"https://github.com/o/r/pull/{i}",
            "state": "closed",
            "head": {"ref": f"branch-{i}"},
            "mergeable_state": None,
            "mergeable": None,
            "additions": None,
            "deletions": None,
        }
        for i in range(start, start + n)
    ]


def _enqueue_link_pages(
    github_http: Any, first: object, second: object, *, link: str = _LINK_NEXT
) -> None:
    github_http.enqueue(first, headers={"Link": link})
    github_http.enqueue(second)


@pytest.fixture
def client() -> GitHubClient:
    return GitHubClient(token="tok", repo="o/r")


def test_milestone_list_fetches_all_pages(
    github_http: Any, client: GitHubClient
) -> None:
    page1 = _items(100, "number")
    page2 = _items(50, "number", start=101)
    _enqueue_link_pages(github_http, page1, page2)
    result = client.milestone_list()
    assert len(result) == 150


def test_list_issues_fetches_all_pages(
    github_http: Any, client: GitHubClient
) -> None:
    page1 = _items(100, "number")
    page2 = _items(50, "number", start=101)
    _enqueue_link_pages(github_http, page1, page2)
    result = client.list_issues("x", "all")
    assert len(result) == 150


def test_pr_checks_fetches_all_pages(
    github_http: Any, client: GitHubClient
) -> None:
    pr_data = {"number": 1, "head": {"sha": "abc123"}}
    page1 = [{"name": f"check-{i}", "conclusion": "success"} for i in range(100)]
    page2 = [{"name": "check-last", "conclusion": "failure"}]
    github_http.enqueue(pr_data)
    _enqueue_link_pages(github_http, {"check_runs": page1}, {"check_runs": page2})
    result = client.pr_checks(1)
    assert len(result) == 101
    assert result[-1]["conclusion"] == "failure"


def test_run_logs_failed_fetches_all_pages(
    github_http: Any, client: GitHubClient
) -> None:
    page1_jobs = [{"name": f"job-{i}", "conclusion": "success"} for i in range(100)]
    page2_jobs = [{"name": "failing-job", "conclusion": "failure"}]
    _enqueue_link_pages(github_http, {"jobs": page1_jobs}, {"jobs": page2_jobs})

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("failing-job/1_step.txt", "error output here")
    github_http.enqueue(zip_buf.getvalue())

    result = client.run_logs_failed(42)
    assert "error output here" in result
    assert len([r for r in github_http.requests if "logs" in r.full_url]) == 1


def test_pr_list_limit_100_returns_100(
    github_http: Any, client: GitHubClient
) -> None:
    """pr_list(limit=100) returns exactly 100 items from a single full page."""
    page1 = _pr_items(100)
    github_http.enqueue(page1)
    result = client.pr_list(limit=100, state="open")
    assert len(result) == 100


def test_pr_checks_falls_back_to_actions_runs_on_403(
    github_http: Any, client: GitHubClient
) -> None:

    pr_data = {"number": 1, "head": {"sha": "abc123"}}
    run = {
        "name": "CI",
        "status": "completed",
        "conclusion": "success",
        "html_url": "https://github.com/o/r/actions/runs/1",
        "id": 1,
    }
    github_http.enqueue(pr_data)
    github_http.enqueue({"message": "forbidden"}, status=403)
    github_http.enqueue({"workflow_runs": [run]})
    assert client.pr_checks(1) == [
        {
            "name": "CI",
            "status": "completed",
            "conclusion": "success",
            "html_url": "https://github.com/o/r/actions/runs/1",
        }
    ]


def test_pr_checks_raises_other_errors(
    github_http: Any, client: GitHubClient
) -> None:
    from ghdag.github_client import GitHubApiError

    pr_data = {"number": 1, "head": {"sha": "abc123"}}
    github_http.enqueue(pr_data)
    github_http.enqueue({"message": "server error"}, status=500)
    with pytest.raises(GitHubApiError):
        client.pr_checks(1)
