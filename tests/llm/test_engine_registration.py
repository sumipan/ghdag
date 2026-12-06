"""Engine registration — Refs sumipan/ghdag#8882."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ghdag.core.command import build_llm_cmd
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.core.exceptions import ConfigError
from ghdag.core.models.metrics import FailureClass
from ghdag.llm.engines import call
from ghdag.llm.registry import register_engine
from ghdag.workflow.loader import ValidationError, load_workflows

_SAMPLE_ENGINE = "sample-engine"
_SAMPLE_MODEL = "sample-model"
_ADAPTER_MODULE = "ghdag._test_sample_engine_adapter_8882"


def _sample_spec(*, adapter_ref: str) -> EngineSpec:
    return EngineSpec(
        name=_SAMPLE_ENGINE,
        cli="sample-cli",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model=_SAMPLE_MODEL,
        allowed_models=(_SAMPLE_MODEL,),
        output_adapter=adapter_ref,
    )


def _install_sample_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    class SampleAdapter:
        def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
            return b"registered-body"

        def extract_token_usage(self, stdout: bytes, stderr: bytes):
            return None

        def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple:
            return ()

        def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
            return "sample-session"

        def extract_error(self, stdout: bytes, stderr: bytes):
            return None

        def classify_failure(
            self,
            returncode: int,
            stdout: bytes,
            stderr: bytes,
        ) -> FailureClass | None:
            return FailureClass.ENGINE_ERROR

    module = types.ModuleType(_ADAPTER_MODULE)
    module.SampleAdapter = SampleAdapter
    monkeypatch.setitem(sys.modules, _ADAPTER_MODULE, module)


@pytest.fixture
def sample_engine(monkeypatch: pytest.MonkeyPatch):
    """Register sample-engine and remove it after the test."""
    _install_sample_adapter(monkeypatch)
    adapter_ref = f"{_ADAPTER_MODULE}:SampleAdapter"
    register_engine(_sample_spec(adapter_ref=adapter_ref))
    yield
    ENGINE_SPECS.pop(_SAMPLE_ENGINE, None)
    from ghdag.llm import engines as engines_mod

    engines_mod.ENGINE_DEFAULTS.pop(_SAMPLE_ENGINE, None)
    engines_mod._ENGINE_MODELS = None


def _workflow_dir(tmp_path: Path, *, engine: str) -> Path:
    yaml_content = f"""\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        engine: {engine}
        model: {_SAMPLE_MODEL}
"""
    (tmp_path / "test.yml").write_text(yaml_content, encoding="utf-8")
    templates = tmp_path / "templates"
    templates.mkdir(exist_ok=True)
    (templates / "step1.md").write_text("# step\n", encoding="utf-8")
    return tmp_path


def test_registered_engine_loads_workflow_and_unknown_still_fails(
    tmp_path: Path,
    sample_engine: None,
) -> None:
    """Refs sumipan/ghdag#8882 AC1."""
    workflows = load_workflows(_workflow_dir(tmp_path, engine=_SAMPLE_ENGINE))
    assert workflows[0].handlers["h"].steps[0].engine == _SAMPLE_ENGINE

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(_workflow_dir(bad_dir, engine="not-registered-engine"))
    assert exc_info.value.code == "STEP_ENGINE_UNKNOWN"
    assert "available engines:" in (exc_info.value.hint or "")


def test_registered_engine_builds_command_and_parses_call_result(
    sample_engine: None,
) -> None:
    """Refs sumipan/ghdag#8882 AC2."""
    cmd = build_llm_cmd(_SAMPLE_ENGINE, _SAMPLE_MODEL, "order.md")
    assert cmd == ["sample-cli", "--model", _SAMPLE_MODEL, "-p"]

    with patch("ghdag.llm.engines.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            stdout="ignored",
            stderr="",
            returncode=0,
        )
        success = call(
            "prompt",
            route=[(_SAMPLE_ENGINE, _SAMPLE_MODEL)],
        )
        mock_run.return_value = MagicMock(
            stdout="ignored",
            stderr="",
            returncode=1,
        )
        failed = call(
            "prompt",
            route=[(_SAMPLE_ENGINE, _SAMPLE_MODEL)],
        )

    assert success.body == "registered-body"
    assert success.session_id == "sample-session"
    assert failed.failure_class == FailureClass.ENGINE_ERROR


def test_duplicate_engine_reports_code_and_hint(
    monkeypatch: pytest.MonkeyPatch,
    sample_engine: None,
) -> None:
    """Refs sumipan/ghdag#8882 AC3."""
    _install_sample_adapter(monkeypatch)
    adapter_ref = f"{_ADAPTER_MODULE}:SampleAdapter"
    with pytest.raises(ConfigError) as exc_info:
        register_engine(_sample_spec(adapter_ref=adapter_ref))
    assert exc_info.value.code == "ENGINE_ALREADY_REGISTERED"
    assert exc_info.value.hint

    with pytest.raises(ConfigError) as builtin_exc:
        register_engine(
            EngineSpec(
                name="claude",
                cli="other-cli",
                input_mode=InputMode.STDIN,
                prompt_flag=PromptFlag.FLAG_ONLY,
                prompt_flag_token="-p",
                model_flag="--model",
                default_model="m",
            )
        )
    assert builtin_exc.value.code == "ENGINE_ALREADY_REGISTERED"
    assert builtin_exc.value.hint
