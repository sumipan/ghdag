from dataclasses import replace
import pytest
from ghdag.core.command import build_llm_cmd, render_exec_command
from ghdag.core.exceptions import ConfigError, EngineCapabilityError, GhdagError
from ghdag.llm import ENGINE_SPECS, TEXT_ONLY, call
def _raises(code, fn, exc_type=ConfigError, base=ValueError):
    with pytest.raises(exc_type) as ei: fn()
    assert isinstance(ei.value, GhdagError) and isinstance(ei.value, base)
    assert ei.value.code == code and ei.value.hint
    return ei.value
@pytest.mark.parametrize("fn, message", [
    (lambda: call("x", route=[("shell", "bash")], permission=replace(TEXT_ONLY, stream=True)), "shell engine does not support stream (got True)"),
    (lambda: call("x", route=[("shell", "bash")], permission=replace(TEXT_ONLY, sandbox="readonly")), "shell engine does not support sandbox != 'off' (got 'readonly')"),
    (lambda: call("x", route=[("codex", None)], permission=replace(TEXT_ONLY, permission_mode="plan")), "codex engine does not support permission_mode != default (got 'plan')"),
    (lambda: call("x", route=[("codex", None)], permission=replace(TEXT_ONLY, output_format="json")), "codex engine does not support output_format != 'text' (got 'json')"),
    (lambda: call("x", route=[("cursor", None)], permission=replace(TEXT_ONLY, allowed_tools=("Read",))), "cursor engine does not support allowed_tools (got ('Read',))"),
    (lambda: call("x", route=[("shell", "bash")], resume_session_id="s1"), "shell engine does not support resume (got 's1')"),
])
def test_capability_errors(fn, message):
    exc = _raises("ENGINE_CAPABILITY_UNSUPPORTED", fn, EngineCapabilityError, NotImplementedError)
    assert str(exc) == message and "supports_capability" in exc.hint
def test_config_errors():
    assert str(_raises("LLM_ROUTE_EMPTY", lambda: call("x", route=[]))) == "route must not be empty"
    exc = _raises("SANDBOX_CONTAINER_UNSUPPORTED", lambda: build_llm_cmd("claude", None, "x", permission=replace(TEXT_ONLY, sandbox="container")))
    assert str(exc) == "sandbox='container' is not supported by build_llm_cmd; use render_exec_command"
    assert "render_exec_command" in exc.hint
    exc = _raises("ENGINE_INPUT_MODE_INVALID", lambda: render_exec_command(replace(ENGINE_SPECS["claude"], input_mode=None), order_path="o", model=None))
    assert str(exc) == "Unknown input_mode: None"
