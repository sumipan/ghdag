"""Tests for ghdag.llm — one-shot LLM call interface"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import ghdag.llm
from ghdag.core.capabilities import JSON_ONLY
from ghdag.core.exceptions import LLMParseError
from ghdag.llm import Permission, call, load_engine_models, validate_engine_model
from ghdag.llm.engines import (
    ENGINE_DEFAULTS,
    EngineModelError,
    LLMResult,
    list_models,
)


class TestEngineModels:

    def test_list_models_unknown_engine(self):
        """Unknown engine → EngineModelError"""
        with pytest.raises(EngineModelError, match="Unknown engine"):
            list_models("openai")


class TestValidateEngineModel:
    def test_valid_claude_model(self):
        """claude + allowed model → returned as-is"""
        result = validate_engine_model("claude", "claude-opus-4-6")
        assert result == "claude-opus-4-6"

    def test_default_model_claude(self):
        """model=None → engine default"""
        result = validate_engine_model("claude", None)
        assert result == ENGINE_DEFAULTS["claude"]

    def test_valid_cursor_model(self):
        """cursor + allowed model → returned as-is"""
        result = validate_engine_model("cursor", "composer-2")
        assert result == "composer-2"

    def test_unknown_engine(self):
        """Unknown engine → EngineModelError(ENGINE_UNKNOWN)"""
        with pytest.raises(EngineModelError, match="Unknown engine") as exc_info:
            validate_engine_model("openai", "gpt-4o")
        assert exc_info.value.code == "ENGINE_UNKNOWN"
        assert "claude" in (exc_info.value.hint or "")


def test_validate_engine_model_models_allows_listed_model():
    """Refs sumipan/ghdag#9321 AC-1 — explicit models table allows a listed model."""
    result = validate_engine_model("claude", "m-x", models={"claude": ["m-x"]})
    assert result == "m-x"


def test_validate_engine_model_models_rejects_unlisted_model():
    """Refs sumipan/ghdag#9321 AC-2 — explicit table rejects model not in list."""
    with pytest.raises(EngineModelError) as exc_info:
        validate_engine_model("claude", "m-y", models={"claude": ["m-x"]})
    assert exc_info.value.code == "MODEL_NOT_ALLOWED"


def test_validate_engine_model_models_unknown_engine():
    """Refs sumipan/ghdag#9321 AC-3 — engine absent from explicit table."""
    with pytest.raises(EngineModelError) as exc_info:
        validate_engine_model("cursor", "m-x", models={"claude": ["m-x"]})
    assert exc_info.value.code == "ENGINE_UNKNOWN"


def _write_project_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    (tmp_path / ".ghdag").mkdir()
    (tmp_path / ".ghdag" / "models.yml").write_text(body, encoding="utf-8")
    monkeypatch.chdir(tmp_path)


def test_validate_engine_model_models_ignores_project_and_previous_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    """Refs sumipan/ghdag#9321 AC-4 — models= bypasses .ghdag/ and cached allowlist."""
    _write_project_models(tmp_path, monkeypatch, "engines:\n  claude: [m-z]\n")

    assert validate_engine_model("claude", "m-x", models={"claude": ["m-x"]}) == "m-x"

    with pytest.raises(EngineModelError) as exc_info:
        validate_engine_model("claude", "m-x", models={"claude": ["m-y"]})
    assert exc_info.value.code == "MODEL_NOT_ALLOWED"


@pytest.mark.parametrize("model", [None, "orphan-model"])
@patch("ghdag.llm.engines.subprocess.run")
def test_call_rejects_unregistered_engine_listed_in_models_file(
    mock_run: MagicMock,
    model: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9420 AC2 — YAML-only engines are rejected without spawning a process."""
    import ghdag.llm.engines as engines_mod

    _write_project_models(
        tmp_path, monkeypatch, "engines:\n  yaml-only-engine: [orphan-model]\n"
    )
    engines_mod._ENGINE_MODELS = None
    try:
        with pytest.raises(EngineModelError) as exc_info:
            call("hello", route=[("yaml-only-engine", model)])
        assert exc_info.value.code == "ENGINE_UNKNOWN"
        mock_run.assert_not_called()
    finally:
        engines_mod._ENGINE_MODELS = None


def test_load_engine_models_is_public(tmp_path):
    """Refs sumipan/ghdag#9321 AC-5 — load_engine_models is a public ghdag.llm export."""
    yaml_path = tmp_path / "models.yml"
    yaml_path.write_text("engines:\n  claude: [m-x]\n", encoding="utf-8")
    assert load_engine_models(yaml_path) == {"claude": ["m-x"]}
    assert "load_engine_models" in ghdag.llm.__all__


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Permission
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# LLMResult
# ---------------------------------------------------------------------------


class TestLLMResult:
    def test_ok_success(self):
        r = LLMResult(body="out", stdout="out", stderr="", returncode=0)
        assert r.ok is True

    def test_ok_failure(self):
        r = LLMResult(body="", stdout="", stderr="err", returncode=1)
        assert r.ok is False


class TestCallOutputNormalization:
    @patch("ghdag.llm.engines.subprocess.run")
    def test_json_ok_valid_json(self, mock_run: MagicMock):
        """JSON_ONLY + valid JSON → body holds parsed JSON text."""
        mock_run.return_value = MagicMock(stdout='{"k": "v"}', stderr="", returncode=0)
        result = call("hello", permission=JSON_ONLY, route=[("claude", None)])
        assert result.body == '{"k": "v"}'
        assert result.ok

    @patch("ghdag.llm.engines.subprocess.run")
    def test_json_ok_invalid_json(self, mock_run: MagicMock):
        """JSON_ONLY + non-JSON → LLMParseError"""
        mock_run.return_value = MagicMock(stdout="not json", stderr="", returncode=0)
        with pytest.raises(LLMParseError) as exc_info:
            call("hello", permission=JSON_ONLY, route=[("claude", None)])
        assert exc_info.value.raw == "not json"

    @patch("ghdag.llm.engines.subprocess.run")
    def test_stream_json_output_validated_after_extraction(self, mock_run: MagicMock):
        """stream=True + output_format=json → JSON validate after extract."""
        jsonl = (
            '{"type":"result","subtype":"success","result":"{\\"k\\": \\"v\\"}"}\n'
        )
        mock_run.return_value = MagicMock(stdout=jsonl, stderr="", returncode=0)
        result = call("hello",
            permission=Permission(stream=True, output_format="json"), route=[("claude", None)])
        assert result.body == '{"k": "v"}'

    @patch("ghdag.llm.engines.subprocess.run")
    def test_stream_no_result_line_raises(self, mock_run: MagicMock):
        """stream JSONL without a result line → LLMParseError"""
        mock_run.return_value = MagicMock(stdout='{"type":"system"}\n', stderr="", returncode=0)
        with pytest.raises(LLMParseError, match="no result line"):
            call("hello", permission=Permission(stream=True), route=[("claude", None)])


class TestSupportsCapability:
    """supports_capability(engine, capability) — #3034 AC-1 / CLAUDE.md §11."""

    def test_unknown_engine_and_capability_are_conservative_true(self) -> None:
        from ghdag.llm.engines import supports_capability

        assert supports_capability("unknown-engine", "resume") is True
        assert supports_capability("claude", "unknown_capability") is True

    def test_cursor_unsupported_includes_isolation_with_reason(self) -> None:
        """Refs sumipan/ghdag#8976 AC3 — cursor rejects isolation capability."""
        from ghdag.llm.engines import supports_capability

        assert supports_capability("cursor", "isolation") is False
