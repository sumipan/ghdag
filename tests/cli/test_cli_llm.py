"""Tests for ghdag.cli — AC1 - AC11.

Test approach:
- Parse validation via main(argv=[...])
- Mock DagEngine / WorkflowDispatcher; assert correct args
- Error cases assert SystemExit code
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


def _worktree_src() -> Path:
    return Path(__file__).resolve().parents[2] / "src"


def _write_ghdag_audit_config(work_dir: Path) -> None:
    ghdag_dir = work_dir / ".ghdag"
    ghdag_dir.mkdir(parents=True, exist_ok=True)
    ghdag_dir.joinpath("config.yml").write_text(
        "audit_path: logs/audit.jsonl\n",
        encoding="utf-8",
    )
    (work_dir / "logs").mkdir(parents=True, exist_ok=True)


class TestLlmAuditPath:
    """Tests for --audit-path and --correlation-id in ghdag llm."""

    def _make_result(self, returncode: int = 0):
        from ghdag.llm.engines import LLMResult
        return LLMResult(body="ok\n", stdout="ok\n", stderr="", returncode=returncode)

    def test_llm_timeout_unspecified_is_null(self, tmp_path):
        """AC6: without --timeout, timeout_sec = null."""
        audit_path = tmp_path / "audit.jsonl"
        mock_result = self._make_result(returncode=0)

        with patch("ghdag.llm.engines.call", return_value=mock_result), \
             patch("ghdag.llm.engines.validate_engine_model", return_value="claude-sonnet-4-6"):
            from ghdag.cli import main
            with pytest.raises(SystemExit):
                main(["llm", "hello", "--audit-path", str(audit_path)])

        r = json.loads(audit_path.read_text().strip())
        assert r["timeout_sec"] is None

    def test_project_audit_path_writes_llm_call_event(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Refs #9624 AC1."""
        monkeypatch.chdir(tmp_path)
        _write_ghdag_audit_config(tmp_path)
        mock_result = self._make_result(returncode=0)

        with patch("ghdag.llm.engines.call", return_value=mock_result), \
             patch("ghdag.llm.engines.validate_engine_model", return_value="claude-sonnet-4-6"):
            from ghdag.cli import main
            with pytest.raises(SystemExit) as exc:
                main(["llm", "hello"])
            assert exc.value.code == 0

        audit_file = tmp_path / "logs" / "audit.jsonl"
        record = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert record["event_type"] == "llm_call"


def test_permission_preset_is_forwarded():
    from ghdag.core.capabilities import TEXT_ONLY
    from ghdag.llm.engines import LLMResult

    captured: dict = {}

    def capture_call(*_args, **kwargs):
        captured.update(kwargs)
        return LLMResult(body="ok", stdout="ok", stderr="", returncode=0)

    from ghdag.cli import main

    main(["llm", "--permission", "text_only", "--list-engines"])
    with patch("ghdag.llm.engines.call", side_effect=capture_call):
        with patch("ghdag.llm.engines.validate_engine_model", return_value="claude-sonnet-4-6"):
            with pytest.raises(SystemExit) as exc:
                main(["llm", "hello", "--permission", "text_only"])
            assert exc.value.code == 0
    assert captured["permission"] == TEXT_ONLY


class TestCLI:
    def test_llm_list_models(self):
        """ghdag llm --list-models --engine claude"""
        import contextlib
        from io import StringIO

        from ghdag.cli import main

        buf = StringIO()
        with contextlib.redirect_stdout(buf):
            main(["llm", "--list-models", "--engine", "claude"])
        output = buf.getvalue()
        assert "claude-opus-4-6" in output
        assert "claude-sonnet-4-6" in output

    def test_llm_list_models_unknown_engine(self, capsys):
        """ghdag llm --list-models --engine unknown → exit 3"""
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc_info:
            main(["llm", "--list-models", "--engine", "unknown"])
        assert exc_info.value.code == 3
        assert capsys.readouterr().err.splitlines()[0].startswith("error[ENGINE_UNKNOWN]:")


class TestLlmStructuredOutput:
    def test_llm_json_prints_unified_result_fields(self, capsys, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        from ghdag.llm.engines import LLMResult

        mock_result = LLMResult(
            body="ok\n",
            stdout="ok\n",
            stderr="",
            returncode=0,
            latency_ms=12.0,
            engine_used="claude",
            model_used="claude-sonnet-4-6",
            session_id="sess-1",
        )
        with patch("ghdag.llm.engines.call", return_value=mock_result), \
             patch("ghdag.llm.engines.validate_engine_model", return_value="claude-sonnet-4-6"):
            from ghdag.cli import main
            with pytest.raises(SystemExit) as exc:
                main(["llm", "hello", "--json"])
        assert exc.value.code == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        payload = json.loads(captured.out.strip())
        assert payload["ok"] is True
        assert payload["returncode"] == 0
        assert payload["body"] == "ok\n"
        assert payload["failure_class"] is None
        assert payload["engine_used"] == "claude"
        assert payload["model_used"] == "claude-sonnet-4-6"
        assert payload["session_id"] == "sess-1"
        assert payload["attempts"] == 1

    def test_llm_prompt_required_on_tty_exits_2(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.stdin", type("Tty", (), {"isatty": lambda self: True})())
        from ghdag.cli import main
        with pytest.raises(SystemExit) as exc:
            main(["llm"])
        assert exc.value.code == 2
        assert capsys.readouterr().err.splitlines()[0].startswith("error[LLM_PROMPT_REQUIRED]:")


def test_llm_invalid_output_adapter_ref_exits_without_traceback(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9153 AC3."""
    module_name = "broken_output_adapter_engine_9153"
    module_path = tmp_path / f"{module_name}.py"
    module_path.write_text(
        """
from ghdag.core.engine_spec import EngineSpec, InputMode, PromptFlag
from ghdag.llm.registry import register_engine

register_engine(
    EngineSpec(
        name="broken-out-9153",
        cli="broken-cli-9153",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model="m",
        output_adapter="no_colon",
    )
)
""",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli_script = bin_dir / "broken-cli-9153"
    cli_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    cli_script.chmod(cli_script.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONPATH"] = f"{tmp_path}{os.pathsep}{_worktree_src()}"
    (tmp_path / ".ghdag").mkdir()
    (tmp_path / ".ghdag" / "config.yml").write_text(
        f"engine_modules: [{module_name}]\n", encoding="utf-8"
    )

    proc = subprocess.run(
        [sys.executable, "-m", "ghdag", "llm", "--engine", "broken-out-9153", "hello"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
    )
    assert proc.returncode == 3, proc.stdout
    assert "error[ENGINE_SPEC_INVALID]" in proc.stderr
    assert "hint:" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_llm_list_models_reads_project_models_file(tmp_path: Path) -> None:
    """AC-6: ``.ghdag/models.yml`` in cwd feeds ``ghdag llm --list-models``.

    Refs #9968.
    """
    (tmp_path / ".ghdag").mkdir()
    (tmp_path / ".ghdag" / "models.yml").write_text(
        "engines:\n  claude: [project-only-model]\n", encoding="utf-8"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_worktree_src())

    proc = subprocess.run(
        [sys.executable, "-m", "ghdag", "llm", "--list-models", "--engine", "claude"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
    )

    assert proc.returncode == 0, proc.stderr
    assert "project-only-model" in proc.stdout
