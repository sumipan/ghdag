import dataclasses, pytest, ghdag.llm.engines
from ghdag.core.exceptions import ConfigError
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec
from ghdag.core.models.metrics import FailureClass
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.codex import CodexAdapter
from ghdag.llm.adapters.codex_jsonl import CodexJsonlAdapter
from ghdag.llm.engines import EngineModelError, validate_engine_model
def _code(*args, **kw) -> str:
    return pytest.raises(EngineModelError, validate_engine_model, *args, **kw).value.code
def test_no_models_file_is_unrestricted(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path); monkeypatch.setattr(ghdag.llm.engines, "_ENGINE_MODELS", None)
    assert "allowed_models" not in {f.name for f in dataclasses.fields(EngineSpec)}
    assert ghdag.llm.engines.get_engine_models() == {name: [] for name in ENGINE_SPECS}
    assert validate_engine_model("cursor", "some-new-model") == "some-new-model" and validate_engine_model("shell", "bash") == "bash"
    assert validate_engine_model("claude", None) == ENGINE_SPECS["claude"].default_model
    assert _code("nope", "x") == "ENGINE_UNKNOWN" and _code("cursor", "  ") == "MODEL_NOT_ALLOWED"
    pytest.raises(EngineModelError, validate_engine_model, "shell", None)
def test_models_file_restricts(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path); monkeypatch.setattr(ghdag.llm.engines, "_ENGINE_MODELS", None)
    (tmp_path / ".ghdag").mkdir(); (tmp_path / ".ghdag" / "models.yml").write_text("engines:\n  cursor: [composer-2.5]\n")
    assert validate_engine_model("cursor", "composer-2.5") == "composer-2.5" and _code("cursor", "composer-9") == "MODEL_NOT_ALLOWED"
@pytest.mark.parametrize(("adapter", "stdout", "stderr", "expected"), [
    (get_output_adapter("claude"), b'{"type":"result","subtype":"success","is_error":true,"result":"There\'s an issue with the selected model (claude-nope). It may not exist or you may not have access to it. Run --model to pick a different model."}\n', b"", FailureClass.REJECTED),
    (get_output_adapter("cursor"), b"Cannot use this model: nope. Available models: auto, composer-2.5, gpt-5.2\n", b"", FailureClass.REJECTED),
    (get_output_adapter("cursor"), b"", b"Cannot use this model: nope. Available models:\n", FailureClass.ENGINE_ERROR),
    (CodexJsonlAdapter(), b"", b'{"type":"error","status":400,"error":{"type":"invalid_request_error","code":"model_not_found","message":"The model `nope` does not exist or you do not have access to it."}}\n', FailureClass.REJECTED),
    (CodexAdapter(), b"", b'{"error": {"code": "model_not_found"}}\n', FailureClass.REJECTED),
    (CodexJsonlAdapter(), b"", b'{"type":"error","message":"{\\"error\\":{\\"code\\":\\"model_not_found\\"}}"}\n', FailureClass.REJECTED),
    (get_output_adapter("codex"), b"", b"stream disconnected\n", FailureClass.ENGINE_ERROR),
])
def test_unknown_model_output_is_rejected(adapter, stdout: bytes, stderr: bytes, expected: FailureClass) -> None:
    assert adapter.classify_failure(1, stdout, stderr) is expected
def test_launch_env_field_and_lookup() -> None:
    from ghdag.core.engine_spec import engine_launch_env, launch_env_names
    assert {f.name: f.default for f in dataclasses.fields(EngineSpec)}["launch_env"] == ()
    assert ENGINE_SPECS["claude"].launch_env == (("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "1"),)
    assert engine_launch_env("claude") == {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
    assert engine_launch_env(None) == {} and engine_launch_env("nope") == {}
    assert engine_launch_env("cursor") == {} and engine_launch_env("codex") == {}
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" in launch_env_names()


def test_non_input_mode_is_refused_at_construction() -> None:
    with pytest.raises(ConfigError) as ei:
        dataclasses.replace(ENGINE_SPECS["claude"], input_mode="STDIN")
    assert ei.value.code == "ENGINE_INPUT_MODE_INVALID"
    assert ei.value.message == "Unknown input_mode: 'STDIN'"
    assert ei.value.hint == "set EngineSpec.input_mode to InputMode.STDIN, InputMode.STDIN_NDJSON or InputMode.ARGV"


def test_engine_specs_are_built() -> None:
    assert {"claude", "cursor", "shell", "codex"} <= set(ENGINE_SPECS)
