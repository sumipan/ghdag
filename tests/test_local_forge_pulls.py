"""Contract tests for the pull request side of LocalForge."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ghdag.forge.local import LocalForge


@pytest.fixture(autouse=True)
def _isolated_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in list(os.environ):
        if key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")):
            monkeypatch.delenv(key)


def git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=root,
        env=dict(os.environ),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def commit_file(root: Path, name: str, content: str, message: str) -> None:
    (root / name).write_text(content, encoding="utf-8")
    git(root, "add", name)
    git(root, "commit", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repository on ``main`` with one commit of ``a.txt``."""
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Tester")
    git(tmp_path, "config", "user.email", "tester@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    commit_file(tmp_path, "a.txt", "one\n", "initial")
    return tmp_path


def make_branch(root: Path, name: str, filename: str, content: str) -> None:
    git(root, "checkout", "-b", name)
    commit_file(root, filename, content, f"change on {name}")
    git(root, "checkout", "main")


@pytest.fixture
def feature_repo(repo: Path) -> Path:
    make_branch(repo, "feat", "b.txt", "added line\n")
    return repo


def conflicting_repo(root: Path) -> Path:
    make_branch(root, "feat", "a.txt", "from feat\n")
    commit_file(root, "a.txt", "from main\n", "main change")
    return root


# --- 1. create / get ---


def test_create_returns_url_and_get_returns_fields(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    url = forge.pr_create("main", "feat", "My title", "My body")
    number = int(url.rsplit("/", 1)[1])
    assert url == f"https://github.com/local/forge/pull/{number}"
    pr = forge.pr_get(number)
    assert pr["title"] == "My title"
    assert pr["body"] == "My body"
    assert pr["headRefName"] == "feat"
    assert pr["baseRefName"] == "main"
    assert pr["state"] == "OPEN"


def test_create_allocates_increasing_numbers(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    first = int(forge.pr_create("main", "a", "t1", "").rsplit("/", 1)[1])
    second = int(forge.pr_create("main", "b", "t2", "").rsplit("/", 1)[1])
    assert second == first + 1
    assert (tmp_path / ".forge" / "counter").exists()


def test_create_uses_custom_repo_in_url(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path, repo="acme/widgets")
    url = forge.pr_create("main", "feat", "t", "b")
    assert url.startswith("https://github.com/acme/widgets/pull/")


def test_create_strips_owner_prefix_from_head(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    number = int(forge.pr_create("main", "me:feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_get(number)["headRefName"] == "feat"


# --- 2. list filters ---


def test_list_state_defaults_to_open(feature_repo: Path) -> None:
    git(feature_repo, "checkout", "-b", "other")
    commit_file(feature_repo, "c.txt", "c\n", "other change")
    git(feature_repo, "checkout", "main")
    forge = LocalForge(feature_repo)
    open_n = int(forge.pr_create("main", "feat", "Open One", "").rsplit("/", 1)[1])
    done_n = int(forge.pr_create("main", "other", "Done Two", "").rsplit("/", 1)[1])
    forge.pr_merge(done_n)
    assert [p["number"] for p in forge.pr_list()] == [open_n]


def test_list_state_all_and_closed(feature_repo: Path) -> None:
    git(feature_repo, "checkout", "-b", "other")
    commit_file(feature_repo, "c.txt", "c\n", "other change")
    git(feature_repo, "checkout", "main")
    forge = LocalForge(feature_repo)
    open_n = int(forge.pr_create("main", "feat", "Open One", "").rsplit("/", 1)[1])
    done_n = int(forge.pr_create("main", "other", "Done Two", "").rsplit("/", 1)[1])
    forge.pr_merge(done_n)
    assert {p["number"] for p in forge.pr_list(state="all")} == {open_n, done_n}
    assert [p["number"] for p in forge.pr_list(state="closed")] == [done_n]


def test_list_head_filter_with_and_without_owner(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    wanted = int(forge.pr_create("main", "feat", "t1", "").rsplit("/", 1)[1])
    forge.pr_create("main", "unrelated", "t2", "")
    assert [p["number"] for p in forge.pr_list(head="feat")] == [wanted]
    assert [p["number"] for p in forge.pr_list(head="me:feat")] == [wanted]


def test_list_search_matches_title_case_insensitively(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    wanted = int(forge.pr_create("main", "x1", "Fix Parser Bug", "").rsplit("/", 1)[1])
    forge.pr_create("main", "x2", "Add docs", "")
    assert [p["number"] for p in forge.pr_list(search="parser")] == [wanted]


def test_list_search_matches_head_ref(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    wanted = int(forge.pr_create("main", "topic-widget", "t1", "").rsplit("/", 1)[1])
    forge.pr_create("main", "other", "t2", "")
    assert [p["number"] for p in forge.pr_list(search="WIDGET")] == [wanted]


def test_list_limit(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    for i in range(3):
        forge.pr_create("main", f"b{i}", f"t{i}", "")
    assert len(forge.pr_list()) == 3
    assert len(forge.pr_list(limit=1)) == 1


# --- 3. update ---


def test_update_title_only_keeps_body(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    n = int(forge.pr_create("main", "feat", "old", "keep me").rsplit("/", 1)[1])
    forge.pr_update(n, title="new")
    pr = forge.pr_get(n)
    assert pr["title"] == "new"
    assert pr["body"] == "keep me"
    issue = forge.issue_get(n)
    assert issue["title"] == "new"
    assert issue["body"] == "keep me"


def test_update_body_only_keeps_title(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    n = int(forge.pr_create("main", "feat", "keep title", "old").rsplit("/", 1)[1])
    forge.pr_update(n, body="new body")
    pr = forge.pr_get(n)
    assert pr["title"] == "keep title"
    assert pr["body"] == "new body"
    issue = forge.issue_get(n)
    assert issue["title"] == "keep title"
    assert issue["body"] == "new body"


# --- 4. diff ---


def test_diff_contains_changed_file_and_added_line(feature_repo: Path) -> None:
    forge = LocalForge(feature_repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    diff = forge.pr_diff(n)
    assert "b.txt" in diff
    assert "+added line" in diff


def test_diff_without_git_is_empty(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_diff(n) == ""


# --- 5. mergeability ---


def test_mergeable_without_conflict(feature_repo: Path) -> None:
    forge = LocalForge(feature_repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_get(n)["mergeable"] == "MERGEABLE"
    assert forge.pr_list()[0]["mergeable"] == "MERGEABLE"


def test_mergeable_conflicting(repo: Path) -> None:
    conflicting_repo(repo)
    forge = LocalForge(repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_get(n)["mergeable"] == "CONFLICTING"


def test_mergeable_conflicting_modify_delete(repo: Path) -> None:
    make_branch(repo, "feat", "a.txt", "from feat\n")
    git(repo, "rm", "a.txt")
    git(repo, "commit", "-m", "delete a.txt on main")
    forge = LocalForge(repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_get(n)["mergeable"] == "CONFLICTING"


def test_mergeable_unknown_without_git(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_get(n)["mergeable"] == "UNKNOWN"


# --- 6. merge ---


def test_merge_creates_merge_commit(feature_repo: Path) -> None:
    forge = LocalForge(feature_repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    forge.pr_merge(n)
    pr = forge.pr_get(n)
    head_oid = git(feature_repo, "rev-parse", "HEAD").strip()
    assert pr["state"] == "MERGED"
    assert pr["mergeCommit"] == {"oid": head_oid}
    parents = git(feature_repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(parents) == 3  # commit + two parents
    assert (feature_repo / "b.txt").exists()


def test_merge_deletes_head_branch_by_default(feature_repo: Path) -> None:
    forge = LocalForge(feature_repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    forge.pr_merge(n)
    assert git(feature_repo, "branch", "--list", "feat").strip() == ""


def test_merge_keeps_head_branch_when_requested(feature_repo: Path) -> None:
    forge = LocalForge(feature_repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    forge.pr_merge(n, delete_branch=False)
    assert "feat" in git(feature_repo, "branch", "--list", "feat")


def test_merge_conflict_raises_and_stays_open(repo: Path) -> None:
    conflicting_repo(repo)
    forge = LocalForge(repo)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    with pytest.raises(subprocess.CalledProcessError):
        forge.pr_merge(n)
    assert forge.pr_get(n)["state"] == "OPEN"


# --- 7. checks ---


def test_checks_default_is_success(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    checks = forge.pr_checks(n)
    assert len(checks) == 1
    assert checks[0]["conclusion"] == "success"


def test_checks_command_exit_zero_is_success(tmp_path: Path) -> None:
    forge = LocalForge(
        tmp_path, checks_command=[sys.executable, "-c", "raise SystemExit(0)"]
    )
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_checks(n)[0]["conclusion"] == "success"


def test_checks_command_nonzero_is_failure(tmp_path: Path) -> None:
    forge = LocalForge(
        tmp_path, checks_command=[sys.executable, "-c", "raise SystemExit(1)"]
    )
    n = int(forge.pr_create("main", "feat", "t", "b").rsplit("/", 1)[1])
    assert forge.pr_checks(n)[0]["conclusion"] == "failure"


def test_concurrent_issue_update_and_pr_update_both_survive(tmp_path: Path) -> None:
    import threading

    base = LocalForge(tmp_path)
    number = int(base.pr_create("main", "feat", "t0", "b").rsplit("/", 1)[1])
    labels = [f"l{i}" for i in range(40)]
    titles = [f"title{i}" for i in range(40)]
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def label_writer(chunk):
        f = LocalForge(tmp_path)
        try:
            barrier.wait()
            for name in chunk:
                f.issue_update(number, labels_add=[name])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def title_writer(chunk):
        f = LocalForge(tmp_path)
        try:
            barrier.wait()
            for t in chunk:
                f.pr_update(number, title=t)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=label_writer, args=(labels[0::2],)),
        threading.Thread(target=label_writer, args=(labels[1::2],)),
        threading.Thread(target=title_writer, args=(titles[0::2],)),
        threading.Thread(target=title_writer, args=(titles[1::2],)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    fresh = LocalForge(tmp_path)
    issue = fresh.issue_get(number)
    assert {x["name"] for x in issue["labels"]} == set(labels)
    assert issue["title"] in titles
    assert fresh.pr_get(number)["title"] == issue["title"]
