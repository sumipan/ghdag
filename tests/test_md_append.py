from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path

import pytest

import ghdag.files.append as append_mod
from ghdag.core.models.files import AppendStatus
from ghdag.files.append import md_append
from ghdag.io.atomic import atomic_write_text


def _setup(tmp_path: Path, text: str) -> Path:
    f = tmp_path / "doc.md"
    f.write_text(text, encoding="utf-8")
    return f


def test_append_into_existing_section(tmp_path: Path) -> None:
    f = _setup(tmp_path, "## A\nold\n## B\nb\n")
    r = md_append("doc.md", "A", "new", repo_root=tmp_path)
    assert r.status == AppendStatus.APPENDED
    text = f.read_text(encoding="utf-8")
    assert text.index("new") < text.index("## B")
    assert text.index("old") < text.index("new")


def test_append_creates_missing_section(tmp_path: Path) -> None:
    f = _setup(tmp_path, "## A\nold\n")
    r = md_append("doc.md", "Z", "zed", repo_root=tmp_path)
    assert r.status == AppendStatus.APPENDED
    assert f.read_text(encoding="utf-8").endswith("## Z\n" + "<!-- ghdag:append sha256=" + r.body_hash + " -->\nzed\n")


def test_same_key_is_noop(tmp_path: Path) -> None:
    f = _setup(tmp_path, "## A\nold\n")
    md_append("doc.md", "A", "x", idempotency_key="k", repo_root=tmp_path)
    before = f.read_bytes()
    r = md_append("doc.md", "A", "x", idempotency_key="k", repo_root=tmp_path)
    assert r.status == AppendStatus.NOOP
    assert f.read_bytes() == before


def test_failed_write_keeps_original_and_no_temp(tmp_path: Path) -> None:
    f = _setup(tmp_path, "## A\nold\n")
    before = f.read_bytes()
    with pytest.raises(UnicodeEncodeError):
        md_append("doc.md", "\ud800", "x", repo_root=tmp_path)
    assert f.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["doc.md"]


def test_stale_inode_is_relocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = _setup(tmp_path, "## A\nold\n")
    calls = {"n": 0}

    class FakeFcntl:
        LOCK_EX = fcntl.LOCK_EX
        LOCK_UN = fcntl.LOCK_UN

        @staticmethod
        def flock(fd: int, op: int) -> None:
            if op == fcntl.LOCK_EX and calls["n"] == 0:
                calls["n"] += 1
                atomic_write_text(f, "## A\nold\nwriter-a\n")
            fcntl.flock(fd, op)

    monkeypatch.setattr(append_mod, "fcntl", FakeFcntl)
    md_append("doc.md", "A", "mine", repo_root=tmp_path)
    text = f.read_text(encoding="utf-8")
    assert "writer-a" in text
    assert "mine" in text


def test_permission_bits_preserved(tmp_path: Path) -> None:
    f = _setup(tmp_path, "## A\nold\n")
    os.chmod(f, 0o640)
    md_append("doc.md", "A", "new", repo_root=tmp_path)
    assert stat.S_IMODE(f.stat().st_mode) == 0o640
