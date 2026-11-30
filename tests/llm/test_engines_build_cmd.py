"""Tests for ghdag.llm — one-shot LLM call interface"""

from __future__ import annotations

import pytest

from ghdag.core.capabilities import WEB_RESEARCH, Permission
from ghdag.core.command import _build_agy_flags
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.llm.engines import _engine_stdin, build_llm_cmd
from ghdag.llm.ndjson_prompt import wrap_prompt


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
def test_agy_permission_flags(
    permission: Permission,
    danger: bool,
    expected_head: str,
) -> None:
    """Refs sumipan/ghdag#8298 AC3."""
    flags = _build_agy_flags(permission, danger)
    assert flags[0] == expected_head
    assert flags[-4:] == _STREAM_JSON_PAIR


def test_agy_readonly_with_bypass_raises() -> None:
    """Refs sumipan/ghdag#8298 AC3."""
    with pytest.raises(ValueError):
        _build_agy_flags(
            Permission(sandbox="readonly"),
            dangerously_skip_permissions=True,
        )


def test_agy_prompt_not_in_argv() -> None:
    """Refs sumipan/ghdag#8298 AC4."""
    cmd = build_llm_cmd("agy", "gemini-4-hydrogen-medium", "HELLO-PROMPT")
    assert cmd == [
        "agy",
        "--model",
        "gemini-4-hydrogen-medium",
        "--mode=accept-edits",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
    ]


def test_agy_resume_argv() -> None:
    """Refs sumipan/ghdag#8339 AC4."""
    cmd = build_llm_cmd(
        "agy",
        "gemini-4-hydrogen-medium",
        "ignored",
        resume_session_id="abc",
    )
    assert cmd[cmd.index("--resume") : cmd.index("--resume") + 2] == [
        "--resume",
        "abc",
    ]
    assert "ignored" not in cmd


def test_agy_stdin_is_ndjson() -> None:
    """Refs sumipan/ghdag#8298 AC12."""
    agy_stdin = _engine_stdin(ENGINE_SPECS["agy"], "P", "S")
    assert agy_stdin == wrap_prompt("P\n\nS")
    claude_stdin = _engine_stdin(ENGINE_SPECS["claude"], "P", "S")
    assert claude_stdin == "P\n\nS"
