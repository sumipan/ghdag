"""Contract tests for the issue side of LocalForge."""

from __future__ import annotations

import pytest

from ghdag.core.exceptions import ConfigError, GitHubApiError
from ghdag.core.ports.forge import ISSUE_CLOSE_REASONS
from ghdag.forge.local import LocalForge


@pytest.fixture
def forge(tmp_path) -> LocalForge:
    return LocalForge(tmp_path)


def _new(forge: LocalForge, title: str = "t", **kw) -> int:
    return forge.issue_create(title, "body", **kw)


# 1. issue_get field selection


def test_issue_get_full_dict_has_all_keys(forge):
    n = _new(forge, "hello", labels=["a"])
    got = forge.issue_get(n)
    assert set(got) == {
        "number", "id", "title", "body", "state", "state_reason",
        "labels", "milestone",
    }
    assert got["number"] == n
    assert got["id"] == n
    assert got["title"] == "hello"
    assert got["body"] == "body"
    assert got["labels"] == [{"name": "a"}]
    assert got["milestone"] is None


def test_issue_get_fields_returns_only_requested_keys(forge):
    n = _new(forge, "hello")
    assert set(forge.issue_get(n, ["title", "number"])) == {"title", "number"}
    assert forge.issue_get(n, ["title"])["title"] == "hello"


def test_issue_get_field_casing_for_open_and_closed(forge):
    n = _new(forge)
    opened = forge.issue_get(n, ["state", "closed", "stateReason", "state_reason"])
    assert opened == {
        "state": "OPEN",
        "closed": False,
        "stateReason": None,
        "state_reason": None,
    }
    forge.issue_close(n)
    closed = forge.issue_get(n, ["state", "closed", "stateReason"])
    assert closed == {"state": "CLOSED", "closed": True, "stateReason": "COMPLETED"}


def test_issue_get_unknown_number_raises_404(forge):
    with pytest.raises(GitHubApiError) as exc:
        forge.issue_get(9999)
    assert exc.value.status_code == 404


# 2. comment order


def test_issue_comment_returns_int_id(forge):
    n = _new(forge)
    res = forge.issue_comment(n, "x")
    assert isinstance(res["id"], int)
    assert res["body"] == "x"


def test_comments_keep_insertion_order_with_increasing_ids(forge):
    n = _new(forge)
    for body in ("first", "second", "third"):
        forge.issue_comment(n, body)
    comments = forge.get_issue_comments(n)
    assert [c["body"] for c in comments] == ["first", "second", "third"]
    ids = [c["id"] for c in comments]
    assert ids == sorted(set(ids))
    assert set(comments[0]) == {"id", "author", "created_at", "body"}
    got = forge.issue_get(n, ["comments"])["comments"]
    assert [c["body"] for c in got] == ["first", "second", "third"]


def test_issue_without_comments_returns_empty_list(forge):
    n = _new(forge)
    assert forge.get_issue_comments(n) == []
    assert forge.issue_get(n, ["comments"]) == {"comments": []}


def test_comment_on_unknown_issue_raises_404(forge):
    with pytest.raises(GitHubApiError) as exc:
        forge.issue_comment(4242, "x")
    assert exc.value.status_code == 404


# 3. comment update / delete


def test_comment_update_changes_only_target(forge):
    n = _new(forge)
    ids = [forge.issue_comment(n, b)["id"] for b in ("a", "b", "c")]
    res = forge.issue_comment_update(n, ids[1], "B2")
    assert res["id"] == ids[1]
    assert res["body"] == "B2"
    assert [c["body"] for c in forge.get_issue_comments(n)] == ["a", "B2", "c"]


def test_comment_delete_removes_only_target(forge):
    n = _new(forge)
    ids = [forge.issue_comment(n, b)["id"] for b in ("a", "b", "c")]
    forge.issue_comment_delete(n, ids[0])
    remaining = forge.get_issue_comments(n)
    assert [c["body"] for c in remaining] == ["b", "c"]
    assert [c["id"] for c in remaining] == ids[1:]


def test_comment_update_and_delete_unknown_id_raise_404(forge):
    n = _new(forge)
    forge.issue_comment(n, "a")
    with pytest.raises(GitHubApiError) as exc:
        forge.issue_comment_update(n, 1, "z")
    assert exc.value.status_code == 404
    with pytest.raises(GitHubApiError) as exc:
        forge.issue_comment_delete(n, 1)
    assert exc.value.status_code == 404
    assert [c["body"] for c in forge.get_issue_comments(n)] == ["a"]


def test_comment_update_on_issue_without_comments_raises_404(forge):
    n = _new(forge)
    with pytest.raises(GitHubApiError) as exc:
        forge.issue_comment_update(n, 5, "z")
    assert exc.value.status_code == 404


# 4. close and reopen


def test_close_defaults_to_completed(forge):
    n = _new(forge)
    forge.issue_close(n)
    got = forge.issue_get(n)
    assert got["state"] == "closed"
    assert got["state_reason"] == "completed"


def test_close_records_each_valid_reason(forge):
    for reason in ISSUE_CLOSE_REASONS:
        n = _new(forge)
        forge.issue_close(n, reason=reason)
        assert forge.issue_get(n, ["state_reason"]) == {"state_reason": reason}


def test_close_invalid_reason_raises_and_leaves_issue_open(forge):
    n = _new(forge)
    with pytest.raises(ConfigError) as exc:
        forge.issue_close(n, reason="bogus")
    assert exc.value.code == "FORGE_CLOSE_REASON_INVALID"
    got = forge.issue_get(n)
    assert got["state"] == "open"
    assert got["state_reason"] is None


def test_close_unknown_issue_raises_404(forge):
    with pytest.raises(GitHubApiError) as exc:
        forge.issue_close(777)
    assert exc.value.status_code == 404


def test_reopen_clears_state_reason(forge):
    n = _new(forge)
    forge.issue_close(n, reason="not_planned")
    forge.reopen_issue(n)
    got = forge.issue_get(n)
    assert got["state"] == "open"
    assert got["state_reason"] is None
    assert forge.issue_get(n, ["closedAt"]) == {"closedAt": None}


# 5. listing


def test_list_issues_filters_by_label_and_state(forge):
    a = _new(forge, labels=["bug"])
    b = _new(forge, labels=["bug"])
    c = _new(forge, labels=["other"])
    forge.issue_close(b)
    nums = lambda items: sorted(i["number"] for i in items)  # noqa: E731
    assert nums(forge.list_issues("bug")) == [a]
    assert nums(forge.list_issues("bug", "closed")) == [b]
    assert nums(forge.list_issues("bug", "all")) == [a, b]
    assert nums(forge.list_issues("other")) == [c]
    assert forge.list_issues("missing", "all") == []


def test_list_all_issues_state_filter(forge):
    a = _new(forge)
    b = _new(forge)
    forge.issue_close(b)
    nums = lambda items: sorted(i["number"] for i in items)  # noqa: E731
    assert nums(forge.list_all_issues()) == [a]
    assert nums(forge.list_all_issues("closed")) == [b]
    assert nums(forge.list_all_issues("all")) == [a, b]


def test_label_updates_are_visible_in_list_issues(forge):
    n = _new(forge, labels=["old"])
    forge.issue_update(n, labels_add=["new"], labels_remove=["old"])
    assert [i["number"] for i in forge.list_issues("new")] == [n]
    assert [i["number"] for i in forge.list_issues("old")] == []
    forge.update_label(n, "new", "newer")
    assert [i["number"] for i in forge.list_issues("newer")] == [n]
    forge.remove_label(n, "newer")
    assert forge.list_issues("newer") == []


def test_issue_update_changes_title_and_body_only_when_given(forge):
    n = _new(forge, "t")
    forge.issue_update(n, title="T2")
    got = forge.issue_get(n)
    assert (got["title"], got["body"]) == ("T2", "body")
    forge.issue_update(n, body="B2")
    got = forge.issue_get(n)
    assert (got["title"], got["body"]) == ("T2", "B2")


# 6. sub-issues


def test_add_sub_issue_returns_parent_then_none_on_duplicate(forge):
    p, c = _new(forge), _new(forge)
    res = forge.add_sub_issue(p, c)
    assert res is not None and res["number"] == p
    assert forge.add_sub_issue(p, c) is None
    assert [i["number"] for i in forge.list_sub_issues(p)] == [c]


def test_list_sub_issues_keeps_add_order(forge):
    p = _new(forge)
    kids = [_new(forge) for _ in range(3)]
    for k in reversed(kids):
        forge.add_sub_issue(p, k)
    assert [i["number"] for i in forge.list_sub_issues(p)] == list(reversed(kids))


def test_remove_sub_issue(forge):
    p, c, d = _new(forge), _new(forge), _new(forge)
    forge.add_sub_issue(p, c)
    assert forge.remove_sub_issue(p, d) is None
    res = forge.remove_sub_issue(p, c)
    assert res is not None and res["number"] == p
    assert forge.list_sub_issues(p) == []
    assert forge.remove_sub_issue(p, c) is None


def test_sub_issues_summary_empty(forge):
    p = _new(forge)
    assert forge.sub_issues_summary(p) == {
        "total": 0, "completed": 0, "percent_completed": 0,
    }


def test_sub_issues_summary_counts_closed_children(forge):
    p = _new(forge)
    kids = [_new(forge) for _ in range(3)]
    for k in kids:
        forge.add_sub_issue(p, k)
    forge.issue_close(kids[0])
    assert forge.sub_issues_summary(p) == {
        "total": 3, "completed": 1, "percent_completed": 33,
    }


def test_add_missing_sub_issue_raises_404_and_links_nothing(forge):
    p = _new(forge)
    with pytest.raises(GitHubApiError) as exc:
        forge.add_sub_issue(p, 9999)
    assert exc.value.status_code == 404
    assert forge.list_sub_issues(p) == []
    with pytest.raises(GitHubApiError) as exc:
        forge.add_sub_issue(9999, p)
    assert exc.value.status_code == 404


# 7. milestones


def test_milestone_numbers_ascend_from_one(forge):
    assert forge.milestone_list() == []
    assert forge.milestone_create("v1") == 1
    assert forge.milestone_create("v2", "second") == 2
    listed = forge.milestone_list()
    assert [(m["number"], m["title"]) for m in listed] == [(1, "v1"), (2, "v2")]
    assert listed[1]["description"] == "second"


def test_issue_milestone_set_on_create_and_update(forge):
    m1 = forge.milestone_create("v1")
    m2 = forge.milestone_create("v2")
    n = _new(forge, milestone=m1)
    assert forge.issue_get(n, ["milestone"]) == {
        "milestone": {"number": m1, "title": "v1"}
    }
    forge.issue_update(n, milestone=m2)
    assert forge.issue_get(n, ["milestone"]) == {
        "milestone": {"number": m2, "title": "v2"}
    }


def test_issue_without_milestone_returns_none(forge):
    forge.milestone_create("v1")
    n = _new(forge)
    assert forge.issue_get(n, ["milestone"]) == {"milestone": None}
    forge.issue_update(n, title="x")
    assert forge.issue_get(n, ["milestone"]) == {"milestone": None}


# extras: timeline and derived fields


def test_issue_timeline_lists_comments_in_order(forge):
    n = _new(forge)
    forge.issue_comment(n, "one")
    forge.issue_comment(n, "two")
    events = forge.issue_timeline(n)
    assert [(e["event"], e["body"]) for e in events] == [
        ("commented", "one"),
        ("commented", "two"),
    ]


def test_issue_get_derived_fields(tmp_path):
    forge = LocalForge(tmp_path, repo="own/proj")
    n = _new(forge)
    got = forge.issue_get(n, ["url", "author", "assignees", "id", "number"])
    assert got == {
        "url": f"https://github.com/own/proj/issues/{n}",
        "author": {"login": "local"},
        "assignees": [],
        "id": n,
        "number": n,
    }
    assert forge.issue_get(n, ["title"]) == {"title": "t"}
    assert forge.issue_get(n, ["createdAt", "updatedAt"]) == {
        "createdAt": None,
        "updatedAt": None,
    }
    assert forge.issue_get(n, ["labels"]) == {"labels": []}


def test_leftover_lock_files_do_not_block(tmp_path):
    forge = LocalForge(tmp_path)
    counter_lock = tmp_path / ".forge" / "counter.lock"
    comments_lock = tmp_path / ".forge" / "issues" / "1.comments.lock"
    counter_lock.touch()
    comments_lock.touch()
    n = _new(forge)
    assert n == 1
    forge.issue_comment(n, "hello")
    assert counter_lock.exists()
    assert comments_lock.exists()


# concurrent writers (separate LocalForge instances on one root)


def _run_threads(fns) -> None:
    import threading

    barrier = threading.Barrier(len(fns))
    errors: list[BaseException] = []

    def wrap(fn):
        def run():
            try:
                barrier.wait()
                fn()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        return run

    threads = [threading.Thread(target=wrap(f)) for f in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors


def test_concurrent_issue_update_keeps_every_label(tmp_path):
    n = _new(LocalForge(tmp_path))
    labels = [f"l{i}" for i in range(100)]

    def writer(chunk):
        f = LocalForge(tmp_path)

        def run():
            for name in chunk:
                f.issue_update(n, labels_add=[name])

        return run

    _run_threads([writer(labels[i::4]) for i in range(4)])
    got = {x["name"] for x in LocalForge(tmp_path).issue_get(n)["labels"]}
    assert got == set(labels)


def test_concurrent_add_sub_issue_keeps_every_child(tmp_path):
    base = LocalForge(tmp_path)
    parent = _new(base, "parent")
    children = [_new(base, f"c{i}") for i in range(40)]

    def writer(chunk):
        f = LocalForge(tmp_path)

        def run():
            for c in chunk:
                f.add_sub_issue(parent, c)

        return run

    _run_threads([writer(children[i::4]) for i in range(4)])
    got = {x["number"] for x in LocalForge(tmp_path).list_sub_issues(parent)}
    assert got == set(children)


def test_concurrent_milestone_create_gives_distinct_numbers(tmp_path):
    LocalForge(tmp_path)
    titles = [f"m{i}" for i in range(40)]

    def writer(chunk):
        f = LocalForge(tmp_path)

        def run():
            for t in chunk:
                f.milestone_create(t)

        return run

    _run_threads([writer(titles[i::4]) for i in range(4)])
    items = LocalForge(tmp_path).milestone_list()
    assert sorted(m["title"] for m in items) == sorted(titles)
    assert len({m["number"] for m in items}) == len(titles)
