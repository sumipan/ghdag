import json
import re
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
