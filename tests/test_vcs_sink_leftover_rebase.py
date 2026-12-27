import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from ghdag.vcs import ConflictError, GitCommandError, LocalGitSink


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)
    return proc.stdout.strip()


def _git_path(work: Path, name: str) -> Path:
    path = Path(_git(work, "rev-parse", "--git-path", name))
    return path if path.is_absolute() else work / path


def _remote_main(tmp_path: Path) -> str:
    return _git(tmp_path / "remote.git", "rev-parse", "refs/heads/main")


def _audit(tmp_path: Path) -> list[dict]:
    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _sink(tmp_path: Path):
    return LocalGitSink.create(
        tmp_path, owner="t", allow_prefixes=["notes/"], audit_path=tmp_path / "audit.jsonl"
    )


@pytest.mark.parametrize("dirname", ["rebase-merge", "rebase-apply"])
def test_leftover_autostash_is_recovered(tmp_path, dirname):
    sink = _sink(tmp_path)
    work = sink.repo_root
    log = work / "notes" / "log.md"
    log.parent.mkdir()
    log.write_text("one\n", encoding="utf-8")
    _git(work, "add", "notes/log.md")
    _git(work, "commit", "-q", "-m", "t(x): log")
    _git(work, "push", "-q", "origin", "HEAD:main")

    with log.open("a", encoding="utf-8") as fh:
        fh.write("two\n")
    sha = _git(work, "stash", "create")
    assert sha
    _git(work, "checkout", "--", "notes/log.md")
    leftover = _git_path(work, dirname)
    leftover.mkdir()
    (leftover / "autostash").write_text(sha + "\n", encoding="utf-8")

    (work / "notes" / "a.md").write_text("a\n", encoding="utf-8")
    result = sink.commit(["notes/a.md"], "t(x): a")

    assert result.pushed and result.committed
    assert result.recovered_rebase is True
    assert result.autostash_ref == sha
    assert _remote_main(tmp_path) == _git(work, "rev-parse", "HEAD")
    record = [r for r in _audit(tmp_path) if r["event_type"] == "vcs_commit"][-1]
    assert record["recovered_rebase"] is True
    assert record["autostash_ref"] == sha

    assert not _git_path(work, "rebase-merge").exists()
    assert not _git_path(work, "rebase-apply").exists()
    assert "rebasing" not in _git(work, "status").lower()
    assert sha in _git(work, "stash", "list", "--format=%H").split()
    assert log.read_text(encoding="utf-8") == "one\n"


def test_leftover_with_unmerged_paths_raises(tmp_path):
    sink = _sink(tmp_path)
    work = sink.repo_root
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(tmp_path / "remote.git"), str(other))
    _git(other, "config", "user.name", "o")
    _git(other, "config", "user.email", "o@example.invalid")
    (other / "notes").mkdir()
    (other / "notes" / "c.md").write_text("remote\n", encoding="utf-8")
    _git(other, "add", "notes/c.md")
    _git(other, "commit", "-q", "-m", "o(x): c")
    _git(other, "push", "-q", "origin", "HEAD:main")

    (work / "notes").mkdir()
    (work / "notes" / "c.md").write_text("local\n", encoding="utf-8")
    _git(work, "add", "notes/c.md")
    _git(work, "commit", "-q", "-m", "t(x): c")
    _git(work, "fetch", "-q", "origin")
    proc = subprocess.run(
        ["git", "rebase", "origin/main"], cwd=work, capture_output=True, text=True
    )
    assert proc.returncode != 0
    leftover = _git_path(work, "rebase-merge")
    assert leftover.is_dir()
    remote_before = _remote_main(tmp_path)

    (work / "notes" / "d.md").write_text("d\n", encoding="utf-8")
    with pytest.raises(GitCommandError) as ei:
        sink.commit(["notes/d.md"], "t(x): d")

    assert "rebase-merge" in str(ei.value)
    assert "notes/c.md" in str(ei.value)
    assert ei.value.hint
    assert _remote_main(tmp_path) == remote_before
    assert leftover.is_dir()


def test_conflict_saves_inbox_files_with_timestamp_prefix(tmp_path):
    sink = _sink(tmp_path)
    work = sink.repo_root
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(tmp_path / "remote.git"), str(other))
    _git(other, "config", "user.name", "o")
    _git(other, "config", "user.email", "o@example.invalid")
    (other / "notes").mkdir()
    (other / "notes" / "c.md").write_text("remote\n", encoding="utf-8")
    _git(other, "add", "notes/c.md")
    _git(other, "commit", "-q", "-m", "o(x): c")
    _git(other, "push", "-q", "origin", "HEAD:main")

    (work / "notes").mkdir()
    (work / "notes" / "c.md").write_text("local\n", encoding="utf-8")
    with pytest.raises(ConflictError) as ei:
        sink.commit(["notes/c.md"], "t(x): c")

    paths = ei.value.inbox_paths
    assert paths
    for p in paths:
        assert p.parent == sink.repo_root / "inbox"
        assert re.fullmatch(r"\d{8}T\d{6}-notes__c\.md", p.name)
    assert _worktrees(work) == [str(work.resolve())]


def test_no_leftover_is_unchanged(tmp_path):
    sink = _sink(tmp_path)
    work = sink.repo_root
    (work / "notes").mkdir()
    (work / "notes" / "a.md").write_text("a\n", encoding="utf-8")

    result = sink.commit(["notes/a.md"], "t(x): a")
    assert result.pushed is True
    assert result.recovered_rebase is False
    assert result.autostash_ref is None
    assert _git(work, "stash", "list") == ""
    record = [r for r in _audit(tmp_path) if r["event_type"] == "vcs_commit"][-1]
    assert record["recovered_rebase"] is False
    assert record["autostash_ref"] is None

    flushed = sink.flush()
    assert flushed.skipped is True
    assert flushed.reason == "no changes"
    assert flushed.recovered_rebase is False
    assert flushed.autostash_ref is None


def _worktrees(work: Path) -> list[str]:
    out = _git(work, "worktree", "list", "--porcelain")
    return [str(Path(line.split(" ", 1)[1]).resolve()) for line in out.splitlines() if line.startswith("worktree ")]


def _other_push(tmp_path: Path, rel: str, text: str) -> Path:
    other = tmp_path / "other"
    if not other.exists():
        _git(tmp_path, "clone", "-q", str(tmp_path / "remote.git"), str(other))
        _git(other, "config", "user.name", "o")
        _git(other, "config", "user.email", "o@example.invalid")
    target = other / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(other, "add", rel)
    _git(other, "commit", "-q", "-m", f"o(x): {rel}")
    _git(other, "push", "-q", "origin", "HEAD:main")
    return other


def _seed_feed(work: Path) -> Path:
    feed = work / "feed.txt"
    feed.write_text("base\n", encoding="utf-8")
    _git(work, "add", "feed.txt")
    _git(work, "commit", "-q", "-m", "t(x): feed")
    _git(work, "push", "-q", "origin", "HEAD:main")
    return feed


def _write_a(work: Path) -> None:
    (work / "notes").mkdir(exist_ok=True)
    (work / "notes" / "a.md").write_text("a\n", encoding="utf-8")


def test_unmoved_remote_pushes_without_rebase(tmp_path, monkeypatch):
    sink = _sink(tmp_path)
    work = sink.repo_root
    _write_a(work)
    trace = tmp_path / "trace.txt"
    with monkeypatch.context() as m:
        m.setenv("GIT_TRACE", str(trace))
        result = sink.commit(["notes/a.md"], "t(x): a")
    text = trace.read_text(encoding="utf-8")
    assert result.pushed is True
    assert re.search(r"git push", text)
    assert not re.search(r"git rebase", text)
    assert not re.search(r"git stash", text)
    assert _remote_main(tmp_path) == _git(work, "rev-parse", "HEAD")


@pytest.mark.parametrize("moved", [False, True])
def test_appended_lines_survive_sync(tmp_path, monkeypatch, moved):
    sink = _sink(tmp_path)
    work = sink.repo_root
    feed = _seed_feed(work)
    if moved:
        _other_push(tmp_path, "notes/b.md", "b\n")
    with feed.open("a", encoding="utf-8") as fh:
        fh.write("unstaged\n")
    _write_a(work)

    real_git = shutil.which("git")
    count = tmp_path / "count.txt"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"n=$(cat '{count}' 2>/dev/null || echo 0)\n"
        "n=$((n+1))\n"
        f"echo $n > '{count}'\n"
        f"echo \"line $n\" >> '{feed}'\n"
        f"exec '{real_git}' \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    with monkeypatch.context() as m:
        m.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        result = sink.commit(["notes/a.md"], "t(x): a")

    assert result.pushed is True
    n = int(count.read_text(encoding="utf-8"))
    assert n > 0
    lines = feed.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ["base", "unstaged"]
    assert lines[2:] == [f"line {i}" for i in range(1, n + 1)]
    assert _git(work, "stash", "list") == ""
    assert _remote_main(tmp_path) == _git(work, "rev-parse", "HEAD")


def test_moved_remote_clean_tree_is_rebased_and_pushed(tmp_path):
    sink = _sink(tmp_path)
    work = sink.repo_root
    other = _other_push(tmp_path, "notes/b.md", "b\n")
    other_head = _git(other, "rev-parse", "HEAD")
    _write_a(work)

    result = sink.commit(["notes/a.md"], "t(x): a")

    assert result.pushed is True
    head = _git(work, "rev-parse", "HEAD")
    assert _remote_main(tmp_path) == head
    tracked = _git(work, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "notes/a.md" in tracked and "notes/b.md" in tracked
    assert (work / "notes" / "b.md").is_file()
    _git(work, "merge-base", "--is-ancestor", other_head, head)
    assert _git(work, "stash", "list") == ""
    assert _worktrees(work) == [str(work.resolve())]


def test_local_change_to_incoming_file_raises(tmp_path):
    sink = _sink(tmp_path)
    work = sink.repo_root
    feed = _seed_feed(work)
    _other_push(tmp_path, "feed.txt", "base\nremote\n")
    remote_before = _remote_main(tmp_path)
    feed.write_text("base\nlocal\n", encoding="utf-8")
    head_before = _git(work, "rev-parse", "HEAD")
    _write_a(work)

    with pytest.raises(GitCommandError) as ei:
        sink.commit(["notes/a.md"], "t(x): a")

    assert "feed.txt" in str(ei.value)
    assert "still in the work tree" in str(ei.value)
    assert ei.value.hint
    assert feed.read_bytes() == b"base\nlocal\n"
    assert _remote_main(tmp_path) == remote_before
    assert _git(work, "stash", "list") == ""
    assert _worktrees(work) == [str(work.resolve())]
    assert _git(work, "rev-parse", "HEAD") != head_before  # commit made, branch not moved
