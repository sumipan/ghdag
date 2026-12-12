"""Tests for ghdag.files.promote (md_promote)."""
import json
from pathlib import Path

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.core.models.files import PathTraversalError, PromoteStatus


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    (tmp_path / "result").mkdir()
    (tmp_path / "notes").mkdir()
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


class TestMdPromoteIdempotency:
    def test_p5_second_call_returns_noop(self, repo_root: Path) -> None:
        """P5: second md_promote with the same source_path returns NOOP"""
        from ghdag.files.promote import md_promote

        write_file(repo_root / "result" / "r1.md", "content\n")
        write_file(repo_root / "notes" / "summary.md", "# Summary\n")

        md_promote("result/r1.md", "notes/summary.md", repo_root=repo_root)
        result2 = md_promote("result/r1.md", "notes/summary.md", repo_root=repo_root)

        assert result2.status == PromoteStatus.NOOP


class TestMdPromoteErrors:
    def test_p9_source_not_found(self, repo_root: Path) -> None:
        """P9: missing source_path raises FileNotFoundError"""
        from ghdag.files.promote import md_promote

        write_file(repo_root / "notes" / "summary.md", "# Summary\n")

        with pytest.raises(FileNotFoundError):
            md_promote("result/nonexistent.md", "notes/summary.md", repo_root=repo_root)

    def test_p10_path_traversal_source(self, repo_root: Path) -> None:
        """P10: path traversal in source_path raises ValueError"""
        from ghdag.files.promote import md_promote

        write_file(repo_root / "notes" / "summary.md", "# Summary\n")

        with pytest.raises(PathTraversalError):
            md_promote("../../../etc/passwd", "notes/summary.md", repo_root=repo_root)

    def test_p11_path_traversal_target(self, repo_root: Path) -> None:
        """P11: path traversal in target_path raises ValueError"""
        from ghdag.files.promote import md_promote

        write_file(repo_root / "result" / "r1.md", "content\n")

        with pytest.raises(PathTraversalError):
            md_promote("result/r1.md", "../../../etc/passwd", repo_root=repo_root)

    def test_p12_audit_write_failure_does_not_raise(
        self, repo_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """P12: promote still succeeds when audit write fails"""
        from ghdag.files.promote import md_promote

        write_file(repo_root / "result" / "r1.md", "content\n")
        write_file(repo_root / "notes" / "summary.md", "# Summary\n")
        audit_dir = repo_root / "audit_dir"
        audit_dir.mkdir()
        monkeypatch.setenv("GHDAG_AUDIT_PATH", str(audit_dir))

        result = md_promote("result/r1.md", "notes/summary.md", repo_root=repo_root)

        assert result.status == PromoteStatus.PROMOTED
        assert "failed to write audit log" in capsys.readouterr().err
        assert "content" in (repo_root / "notes" / "summary.md").read_text(encoding="utf-8")


class TestDagHooksIntegration:
    def test_d1_protocol_has_check_promote_target(self) -> None:
        """D1: DagHooks Protocol defines check_promote_target"""
        from ghdag.dag.hooks import DagHooks
        assert hasattr(DagHooks, "check_promote_target")

    def test_d3_engine_calls_md_promote_when_hook_returns_target(
        self, repo_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """D3: when the hook returns target_path, the engine calls md_promote"""
        import io
        import subprocess
        from unittest.mock import MagicMock, patch

        from ghdag.dag.engine import DagEngine
        from ghdag.dag.hooks import DagHooks
        from ghdag.dag.models import DagConfig, Task, _RunningProcess

        result_file = repo_root / "result" / "r1.md"
        target_file = repo_root / "notes" / "summary.md"
        write_file(result_file, "promoted content\n")
        write_file(target_file, "# Summary\n")

        exec_file = repo_root / "exec.jsonl"
        exec_file.write_text("")
        done_dir = repo_root / "done"
        done_dir.mkdir()

        hooks = MagicMock(spec=DagHooks)
        hooks.check_rejected.return_value = False
        hooks.check_pipeline_status.return_value = None
        hooks.check_promote_target.return_value = str(target_file)

        config = DagConfig(
            exec_jsonl_path=str(exec_file),
            exec_done_dir=str(done_dir),
            lock_file=str(repo_root / ".lock"),
        )
        engine = DagEngine(config, hooks)

        task = Task(uuid="t1", command="true", result_path=str(result_file))
        proc = subprocess.Popen(["true"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        proc.wait()
        rt = _RunningProcess(
            uuid="t1", task=task, proc=proc,
            started_at=1_700_000_000.0, started_at_mono=10_000.0,
            stderr_buf=io.BytesIO(b""), retry_depth=0,
            stdout_buf=io.BytesIO(b""),
        )
        engine._launcher._running["t1"] = rt

        monkeypatch.setenv("GHDAG_AUDIT_PATH", str(repo_root / "audit.jsonl"))
        with patch("ghdag.dag.completion_apply.state_mark_done"):
            engine._launcher.check_completions()

        assert "promoted content" in target_file.read_text(encoding="utf-8")


class TestMdPromoteAuditPath:
    def test_env_set_writes_to_env_path(self, repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue #8242: GHDAG_AUDIT_PATH directs md_promote audit records."""
        from ghdag.files.promote import md_promote

        audit_file = repo_root / "logs" / "audit.jsonl"
        audit_file.parent.mkdir(parents=True)
        monkeypatch.setenv("GHDAG_AUDIT_PATH", str(audit_file))

        write_file(repo_root / "result" / "r1.md", "content\n")
        write_file(repo_root / "notes" / "summary.md", "# Summary\n")

        md_promote("result/r1.md", "notes/summary.md", repo_root=repo_root)

        record = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "md_promote"
        assert record["target_path"] == "notes/summary.md"
        assert not (repo_root / "notes" / "audit.jsonl").exists()

    def test_env_unset_writes_next_to_target(self, repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue #8242: without GHDAG_AUDIT_PATH, audit stays beside the promote target."""
        from ghdag.files.promote import md_promote

        monkeypatch.delenv("GHDAG_AUDIT_PATH", raising=False)

        write_file(repo_root / "result" / "r1.md", "content\n")
        write_file(repo_root / "notes" / "summary.md", "# Summary\n")

        md_promote("result/r1.md", "notes/summary.md", repo_root=repo_root)

        local_audit = repo_root / "notes" / "audit.jsonl"
        record = json.loads(local_audit.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "md_promote"

    def test_project_audit_path_without_env(
        self, repo_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Refs #9624 AC2."""
        from ghdag.files.promote import md_promote

        monkeypatch.chdir(repo_root)
        monkeypatch.delenv("GHDAG_AUDIT_PATH", raising=False)
        _write_ghdag_audit_config(repo_root)

        write_file(repo_root / "result" / "r1.md", "content\n")
        write_file(repo_root / "notes" / "summary.md", "# Summary\n")

        md_promote("result/r1.md", "notes/summary.md", repo_root=repo_root)

        audit_file = repo_root / "logs" / "audit.jsonl"
        record = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "md_promote"
        assert not (repo_root / "notes" / "audit.jsonl").exists()

    def test_invalid_project_config_leaves_target_unchanged(
        self, repo_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Refs #9624 AC8."""
        from ghdag.files.promote import md_promote

        monkeypatch.chdir(repo_root)
        monkeypatch.delenv("GHDAG_AUDIT_PATH", raising=False)
        _write_ghdag_audit_config(repo_root, extra_key=True)
        write_file(repo_root / "result" / "r1.md", "content\n")
        target = repo_root / "notes" / "summary.md"
        write_file(target, "# Summary\n")

        with pytest.raises(ConfigError):
            md_promote("result/r1.md", "notes/summary.md", repo_root=repo_root)

        assert target.read_text(encoding="utf-8") == "# Summary\n"
