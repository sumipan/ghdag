"""Tests for the git sink gate (``vcs`` in ``.ghdag/``) and get_sink lookup (host Issue #3831, AC-1)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from ghdag.vcs import LocalGitSink, NullSink, get_sink, git_enabled
from ghdag.vcs.sink import GitSink


def _count(repo: Path) -> int:
    out = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout
    return int(out.strip())


def _write_project_vcs_sink(tmp_path: Path, *, work: Path, audit_path: Path | None = None) -> None:
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir(parents=True, exist_ok=True)
    data: dict = {
        "sinks": {
            "notes": {
                "repo_root": str(work),
                "branch": "main",
                "owner": "host",
                "allow_prefixes": ["journal/"],
                "push": "immediate",
            }
        },
    }
    if audit_path is not None:
        data["audit_path"] = str(audit_path)
    (project_dir / "vcs.yml").write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.fixture
def configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Local repo + ``.ghdag/vcs.yml`` pointing a ``notes`` sink at it. Returns the work tree."""
    monkeypatch.chdir(tmp_path)
    LocalGitSink.create(tmp_path, owner="host", allow_prefixes=["journal/"])
    work = tmp_path / "work"
    _write_project_vcs_sink(tmp_path, work=work, audit_path=tmp_path / "audit.jsonl")
    (work / "journal").mkdir()
    (work / "journal" / "2026-09-25.md").write_text("entry\n", encoding="utf-8")
    return work


def test_project_vcs_commits(configured: Path) -> None:
    before = _count(configured)

    sink = get_sink("notes")
    result = sink.commit(["journal/2026-09-25.md"], "host(journal): 2026-09-25")

    assert isinstance(sink, GitSink)
    assert result.committed is True and result.pushed is True
    assert _count(configured) == before + 1
    assert sink.audit_path == configured.parent / "audit.jsonl"


def test_enable_git_without_project_vcs_returns_null_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: ``ENABLE_GIT=1`` is ignored; no ``.ghdag/`` means ``NullSink``.

    Refs #9968.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENABLE_GIT", "1")

    sink = get_sink("x")

    assert isinstance(sink, NullSink)
    assert sink.reason == "no vcs in .ghdag/"


def test_enable_git_zero_with_project_vcs_returns_git_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: ``ENABLE_GIT=0`` is ignored; ``.ghdag/vcs.yml`` turns the git sink on.

    Refs #9968.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENABLE_GIT", "0")
    LocalGitSink.create(tmp_path / "repo", owner="host", allow_prefixes=["journal/"])
    work = tmp_path / "work"
    (work / "journal").mkdir(parents=True)
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir()
    (project_dir / "vcs.yml").write_text(
        yaml.safe_dump(
            {
                "sinks": {
                    "x": {
                        "repo_root": str(work),
                        "branch": "main",
                        "owner": "host",
                        "allow_prefixes": ["journal/"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    assert isinstance(get_sink("x"), GitSink)


def test_git_enabled_follows_project_vcs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert git_enabled() is False

    _write_project_vcs_sink(tmp_path, work=tmp_path / "work")
    assert git_enabled() is True


def test_unknown_sink_name_raises(configured: Path) -> None:
    with pytest.raises(ValueError):
        get_sink("missing")


def test_null_sink_audit_from_project_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9623 AC6."""
    monkeypatch.chdir(tmp_path)
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir(parents=True)
    (project_dir / "config.yml").write_text(
        yaml.safe_dump({"audit_path": "logs/audit.jsonl"}),
        encoding="utf-8",
    )
    audit_file = tmp_path / "logs" / "audit.jsonl"
    audit_file.parent.mkdir(parents=True)

    get_sink("notes").commit(["journal/a.md"], "host(journal): a")

    assert '"vcs_skipped"' in audit_file.read_text(encoding="utf-8")
