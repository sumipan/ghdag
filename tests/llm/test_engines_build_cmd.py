"""Tests for ghdag.llm — one-shot LLM call interface"""

from __future__ import annotations

import sys
import types

import pytest

from ghdag.core.capabilities import WEB_RESEARCH, Permission
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.llm.engines import _engine_stdin, build_llm_cmd
from ghdag.llm.ndjson_prompt import wrap_prompt
from ghdag.llm.registry import register_engine

_PERM_MODULE = "ghdag._test_sample_ndjson_perm_build_cmd"
_ADAPTER_MODULE = "ghdag._test_sample_ndjson_adapter_build_cmd"
_SAMPLE_NDJSON = "sample-ndjson"
_SAMPLE_MODEL = "sample-model"


def _install_ndjson_helpers(monkeypatch: pytest.MonkeyPatch) -> EngineSpec:
    def build_flags(
        permission: Permission, dangerously_skip_permissions: bool
    ) -> list[str]:
        bypass = (
            dangerously_skip_permissions
            or permission.permission_mode == "bypassPermissions"
        )
        flags: list[str] = []
        if permission.sandbox == "readonly":
            if bypass:
                raise ValueError("sandbox='readonly' conflicts with bypass permissions")
            flags.append("--mode=plan")
        elif bypass:
            flags.append("--dangerously-skip-permissions")
        else:
            flags.append("--mode=accept-edits")
        flags += ["--input-format", "stream-json", "--output-format", "stream-json"]
        return flags

    perm_mod = types.ModuleType(_PERM_MODULE)
    perm_mod.build_flags = build_flags
    monkeypatch.setitem(sys.modules, _PERM_MODULE, perm_mod)

    class SampleAdapter:
        def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
            return stdout

        def extract_token_usage(self, stdout: bytes, stderr: bytes):
            return None

        def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple:
            return ()

        def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
            return None

        def extract_error(self, stdout: bytes, stderr: bytes):
            return None

        def classify_failure(self, returncode: int, stdout: bytes, stderr: bytes):
            return None

    adapter_mod = types.ModuleType(_ADAPTER_MODULE)
    adapter_mod.SampleAdapter = SampleAdapter
    monkeypatch.setitem(sys.modules, _ADAPTER_MODULE, adapter_mod)

    spec = EngineSpec(
        name=_SAMPLE_NDJSON,
        cli="sample-ndjson-cli",
        input_mode=InputMode.STDIN_NDJSON,
        prompt_flag=PromptFlag.NONE,
        prompt_flag_token=None,
        model_flag="--model",
        default_model=_SAMPLE_MODEL,
        allowed_models=(_SAMPLE_MODEL,),
        resume_style="flag",
        output_adapter=f"{_ADAPTER_MODULE}:SampleAdapter",
        permission_flag_builder=f"{_PERM_MODULE}:build_flags",
        bypass_permission_mode=True,
    )
    register_engine(spec)
    return spec


@pytest.fixture
def sample_ndjson_engine(monkeypatch: pytest.MonkeyPatch):
    spec = _install_ndjson_helpers(monkeypatch)
    yield spec
    ENGINE_SPECS.pop(_SAMPLE_NDJSON, None)
    from ghdag.llm import engines as engines_mod

    engines_mod.ENGINE_DEFAULTS.pop(_SAMPLE_NDJSON, None)
    engines_mod._ENGINE_MODELS = None


class TestBuildLLMCmd:

    def test_basic_gemini(self):
        """Basic gemini command construction (no capabilities flags)"""
        cmd = build_llm_cmd("gemini", "gemini-2.5-flash", "hello")
        assert cmd == ["gemini", "--model", "gemini-2.5-flash", "-p"]

    def test_basic_cursor(self):
        """Basic cursor command construction (CLI is cursor-agent, no capabilities flags)"""
        cmd = build_llm_cmd("cursor", "composer-2", "hello")
        assert cmd == ["cursor-agent", "--model", "composer-2", "-p"]


class TestBuildLLMCmdCapabilities:

    def test_web_research(self):
        """WEB_RESEARCH: --allowed-tools and --disallowed-tools both present"""
        cmd = build_llm_cmd("claude", "claude-sonnet-4-6", "hello", permission=WEB_RESEARCH)
        assert "--allowed-tools" in cmd
        allowed_idx = cmd.index("--allowed-tools")
        allowed_val = cmd[allowed_idx + 1]
        for tool in ("WebFetch", "WebSearch", "Read", "Grep", "Glob"):
            assert tool in allowed_val
        assert "--disallowed-tools" in cmd

    def test_claude_web_search_merges_explicit_allowed_tools(self):
        caps = Permission(
            web_search=True,
            allowed_tools=("Read", "WebSearch"),
        )
        cmd = build_llm_cmd("claude", "claude-sonnet-4-6", "hello", permission=caps)
        allowed_idx = cmd.index("--allowed-tools")
        assert cmd[allowed_idx + 1] == "Read,WebSearch,WebFetch"


_STREAM_JSON_PAIR = ["--input-format", "stream-json", "--output-format", "stream-json"]


@pytest.mark.parametrize(
    ("permission", "danger", "expected_head"),
    [
        (Permission(), False, "--mode=accept-edits"),
        (Permission(), True, "--dangerously-skip-permissions"),
        (Permission(sandbox="readonly"), False, "--mode=plan"),
    ],
)
def test_ndjson_permission_flags(
    sample_ndjson_engine: EngineSpec,
    permission: Permission,
    danger: bool,
    expected_head: str,
) -> None:
    """Refs sumipan/ghdag#8298 AC3 — registered STDIN_NDJSON engine."""
    from ghdag.core.command import _resolve_permission_flag_builder

    builder = _resolve_permission_flag_builder(sample_ndjson_engine)
    assert builder is not None
    flags = builder(permission, danger)
    assert flags[0] == expected_head
    assert flags[-4:] == _STREAM_JSON_PAIR


def test_ndjson_readonly_with_bypass_raises(sample_ndjson_engine: EngineSpec) -> None:
    from ghdag.core.command import _resolve_permission_flag_builder

    builder = _resolve_permission_flag_builder(sample_ndjson_engine)
    assert builder is not None
    with pytest.raises(ValueError):
        builder(Permission(sandbox="readonly"), dangerously_skip_permissions=True)


def test_ndjson_prompt_not_in_argv(sample_ndjson_engine: EngineSpec) -> None:
    """Refs sumipan/ghdag#8298 AC4."""
    cmd = build_llm_cmd(_SAMPLE_NDJSON, _SAMPLE_MODEL, "HELLO-PROMPT")
    assert cmd == [
        "sample-ndjson-cli",
        "--model",
        _SAMPLE_MODEL,
        "--mode=accept-edits",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
    ]


def test_ndjson_resume_argv(sample_ndjson_engine: EngineSpec) -> None:
    """Refs sumipan/ghdag#8339 AC4."""
    cmd = build_llm_cmd(
        _SAMPLE_NDJSON,
        _SAMPLE_MODEL,
        "ignored",
        resume_session_id="abc",
    )
    assert cmd[cmd.index("--resume") : cmd.index("--resume") + 2] == [
        "--resume",
        "abc",
    ]
    assert "ignored" not in cmd


def test_ndjson_stdin_is_wrapped(sample_ndjson_engine: EngineSpec) -> None:
    """Refs sumipan/ghdag#8298 AC12."""
    ndjson_stdin = _engine_stdin(sample_ndjson_engine, "P", "S")
    assert ndjson_stdin == wrap_prompt("P\n\nS")
    claude_stdin = _engine_stdin(ENGINE_SPECS["claude"], "P", "S")
    assert claude_stdin == "P\n\nS"
