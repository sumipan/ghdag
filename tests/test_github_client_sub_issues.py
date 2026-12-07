"""Contract tests for GitHubClient sub-issue REST methods (#3125 / #3076).

Fixtures mirror real API probes (2026-09-10, CLAUDE.md §10) against
a synthetic parent / child pair (id=5407000506):

| operation | result |
|---|---|
| POST sub_issues | 201, parent JSON with sub_issues_summary |
| duplicate POST | 422 ``Issue may not contain duplicate sub-issues...`` |
| number as child_id | 403 ``Resource not accessible by integration`` |
| GET issue | sub_issues_summary ``{total:3, completed:3, percent_completed:100}`` |
| GET sub_issues | children include number/state/id |
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from ghdag.core.exceptions import PermissionDeniedError
from ghdag.github_client import GitHubClient

_PARENT = 3017
_CHILD_NUMBER = 3033
_CHILD_ID = 5407000506
_REAL_SUMMARY = {"total": 3, "completed": 3, "percent_completed": 100}
_EMPTY_SUMMARY = {"total": 0, "completed": 0, "percent_completed": 0}
_DUP_MSG = "Issue may not contain duplicate sub-issues and Sub issue may only have one parent"
_FORBIDDEN_MSG = "Resource not accessible by integration"

_PARENT_AFTER_ADD = {
    "number": _PARENT,
    "id": 5400000001,
    "state": "closed",
    "sub_issues_summary": {"total": 1, "completed": 0, "percent_completed": 0},
}

_SUB_ISSUES_LIST = [
    {"number": 3033, "state": "closed", "id": 5407000506, "title": "child-a"},
    {"number": 3036, "state": "closed", "id": 5407000999, "title": "child-b"},
    {"number": 3037, "state": "closed", "id": 5407001000, "title": "child-c"},
]


@pytest.fixture
def client() -> GitHubClient:
    return GitHubClient(token="tok", repo="o/r")


def test_add_sub_issue_created_returns_parent_with_summary(
    client: GitHubClient, github_http: Any
) -> None:
    """POST 201 → parent JSON; sub_issues_summary.total reflects the link."""
    github_http.enqueue(_PARENT_AFTER_ADD, status=201)
    result = client.add_sub_issue(_PARENT, _CHILD_ID)
    assert result is not None
    assert result["sub_issues_summary"]["total"] == 1
    req = github_http.requests[0]
    assert req.get_method() == "POST"
    assert req.full_url.endswith(f"/issues/{_PARENT}/sub_issues")
    assert json.loads(req.data.decode()) == {"sub_issue_id": _CHILD_ID}


def test_add_sub_issue_duplicate_response_is_idempotent(
    client: GitHubClient, github_http: Any
) -> None:
    """Second link of the same child → 422, no exception (idempotent success)."""
    github_http.enqueue({"message": _DUP_MSG}, status=422)
    result = client.add_sub_issue(_PARENT, _CHILD_ID)
    assert result is None


def test_add_sub_issue_forbidden_when_child_is_issue_number(
    client: GitHubClient, github_http: Any
) -> None:
    """Passing issue ``number`` as child_id → 403 with an explicit error message."""
    github_http.enqueue({"message": _FORBIDDEN_MSG}, status=403)
    with pytest.raises(PermissionDeniedError) as exc_info:
        client.add_sub_issue(_PARENT, _CHILD_NUMBER)
    msg = str(exc_info.value)
    assert "child_id" in msg
    assert exc_info.value.status_code == 403


def test_list_sub_issues_returns_number_state_id(
    client: GitHubClient, github_http: Any
) -> None:
    github_http.enqueue(list(_SUB_ISSUES_LIST))
    items = client.list_sub_issues(_PARENT)
    assert len(items) == 3
    for item in items:
        assert "number" in item
        assert "state" in item
        assert "id" in item
    assert {i["number"] for i in items} == {3033, 3036, 3037}


def test_sub_issues_summary_unlinked_returns_zeros(
    client: GitHubClient, github_http: Any
) -> None:
    github_http.enqueue({"number": 1, "state": "open", "body": "x"})
    assert client.sub_issues_summary(1) == _EMPTY_SUMMARY


def test_sub_issues_summary_linked_returns_probe_shape(
    client: GitHubClient, github_http: Any
) -> None:
    github_http.enqueue({"number": _PARENT, "sub_issues_summary": dict(_REAL_SUMMARY)})
    assert client.sub_issues_summary(_PARENT) == _REAL_SUMMARY


def test_remove_sub_issue_deletes_with_child_id(
    client: GitHubClient, github_http: Any
) -> None:
    github_http.enqueue(
        {"number": _PARENT, "sub_issues_summary": _EMPTY_SUMMARY},
    )
    client.remove_sub_issue(_PARENT, _CHILD_ID)
    req = github_http.requests[0]
    assert req.get_method() == "DELETE"
    assert req.full_url.endswith(f"/issues/{_PARENT}/sub_issue")
    assert json.loads(req.data.decode()) == {"sub_issue_id": _CHILD_ID}


def test_issue_get_fields_sub_issues_summary_default(
    client: GitHubClient, github_http: Any
) -> None:
    """``issue view --json sub_issues_summary`` relies on issue_get field filtering."""
    github_http.enqueue({"number": 1, "body": "x"})
    data = client.issue_get(1, fields=["sub_issues_summary"])
    assert data == {"sub_issues_summary": _EMPTY_SUMMARY}
