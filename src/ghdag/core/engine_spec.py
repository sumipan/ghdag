"""ghdag.core.engine_spec — single source of truth for EngineSpec"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, auto
from typing import Literal

ResumeStyle = Literal["flag", "subcommand"]
StreamFormat = Literal["stream-json", "jsonl"]

logger = logging.getLogger(__name__)

_WARNED_ENGINES: set[str] = set()


class InputMode(Enum):
    STDIN = auto()  # feed via `< <order>` (default)
    STDIN_NDJSON = auto()  # wrap order as NDJSON on stdin (agy stream-json)
    ARGV = auto()   # put the order path at the end of argv (shell)


class PromptFlag(Enum):
    NONE = auto()       # do not emit the flag at all (shell, codex)
    FLAG_ONLY = auto()  # `-p` only, no value (claude, gemini, cursor)


DangerFlagPosition = Literal["leading", "trailing"]


@dataclass(frozen=True)
class EngineSpec:
    name: str
    cli: str
    input_mode: InputMode
    prompt_flag: PromptFlag
    prompt_flag_token: str | None  # e.g. "-p". None when NONE
    model_flag: str | None
    default_model: str | None
    danger_flag: str | None = None
    danger_flag_position: DangerFlagPosition = "trailing"
    extra_args: tuple[str, ...] = ()
    subcommand: tuple[str, ...] = ()  # subcommand expanded right after cli (e.g. codex → ("exec", "-"))
    pre_subcommand_args: tuple[str, ...] = ()  # static args after cli, before subcommand
    cli_aliases: tuple[str, ...] = ()  # legacy CLI names for matching only (not used to build argv)
    verified: bool = True
    resume_binds_workspace: bool = False
    prelaunch_quota_probe: bool = False
    web_search_args: tuple[str, ...] = ()
    isolation_args: tuple[str, ...] = ()
    isolation_home: tuple[str, str] | None = None
    resume_style: ResumeStyle | None = None
    stream_format: StreamFormat = "stream-json"
    json_body_from_adapter: bool = False
    stall_guard: bool = False
    output_adapter: str | None = None
    permission_flag_builder: str | None = None
    unsupported_permission_attrs: frozenset[str] = frozenset()
    ignored_permission_attrs: frozenset[str] = frozenset()
    bypass_permission_mode: bool = False
    allowed_models: tuple[str, ...] = ()
    quota_probe_model: str | None = None


def warn_if_unverified(spec: EngineSpec | None) -> None:
    """Log once per process when launching an engine the maintainers have not verified."""
    if spec is None or spec.verified:
        return
    if spec.name in _WARNED_ENGINES:
        return
    _WARNED_ENGINES.add(spec.name)
    logger.warning(
        "engine %r is defined but not verified by the maintainers; "
        "its CLI integration may be out of date",
        spec.name,
    )


ENGINE_SPECS: dict[str, EngineSpec] = {
    "claude": EngineSpec(
        name="claude", cli="claude",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model="claude-sonnet-4-6",
        danger_flag="--dangerously-skip-permissions",
        danger_flag_position="trailing",
        # --disable-slash-commands is added only when isolation=True (GHDAG_ENGINE_ISOLATION)
        extra_args=("--output-format", "stream-json", "--verbose"),
        resume_style="flag",
        json_body_from_adapter=True,
        isolation_args=("--disable-slash-commands",),
        output_adapter="ghdag.llm.adapters.claude_json:ClaudeJsonAdapter",
        permission_flag_builder="ghdag.core.command:_build_claude_flags",
        allowed_models=(
            "claude-opus-4-7",
            "claude-opus-4-6",
            "claude-sonnet-4-6",
            "claude-haiku-4-5-20251001",
        ),
        quota_probe_model="claude-haiku-4-5-20251001",
    ),
    "agy": EngineSpec(
        name="agy", cli="agy",
        input_mode=InputMode.STDIN_NDJSON,
        prompt_flag=PromptFlag.NONE,
        prompt_flag_token=None,
        model_flag="--model",
        default_model="gemini-4-hydrogen-medium",
        danger_flag="--dangerously-skip-permissions",
        danger_flag_position="trailing",
        extra_args=("--input-format", "stream-json", "--output-format", "stream-json"),
        verified=False,
        resume_binds_workspace=True,
        prelaunch_quota_probe=True,
        resume_style="flag",
        output_adapter="ghdag.llm.adapters.agy_stream:AgyStreamAdapter",
        permission_flag_builder="ghdag.core.command:_build_agy_flags",
        unsupported_permission_attrs=frozenset(
            {
                "allowed_tools",
                "disallowed_tools",
                "web_search",
                "isolation",
                "permission_mode",
            }
        ),
        ignored_permission_attrs=frozenset({"disallowed_tools"}),
        bypass_permission_mode=True,
        allowed_models=(
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-xhigh",
        ),
        quota_probe_model="gemini-4-hydrogen-medium",
    ),
    "gemini": EngineSpec(
        name="gemini", cli="gemini",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model="gemini-2.5-flash",
        danger_flag=None,
        danger_flag_position="trailing",
        extra_args=("--approval-mode", "yolo"),
        verified=False,
        unsupported_permission_attrs=frozenset(
            {
                "disallowed_tools",
                "allowed_tools",
                "permission_mode",
                "stream",
                "sandbox",
                "resume",
                "web_search",
            }
        ),
        allowed_models=(
            "gemini-2.5-pro",
            "gemini-2.5-flash",
        ),
    ),
    "cursor": EngineSpec(
        name="cursor", cli="cursor-agent",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model="auto",
        danger_flag="--force",
        danger_flag_position="leading",
        # DAG default is stream-json (#2967). The required --print(-p) is ensured by prompt_flag.
        extra_args=("--output-format", "stream-json", "--stream-partial-output"),
        cli_aliases=("agent",),
        resume_style="flag",
        json_body_from_adapter=True,
        stall_guard=True,
        output_adapter="ghdag.llm.adapters.cursor_stream:CursorStreamAdapter",
        permission_flag_builder="ghdag.core.command:_build_cursor_flags",
        unsupported_permission_attrs=frozenset(
            {"allowed_tools", "permission_mode", "isolation"}
        ),
        ignored_permission_attrs=frozenset({"disallowed_tools", "web_search"}),
        bypass_permission_mode=True,
        allowed_models=(
            "auto",
            "composer-2",
            "composer-2-fast",
            "gpt-5.2",
            "gpt-5.3-codex",
            "gpt-5.3-codex-fast",
            "gpt-5.3-codex-high",
            "gpt-5.3-codex-high-fast",
            "gpt-5.4-medium-fast",
        ),
    ),
    "shell": EngineSpec(
        name="shell", cli="bash",
        input_mode=InputMode.ARGV,
        prompt_flag=PromptFlag.NONE,
        prompt_flag_token=None,
        model_flag=None,
        default_model=None,
        danger_flag=None,
        danger_flag_position="trailing",
        extra_args=("-o", "pipefail"),
        unsupported_permission_attrs=frozenset(
            {"stream", "sandbox", "resume", "web_search"}
        ),
        allowed_models=("bash",),
    ),
    "codex": EngineSpec(
        name="codex", cli="codex",
        subcommand=("exec", "-"),
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.NONE,
        prompt_flag_token=None,
        model_flag="--model",
        default_model="gpt-5.6-terra",
        danger_flag="--dangerously-bypass-approvals-and-sandbox",
        danger_flag_position="trailing",
        extra_args=("--json", "--skip-git-repo-check"),
        web_search_args=("--search",),
        isolation_args=("-c", "skills.include_instructions=false"),
        isolation_home=("CODEX_HOME", "/var/tmp/ghdag-dag-codex/"),
        resume_style="subcommand",
        stream_format="jsonl",
        output_adapter="ghdag.llm.adapters.codex_jsonl:CodexJsonlAdapter",
        permission_flag_builder="ghdag.core.command:_build_codex_flags",
        unsupported_permission_attrs=frozenset({"permission_mode", "output_format"}),
        ignored_permission_attrs=frozenset({"allowed_tools", "disallowed_tools"}),
        bypass_permission_mode=True,
        allowed_models=(
            "gpt-5.6-terra",
            "gpt-5.6-luna",
            "gpt-5.5",
            "gpt-5.4-mini",
        ),
    ),
}
