"""Tests for ghdag.files.writer (md_write)."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.core.models.files import PathTraversalError
from ghdag.files import md_write


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    (tmp_path / "result").mkdir()
    return tmp_path


def write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_ghdag_audit_config(work_dir: Path, *, extra_key: bool = False) -> None:
    ghdag_dir = work_dir / ".ghdag"
    ghdag_dir.mkdir(parents=True, exist_ok=True)
    body = "audit_path: logs/audit.jsonl\n"
    if extra_key:
        body += "unexpected: true\n"
    ghdag_dir.joinpath("config.yml").write_text(body, encoding="utf-8")
    (work_dir / "logs").mkdir(parents=True, exist_ok=True)


class TestMdWriteBasic:
    def test_w3_path_traversal(self, repo_root: Path) -> None:
        """W3: path outside repo_root raises ValueError"""
        with pytest.raises(PathTraversalError, match="Path traversal"):
            md_write("../../etc/passwd", "evil", repo_root=repo_root)

    def test_w4_parent_dir_missing(self, repo_root: Path) -> None:
        """W4: missing parent directory raises FileNotFoundError (no auto-create)"""
        with pytest.raises(FileNotFoundError):
            md_write("nonexistent_dir/foo.md", "content", repo_root=repo_root)

    def test_w5_audit_failure_nonfatal(self, repo_root: Path) -> None:
        """W5: main write still succeeds when audit write fails"""
        f = repo_root / "result" / "bar.md"
        write_file(f, "old")

        with patch("ghdag.files.writer.write_md_write_audit", side_effect=OSError("disk full")):
            result = md_write("result/bar.md", "new content", repo_root=repo_root)

        assert f.read_text(encoding="utf-8") == "new content"
        assert result.bytes_written == len("new content".encode("utf-8"))


class TestMdWriteAuditPath:
    def test_env_set_writes_to_env_path(self, repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue #8242: GHDAG_AUDIT_PATH directs md_write audit records."""
        audit_file = repo_root / "logs" / "audit.jsonl"
        audit_file.parent.mkdir(parents=True)
        monkeypatch.setenv("GHDAG_AUDIT_PATH", str(audit_file))

        md_write("result/a.md", "x", repo_root=repo_root)

        record = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "md_write"
        assert record["path"] == "result/a.md"
        assert not (repo_root / "result" / "audit.jsonl").exists()

    def test_env_unset_writes_next_to_file(self, repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue #8242: without GHDAG_AUDIT_PATH, audit stays beside the written file."""
        monkeypatch.delenv("GHDAG_AUDIT_PATH", raising=False)

        md_write("result/a.md", "x", repo_root=repo_root)

        local_audit = repo_root / "result" / "audit.jsonl"
        record = json.loads(local_audit.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "md_write"

    def test_env_empty_writes_next_to_file(self, repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue #8242: empty GHDAG_AUDIT_PATH is treated like unset."""
        monkeypatch.setenv("GHDAG_AUDIT_PATH", "")

        md_write("result/a.md", "x", repo_root=repo_root)

        local_audit = repo_root / "result" / "audit.jsonl"
        record = json.loads(local_audit.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "md_write"

    def test_project_audit_path_without_env(
        self, repo_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Refs #9624 AC3."""
        monkeypatch.chdir(repo_root)
        monkeypatch.delenv("GHDAG_AUDIT_PATH", raising=False)
        _write_ghdag_audit_config(repo_root)

        md_write("result/a.md", "x", repo_root=repo_root)

        audit_file = repo_root / "logs" / "audit.jsonl"
        record = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "md_write"
        assert not (repo_root / "result" / "audit.jsonl").exists()

    def test_invalid_project_config_leaves_target_unchanged(
        self, repo_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Refs #9624 AC7."""
        monkeypatch.chdir(repo_root)
        monkeypatch.delenv("GHDAG_AUDIT_PATH", raising=False)
        _write_ghdag_audit_config(repo_root, extra_key=True)
        target = repo_root / "result" / "a.md"
        write_file(target, "original\n")

        with pytest.raises(ConfigError):
            md_write("result/a.md", "replaced", repo_root=repo_root)

        assert target.read_text(encoding="utf-8") == "original\n"
