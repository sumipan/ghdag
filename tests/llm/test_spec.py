"""Tests for ghdag.llm — one-shot LLM call interface"""

from __future__ import annotations

import logging

import pytest

from ghdag.core import engine_spec as engine_spec_mod
from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, warn_if_unverified


class TestEngineSpec:
    def test_engine_specs_has_all_engines(self):
        assert "claude" in ENGINE_SPECS
        assert "gemini" in ENGINE_SPECS
        assert "cursor" in ENGINE_SPECS
        assert "shell" in ENGINE_SPECS

    def test_engine_spec_frozen(self):
        import dataclasses
        spec = ENGINE_SPECS["claude"]
        with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
            spec.name = "other"  # type: ignore

    def test_claude_spec_cli(self):
        assert ENGINE_SPECS["claude"].cli == "claude"

    def test_gemini_spec_cli(self):
        assert ENGINE_SPECS["gemini"].cli == "gemini"

    def test_cursor_spec_cli(self):
        assert ENGINE_SPECS["cursor"].cli == "cursor-agent"

    def test_shell_spec_cli(self):
        assert ENGINE_SPECS["shell"].cli == "bash"

    def test_engine_specs_exported_from_ghdag_llm(self):
        assert EngineSpec is not None
        assert ENGINE_SPECS is not None

    def test_cursor_danger_flag_position_leading(self):
        assert ENGINE_SPECS["cursor"].danger_flag_position == "leading"

    def test_claude_danger_flag_position_trailing(self):
        assert ENGINE_SPECS["claude"].danger_flag_position == "trailing"

    def test_gemini_model_flag_is_double_dash(self):
        assert ENGINE_SPECS["gemini"].model_flag == "--model"

    def test_gemini_no_danger_flag(self):
        assert ENGINE_SPECS["gemini"].danger_flag is None

    def test_shell_no_model_flag(self):
        assert ENGINE_SPECS["shell"].model_flag is None

    def test_shell_extra_args_pipefail(self):
        assert "-o" in ENGINE_SPECS["shell"].extra_args
        assert "pipefail" in ENGINE_SPECS["shell"].extra_args

    def test_gemini_spec_not_verified(self):
        assert ENGINE_SPECS["gemini"].verified is False

    def test_agy_spec_is_unverified(self):
        """Refs sumipan/ghdag#8298 AC1."""
        spec = ENGINE_SPECS["agy"]
        assert spec.input_mode is InputMode.STDIN_NDJSON
        assert spec.verified is False

    def test_claude_spec_verified(self):
        assert ENGINE_SPECS["claude"].verified is True


class TestWarnIfUnverified:
    """Refs sumipan/nexus#6937 — unverified engine warning helper."""

    def test_unverified_spec_logs_once(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(engine_spec_mod, "_WARNED_ENGINES", set())
        spec = EngineSpec(
            name="sample",
            cli="sample-cli",
            input_mode=ENGINE_SPECS["shell"].input_mode,
            prompt_flag=ENGINE_SPECS["shell"].prompt_flag,
            prompt_flag_token=None,
            model_flag=None,
            default_model=None,
            verified=False,
        )
        with caplog.at_level(logging.WARNING, logger="ghdag.core.engine_spec"):
            warn_if_unverified(spec)
        assert sum(r.levelno == logging.WARNING for r in caplog.records) == 1

    def test_verified_spec_and_none_emit_no_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(engine_spec_mod, "_WARNED_ENGINES", set())
        with caplog.at_level(logging.WARNING, logger="ghdag.core.engine_spec"):
            warn_if_unverified(ENGINE_SPECS["claude"])
            warn_if_unverified(None)
        assert sum(r.levelno == logging.WARNING for r in caplog.records) == 0


class TestRenderExecCommand:

    def test_claude_with_model(self):
        spec = ENGINE_SPECS["claude"]
        cmd = render_exec_command(spec, order_path="queue/order.md", model="claude-opus-4-6")
        assert cmd == "claude -p --model 'claude-opus-4-6' --output-format stream-json --verbose --dangerously-skip-permissions < queue/order.md"

    def test_claude_without_model(self):
        spec = ENGINE_SPECS["claude"]
        cmd = render_exec_command(spec, order_path="queue/order.md", model=None)
        assert cmd == "claude -p --output-format stream-json --verbose --dangerously-skip-permissions < queue/order.md"

    def test_gemini_with_model(self):
        spec = ENGINE_SPECS["gemini"]
        cmd = render_exec_command(spec, order_path="queue/order.md", model="gemini-2.5-flash")
        assert cmd == "gemini -p --model 'gemini-2.5-flash' --approval-mode yolo < queue/order.md"

    def test_shell_command(self):
        spec = ENGINE_SPECS["shell"]
        cmd = render_exec_command(spec, order_path="queue/order.sh", model=None)
        assert cmd == "bash -o pipefail queue/order.sh"


def test_resume_binds_workspace_only_agy() -> None:
    """Refs sumipan/ghdag#8339 AC1."""
    assert ENGINE_SPECS["agy"].resume_binds_workspace is True
    for name, spec in ENGINE_SPECS.items():
        if name == "agy":
            continue
        assert spec.resume_binds_workspace is False, name


def test_prelaunch_quota_probe_only_agy() -> None:
    """Refs sumipan/ghdag#8362 AC1."""
    assert ENGINE_SPECS["agy"].prelaunch_quota_probe is True
    for name, spec in ENGINE_SPECS.items():
        if name == "agy":
            continue
        assert spec.prelaunch_quota_probe is False, name
