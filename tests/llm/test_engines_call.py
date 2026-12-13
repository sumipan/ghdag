"""Tests for ghdag.llm — one-shot LLM call interface"""

from __future__ import annotations

import dataclasses
import importlib
import logging
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from ghdag.core import engine_spec
from ghdag.core.capabilities import TEXT_ONLY
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.metrics import QuotaWindow
from ghdag.llm import DANGEROUS_FULL_ACCESS, Permission, call
from ghdag.llm.engines import EngineModelError, build_llm_cmd
from ghdag.quota import QuotaGate

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_CODEX_THREAD_ID = "01a085df-dac8-7060-8452-030f649c1b94"
_CODEX_SUCCESS_STDOUT = (
    (_FIXTURES / "codex_jsonl_success.jsonl").read_text(encoding="utf-8")
)
_PRIMARY_RESET = 1765503600
_SECONDARY_RESET = 1766103600


@pytest.fixture(autouse=True)
def _stall_guard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep cursor calls on the plain ``subprocess.run`` path these tests mock."""
    monkeypatch.setitem(
        ENGINE_SPECS,
        "cursor",
        dataclasses.replace(ENGINE_SPECS["cursor"], stall_guard=False),
    )


def _last_subprocess_cmd(mock_run: MagicMock) -> list:
    assert mock_run.mock_calls, "subprocess.run was not invoked"
    return list(mock_run.mock_calls[-1].args[0])


def _last_subprocess_kwargs(mock_run: MagicMock) -> dict:
    assert mock_run.mock_calls, "subprocess.run was not invoked"
    return dict(mock_run.mock_calls[-1].kwargs)


class TestValidateCapabilitiesForEngine:
    @patch("ghdag.llm.engines.subprocess.run")
    def test_gemini_with_disallowed_tools_raises(self, mock_run):
        with pytest.raises(NotImplementedError, match="disallowed_tools"):
            call("hello", permission=TEXT_ONLY, route=[("gemini", None)])

    @patch("ghdag.llm.engines.subprocess.run")
    def test_gemini_with_permission_mode_raises(self, mock_run):
        with pytest.raises(NotImplementedError, match="permission_mode"):
            call("hello", permission=DANGEROUS_FULL_ACCESS, route=[("gemini", None)])

    @pytest.mark.parametrize(
        ("engine", "flag"),
        [("codex", "--dangerously-bypass-approvals-and-sandbox"), ("cursor", "--force")],
    )
    @patch("ghdag.llm.engines.subprocess.run")
    def test_full_access_runs_codex_and_cursor_with_their_bypass_flag(
        self, mock_run, engine, flag
    ):
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        call("hello", permission=DANGEROUS_FULL_ACCESS, route=[(engine, None)])
        assert flag in _last_subprocess_cmd(mock_run)

    @patch("ghdag.llm.engines.subprocess.run")
    def test_gemini_with_stream_raises(self, mock_run):
        with pytest.raises(NotImplementedError, match="stream"):
            call("hello", permission=Permission(stream=True), route=[("gemini", None)])

    @patch("ghdag.llm.engines.subprocess.run")
    def test_cursor_with_stream_builds_flags(self, mock_run):
        """cursor + stream=True does not raise NotImplementedError; attaches stream-json."""
        mock_run.return_value = MagicMock(
            stdout=(
                '{"type":"result","subtype":"success","is_error":false,'
                '"result":"pong","session_id":"sess-1"}\n'
            ),
            stderr="",
            returncode=0,
        )
        result = call("hello", permission=Permission(stream=True), route=[("cursor", None)])
        assert result.ok
        assert result.stdout == "pong"
        cmd = _last_subprocess_cmd(mock_run)
        assert cmd[cmd.index("--output-format") + 1] == "stream-json"
        assert "--stream-partial-output" in cmd


# ---------------------------------------------------------------------------
# call(route=[("claude", None)]) — mock subprocess
# ---------------------------------------------------------------------------


class TestCall:

    def test_call_invalid_model(self):
        """Disallowed model → EngineModelError (before subprocess call)"""
        with pytest.raises(EngineModelError):
            call("hello", route=[("claude", "bad-model")])


class TestUnverifiedEngineWarning:
    """Refs #6937 — warn once when launching unverified engine definitions."""

    @patch("ghdag.llm.engines.subprocess.run")
    def test_gemini_call_emits_single_unverified_warning(
        self,
        mock_run: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(engine_spec, "_WARNED_ENGINES", set())
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        with caplog.at_level(logging.WARNING, logger="ghdag.core.engine_spec"):
            call("hello", permission=Permission(), route=[("gemini", None)])
        gemini_warnings = [
            r for r in caplog.records if r.levelno == logging.WARNING and "gemini" in r.message
        ]
        assert len(gemini_warnings) == 1

    @patch("ghdag.llm.engines.subprocess.run")
    def test_claude_call_emits_no_unverified_warning(
        self,
        mock_run: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(engine_spec, "_WARNED_ENGINES", set())
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        with caplog.at_level(logging.WARNING, logger="ghdag.core.engine_spec"):
            call("hello", permission=TEXT_ONLY, route=[("claude", None)])
        spec_warnings = [
            r for r in caplog.records if r.name == "ghdag.core.engine_spec" and r.levelno == logging.WARNING
        ]
        assert len(spec_warnings) == 0


class TestCallCapabilities:

    def test_call_action_raises_type_error(self):
        """Legacy action arg → TypeError"""
        with pytest.raises(TypeError):
            call("hello", action="skill", route=[("claude", None)])  # type: ignore

    def test_build_llm_cmd_cursor_dangerous_full_access_force(self):
        """DANGEROUS_FULL_ACCESS on cursor argv adds --force (build_llm_cmd path)."""
        cmd = build_llm_cmd("cursor", "auto", "test", permission=DANGEROUS_FULL_ACCESS)
        assert "--force" in cmd


def _write_call_observer_project(tmp_path: Path, module_name: str) -> None:
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir(parents=True)
    config = {"call_observers": [f"{module_name}:record"]}
    (project_dir / "config.yml").write_text(
        yaml.safe_dump(config, sort_keys=False),
        encoding="utf-8",
    )
    (tmp_path / f"{module_name}.py").write_text(
        "OBSERVATIONS = []\n"
        "def record(event):\n"
        "    OBSERVATIONS.append(event)\n",
        encoding="utf-8",
    )


def _load_observer_module(tmp_path: Path, module_name: str):
    sys.path.insert(0, str(tmp_path))
    try:
        return importlib.import_module(module_name)
    finally:
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))


def _install_codex_rollout(tmp_path: Path) -> None:
    day_dir = tmp_path / "sessions" / "2026" / "12" / "12"
    day_dir.mkdir(parents=True)
    target = day_dir / f"rollout-2026-12-12T00-00-00-{_CODEX_THREAD_ID}.jsonl"
    shutil.copy(_FIXTURES / "codex_rollout_rate_limits.jsonl", target)


class TestCallObservers:
    """Refs #9685 — notify observers after quota recording."""

    @patch("ghdag.llm.engines.subprocess.run")
    def test_call_notifies_observer_with_windows(
        self,
        mock_run: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Refs #9685 AC-3."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        _write_call_observer_project(tmp_path, "call_obs")
        _install_codex_rollout(tmp_path)
        mock_run.return_value = MagicMock(
            stdout=_CODEX_SUCCESS_STDOUT,
            stderr="",
            returncode=0,
        )
        gate = QuotaGate(tmp_path / "quota.json")
        result = call(
            "hello",
            route=[("codex", "gpt-5.5")],
            quota_gate=gate,
            permission=TEXT_ONLY,
        )
        call_obs = _load_observer_module(tmp_path, "call_obs")

        assert len(call_obs.OBSERVATIONS) == 1
        obs = call_obs.OBSERVATIONS[0]
        assert obs.engine == "codex"
        assert obs.model == "gpt-5.5"
        assert obs.result is result
        assert obs.windows == (
            QuotaWindow(
                300,
                85.0,
                datetime.fromtimestamp(_PRIMARY_RESET, tz=timezone.utc),
            ),
            QuotaWindow(
                10080,
                13.0,
                datetime.fromtimestamp(_SECONDARY_RESET, tz=timezone.utc),
            ),
        )

    @patch("ghdag.llm.engines.subprocess.run")
    def test_call_notifies_observer_for_each_candidate(
        self,
        mock_run: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Refs #9685 AC-4."""
        monkeypatch.chdir(tmp_path)
        _write_call_observer_project(tmp_path, "call_obs_multi")
        mock_run.side_effect = [
            MagicMock(
                stdout="",
                stderr="claude: command not found",
                returncode=127,
            ),
            MagicMock(
                stdout=_CODEX_SUCCESS_STDOUT,
                stderr="",
                returncode=0,
            ),
        ]
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        _install_codex_rollout(tmp_path)
        gate = QuotaGate(tmp_path / "quota.json")
        call(
            "hello",
            route=[("claude", None), ("codex", None)],
            quota_gate=gate,
            permission=TEXT_ONLY,
        )
        call_obs_multi = _load_observer_module(tmp_path, "call_obs_multi")

        assert len(call_obs_multi.OBSERVATIONS) == 2
        assert [obs.engine for obs in call_obs_multi.OBSERVATIONS] == [
            "claude",
            "codex",
        ]

    @patch("ghdag.llm.engines.subprocess.run")
    def test_call_without_quota_gate_skips_observers(
        self,
        mock_run: MagicMock,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Refs #9685 AC-6."""
        monkeypatch.chdir(tmp_path)
        _write_call_observer_project(tmp_path, "call_obs_skip")
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        call("hello", route=[("cursor", None)], permission=TEXT_ONLY)
        call_obs_skip = _load_observer_module(tmp_path, "call_obs_skip")

        assert call_obs_skip.OBSERVATIONS == []


class TestEngineIsolation:
    """Engine isolation opt-in — #3174 (conditionalizes always-on isolation from #3044)."""

    @patch("ghdag.llm.engines.subprocess.run")
    def test_codex_call_sets_codex_home_when_isolation_and_auth(
        self, mock_run: MagicMock, tmp_path, monkeypatch
    ) -> None:
        """Inject CODEX_HOME only when isolation=True and auth.json exists."""
        import dataclasses

        from ghdag.core.engine_spec import ENGINE_SPECS

        home = str(tmp_path) + "/"
        codex = dataclasses.replace(
            ENGINE_SPECS["codex"],
            isolation_home=("CODEX_HOME", home),
        )
        monkeypatch.setitem(ENGINE_SPECS, "codex", codex)
        (tmp_path / "auth.json").write_text("{}", encoding="utf-8")
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        call("hello", permission=TEXT_ONLY, isolation=True, route=[("codex", None)])
        assert mock_run.called
        kwargs = _last_subprocess_kwargs(mock_run)
        assert "env" in kwargs
        assert kwargs["env"]["CODEX_HOME"] == home

    @patch("ghdag.llm.engines.subprocess.run")
    def test_codex_isolation_skipped_without_auth(
        self, mock_run: MagicMock, tmp_path, monkeypatch, capsys
    ) -> None:
        """With isolation=True but no auth.json, do not inject CODEX_HOME; warn."""
        import dataclasses

        from ghdag.core.engine_spec import ENGINE_SPECS

        home = str(tmp_path) + "/"
        codex = dataclasses.replace(
            ENGINE_SPECS["codex"],
            isolation_home=("CODEX_HOME", home),
        )
        monkeypatch.setitem(ENGINE_SPECS, "codex", codex)
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        call("hello", permission=TEXT_ONLY, isolation=True, route=[("codex", None)])
        kwargs = _last_subprocess_kwargs(mock_run)
        assert "env" not in kwargs or "CODEX_HOME" not in kwargs.get("env", {})
        err = capsys.readouterr().err
        assert "codex isolation skipped" in err
