import subprocess
from pathlib import Path

import pytest

from ghdag.vcs import ConflictError, GitCommandError, LocalGitSink, OwnershipError


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _sink(tmp_path: Path, prefixes=("notes/",)):
    return LocalGitSink.create(tmp_path, owner="t", allow_prefixes=list(prefixes))


def _other(tmp_path: Path) -> Path:
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(tmp_path / "remote.git"), str(other))
    _git(other, "config", "user.name", "o")
    _git(other, "config", "user.email", "o@example.invalid")
    return other


def _remote_write(other: Path, rel: str, text: str) -> None:
    target = other / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "o(x): change")
    _git(other, "push", "-q", "origin", "HEAD:main")


def _conflict_on(tmp_path: Path, rel: str):
    sink = _sink(tmp_path)
    _remote_write(_other(tmp_path), rel, "remote\n")
    target = sink.repo_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes("local\n".encode())
    with pytest.raises(ConflictError) as ei:
        sink.commit([rel], "t(x): c")
    return ei.value


def test_conflict_saves_file_with_space_in_name(tmp_path):
    err = _conflict_on(tmp_path, "notes/a b.md")
    assert err.inbox_paths[0].read_bytes() == b"local\n"


def test_conflict_saves_file_with_non_ascii_name(tmp_path):
    err = _conflict_on(tmp_path, "notes/\u65e5\u672c\u8a9e.md")
    assert err.inbox_paths[0].read_bytes() == b"local\n"


def test_conflict_unsavable_file_raises_before_reset(tmp_path):
    sink = _sink(tmp_path)
    work = sink.repo_root
    _remote_write(_other(tmp_path), "notes/c.md", "remote\n")
    (work / "inbox").write_text("in the way", encoding="utf-8")
    (work / "notes").mkdir()
    (work / "notes" / "c.md").write_text("local\n", encoding="utf-8")
    with pytest.raises(GitCommandError) as ei:
        sink.commit(["notes/c.md"], "t(x): c")
    assert "notes/c.md" in str(ei.value)
    assert _git(work, "log", "-1", "--format=%s") == "t(x): c"
    assert (work / "notes" / "c.md").read_text(encoding="utf-8") == "local\n"


def test_conflict_skips_file_deleted_in_head(tmp_path):
    sink = _sink(tmp_path)
    work = sink.repo_root
    other = _other(tmp_path)
    _remote_write(other, "notes/gone.md", "one\n")
    _git(work, "pull", "-q", "--rebase", "origin", "main")
    _remote_write(other, "notes/gone.md", "two\n")
    (work / "notes" / "gone.md").unlink()
    (work / "notes").mkdir(exist_ok=True)
    (work / "notes" / "keep.md").write_text("k\n", encoding="utf-8")
    with pytest.raises(ConflictError) as ei:
        sink.commit(["notes/gone.md", "notes/keep.md"], "t(x): d")
    assert all("gone.md" not in p.name for p in ei.value.inbox_paths)


def test_allow_prefix_without_slash_is_a_directory(tmp_path):
    sink = _sink(tmp_path, ["docs"])
    work = sink.repo_root
    (work / "docs").mkdir()
    (work / "docs" / "a.md").write_text("a\n", encoding="utf-8")
    (work / "docs-private").mkdir()
    (work / "docs-private" / "a.md").write_text("a\n", encoding="utf-8")
    sink._check_ownership(("docs/a.md",), "t(x): a")
    before = _git(work, "rev-parse", "HEAD")
    with pytest.raises(OwnershipError):
        sink.commit(["docs-private/a.md"], "t(x): a")
    assert _git(work, "rev-parse", "HEAD") == before


def test_allow_prefix_forms_agree(tmp_path):
    msg = "t(x): m"
    (tmp_path / "s").mkdir()
    slash = _sink(tmp_path / "s", ["docs/"])
    slash._check_ownership(("docs/a.md",), msg)
    with pytest.raises(OwnershipError):
        slash._check_ownership(("docs-private/a.md",), msg)
    (tmp_path / "d").mkdir()
    _sink(tmp_path / "d", ["."])._check_ownership(("any/path.md",), msg)
    (tmp_path / "f").mkdir()
    one = _sink(tmp_path / "f", ["notes/log.md"])
    one._check_ownership(("notes/log.md",), msg)
    with pytest.raises(OwnershipError):
        one._check_ownership(("notes/log.md.bak",), msg)
