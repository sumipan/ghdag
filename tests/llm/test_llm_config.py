"""Tests for codex engine model registration and validation — Issue #2442."""

from __future__ import annotations

import pytest
import yaml

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.llm._config import load_engine_models
from ghdag.llm.engines import EngineModelError, validate_engine_model


def test_project_models_file_used_when_env_unset(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC2."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHDAG_LLM_MODELS", raising=False)
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir()
    custom = {
        "engines": {
            name: ["only-custom-model"]
            for name in ENGINE_SPECS
        }
    }
    (project_dir / "models.yml").write_text(yaml.safe_dump(custom), encoding="utf-8")
    models = load_engine_models()
    for name in ENGINE_SPECS:
        assert models[name] == ["only-custom-model"]


class TestDefaultEngineModels:
    def test_fallback_models_and_defaults_resolve_for_every_engine(
        self, tmp_path, monkeypatch
    ) -> None:
        """Refs sumipan/ghdag#8976 AC4."""
        monkeypatch.delenv("GHDAG_LLM_MODELS", raising=False)
        monkeypatch.chdir(tmp_path)
        models = load_engine_models()
        for name, spec in ENGINE_SPECS.items():
            assert name in models
            assert models[name] == list(spec.allowed_models)
            if spec.default_model is not None:
                assert validate_engine_model(name, None) == spec.default_model


class TestValidateCodexModel:
    def test_validate_codex_valid_model(self):
        """validate_engine_model('codex', ...) succeeds for an allowed model."""
        result = validate_engine_model("codex", "gpt-5.6-terra")
        assert result == "gpt-5.6-terra"

    def test_validate_codex_default_model(self):
        """model=None returns the default model."""
        result = validate_engine_model("codex", None)
        assert result == "gpt-5.6-terra"

    def test_validate_codex_invalid_model(self):
        """A disallowed model raises EngineModelError."""
        with pytest.raises(EngineModelError, match="gpt-5.6-pro"):
            validate_engine_model("codex", "gpt-5.6-pro")
