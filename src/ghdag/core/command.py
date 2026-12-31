"""ghdag.core.command — pure command-string construction and Engine Adapter."""

from __future__ import annotations

import dataclasses
import importlib
import re
import shlex
import sys
from collections.abc import Callable
from typing import Protocol, cast

from ghdag.core.capabilities import TEXT_ONLY, Permission
from ghdag.core.container import container_prefix
from ghdag.core.engine_spec import (
    ENGINE_SPECS,
    EngineSpec,
    InputMode,
    PromptFlag,
    engine_launch_env,
)
from ghdag.core.exceptions import ConfigError, GhdagError

__all__ = [
    "AdapterNotFoundError",
    "EngineAdapter",
    "FULL_ACCESS_DEFAULT_ANNOTATION",
    "_GenericAdapter",
    "_dedupe_extra_args",
    "build_llm_cmd",
    "build_permission_flags",
    "get_command_adapter",
    "inject_resume",
    "render_exec_command",
]

# Annotation key set by _GenericAdapter.build_exec_record when no permission was given
# and the engine's danger flag was added. exec_jsonl.append reads it through this constant.
FULL_ACCESS_DEFAULT_ANNOTATION = "full_access_default_applied"

_RESUME_ALREADY_CLAUDE_CURSOR = re.compile(r"(?<!\S)--resume(?=[\s=]|$)")
_RESUME_ALREADY_CODEX = re.compile(r"(?<!\S)exec\s+resume(?!\S)")
_MODEL_WITH_VALUE = re.compile(r"(?<!\S)--model\s+(?:'[^']*'|\S+)")


def _dedupe_extra_args(
    extra_args: tuple[str, ...], perm_flags: list[str]
) -> list[str]:
    """Remove flags already emitted by perm_flags from extra_args.

    Flags from EngineSpec.permission_flag_builder (perm_flags) and EngineSpec.extra_args are
    assembled independently, so the same flag can come from both and be duplicated in argv.
    CLIs that reject duplicates, such as codex's `--json`, die immediately with
    `error: the argument '--json' cannot be used multiple times`,
    so the builder side wins and the flag is dropped from extra_args.

    Whether a flag takes a value (`--output-format json`) is decided by whether the next token starts with `-`.

    claude's DAG default extra_args is `--output-format stream-json --verbose` (#2966).
    When the builder emits a different `--output-format` (e.g. json_only), not only the
    stream-json pair is dropped but also its companion `--verbose` (a stream-only flag).
    """
    emitted = {tok for tok in perm_flags if tok.startswith("-")}
    result: list[str] = []
    i = 0
    stripped_stream_format = False
    while i < len(extra_args):
        tok = extra_args[i]
        takes_value = (
            tok.startswith("-")
            and i + 1 < len(extra_args)
            and not extra_args[i + 1].startswith("-")
        )
        if tok.startswith("-") and tok in emitted:
            if (
                tok == "--output-format"
                and takes_value
                and extra_args[i + 1] == "stream-json"
            ):
                stripped_stream_format = True
            i += 2 if takes_value else 1
            continue
        result.append(tok)
        if takes_value:
            result.append(extra_args[i + 1])
            i += 2
        else:
            i += 1
    if stripped_stream_format:
        result = [
            tok for tok in result
            if tok not in {"--verbose", "--stream-partial-output"}
        ]
    return result


_CLAUDE_WEB_SEARCH_DEFAULT_TOOLS: tuple[str, ...] = (
    "WebFetch",
    "WebSearch",
    "Read",
    "Grep",
    "Glob",
)


def _claude_allowed_tools(permission: Permission) -> tuple[str, ...]:
    """Resolve --allowed-tools for claude from allowed_tools and web_search."""
    if permission.web_search:
        if not permission.allowed_tools:
            return _CLAUDE_WEB_SEARCH_DEFAULT_TOOLS
        merged = list(permission.allowed_tools)
        for tool in ("WebFetch", "WebSearch"):
            if tool not in merged:
                merged.append(tool)
        seen: set[str] = set()
        deduped: list[str] = []
        for tool in merged:
            if tool in seen:
                continue
            seen.add(tool)
            deduped.append(tool)
        return tuple(deduped)
    return permission.allowed_tools


def _capability_pre_subcommand_args(
    spec: EngineSpec,
    permission: Permission | None,
) -> tuple[str, ...]:
    """Static spec.pre_subcommand_args plus capability-derived pre-subcommand args."""
    parts = list(spec.pre_subcommand_args)
    if permission is not None and permission.web_search:
        for arg in spec.web_search_args:
            if arg not in parts:
                parts.append(arg)
    return tuple(parts)


def _build_claude_flags(
    permission: Permission, dangerously_skip_permissions: bool
) -> list[str]:
    # sandbox=readonly → --permission-mode plan (read-only Bash allowed, mutations denied).
    # Combining it with an explicit permission_mode is rejected because the meanings conflict.
    if permission.sandbox == "readonly":
        if permission.permission_mode != "default":
            raise ConfigError(
                "sandbox='readonly' conflicts with explicit permission_mode="
                f"{permission.permission_mode!r}; use one or the other",
                code="PERMISSION_INVALID",
                hint=(
                    "use sandbox='readonly' or set permission_mode, "
                    "not both"
                ),
            )
        flags = ["--permission-mode", "plan"]
    else:
        flags = ["--permission-mode", permission.permission_mode]
    # stream=True → stream-json --verbose. EngineSpec.extra_args carries the same flags, so
    # render_exec_command deduplicates them with _dedupe_extra_args (#2966).
    if permission.stream:
        flags += ["--output-format", "stream-json", "--verbose"]
    elif permission.output_format != "text":
        flags += ["--output-format", permission.output_format]
    allowed_tools = _claude_allowed_tools(permission)
    if allowed_tools:
        flags += ["--allowed-tools", ",".join(allowed_tools)]
    if permission.disallowed_tools:
        flags += ["--disallowed-tools", ",".join(permission.disallowed_tools)]
    # --disable-slash-commands is added by build_llm_cmd / render_exec_command
    # only when the caller passes isolation=True.
    if dangerously_skip_permissions:
        flags += ["--dangerously-skip-permissions"]
    return flags


def _build_cursor_flags(
    permission: Permission, dangerously_skip_permissions: bool
) -> list[str]:
    # cursor CLI `--sandbox <enabled|disabled>` is a binary mode that overrides config
    # (observed via agent --help). When enabled, Cursor's sandbox is enforced.
    # Details of write/network blocking depend on the CLI/config. Combining with --force is contradictory.
    # When stream=True, emit --output-format stream-json --stream-partial-output and
    # avoid duplicates with EngineSpec.extra_args via _dedupe_extra_args (#2967 / #2968).
    flags: list[str] = []
    bypass = dangerously_skip_permissions or permission.permission_mode == "bypassPermissions"
    if permission.sandbox == "readonly":
        if bypass:
            raise ConfigError(
                "sandbox='readonly' conflicts with --force (bypass permissions)",
                code="PERMISSION_INVALID",
                hint="use sandbox='readonly' or bypass permissions, not both",
            )
        flags += ["--sandbox", "enabled"]
    elif bypass:
        flags.append("--force")
    if permission.stream:
        flags += ["--output-format", "stream-json", "--stream-partial-output"]
    elif permission.output_format != "text":
        flags += ["--output-format", permission.output_format]
    return flags


def _build_codex_flags(
    permission: Permission, dangerously_skip_permissions: bool
) -> list[str]:
    # permission_mode is also checked for the exec.jsonl path (render_exec_command).
    # render_exec_command calls the builder with dangerously_skip_permissions=False fixed, so
    # without looking at capabilities DANGEROUS_FULL_ACCESS would not become a CLI flag and
    # codex would start in the workspace-write sandbox, unable to write outside cwd.
    # The call() path never reaches this branch, because _validate_permission_for_engine
    # rejects codex with permission_mode != "default".
    flags = ["--json", "--skip-git-repo-check"]
    bypass = dangerously_skip_permissions or permission.permission_mode == "bypassPermissions"
    if permission.sandbox == "readonly":
        if bypass:
            raise ConfigError(
                "sandbox='readonly' conflicts with dangerously-bypass-sandbox",
                code="PERMISSION_INVALID",
                hint="use sandbox='readonly' or bypass permissions, not both",
            )
        flags += ["-s", "read-only"]
    elif bypass:
        flags.append("--dangerously-bypass-approvals-and-sandbox")
    return flags


def _resolve_permission_flag_builder(
    spec: EngineSpec,
) -> Callable[[Permission, bool], list[str]] | None:
    ref = spec.permission_flag_builder
    if ref is None:
        return None
    module_path, _, func_name = ref.partition(":")
    if not module_path or not func_name:
        raise ConfigError(
            f"invalid permission_flag_builder ref: {ref!r}",
            code="ENGINE_SPEC_INVALID",
            hint="use module.path:callable_name for permission_flag_builder",
        )
    try:
        module = importlib.import_module(module_path)
        builder = getattr(module, func_name)
    except (ImportError, AttributeError) as exc:
        raise ConfigError(
            f"cannot resolve permission_flag_builder ref: {ref!r}",
            code="ENGINE_SPEC_INVALID",
            hint="check the module path and attribute name in the ref",
        ) from exc
    if not callable(builder):
        raise ConfigError(
            f"permission_flag_builder ref is not callable: {ref!r}",
            code="ENGINE_SPEC_INVALID",
            hint="permission_flag_builder must name a callable",
        )
    return cast(Callable[[Permission, bool], list[str]], builder)


def _permission_flags(
    spec: EngineSpec,
    permission: Permission,
    dangerously_skip_permissions: bool,
) -> list[str]:
    builder = _resolve_permission_flag_builder(spec)
    if builder:
        return builder(permission, dangerously_skip_permissions)
    if dangerously_skip_permissions and spec.danger_flag:
        return [spec.danger_flag]
    return []


def build_permission_flags(
    engine: str,
    permission: Permission = TEXT_ONLY,
    dangerously_skip_permissions: bool = False,
) -> list[str]:
    """Return the permission flags that build_llm_cmd adds for an engine.

    Raises:
        ConfigError: the engine is not registered (code ENGINE_UNKNOWN).
    """
    spec = ENGINE_SPECS.get(engine)
    if spec is None:
        available = sorted(ENGINE_SPECS)
        raise ConfigError(
            f"Unknown engine: {engine!r}. Available: {available}",
            code="ENGINE_UNKNOWN",
            hint=f"use one of the registered engines: {', '.join(available)}",
        )
    return _permission_flags(spec, permission, dangerously_skip_permissions)


def _applies_danger_default(spec: EngineSpec, permission: Permission | None) -> bool:
    """True when render_exec_command adds spec.danger_flag because permission is None."""
    return (
        permission is None
        and bool(spec.danger_flag)
        and spec.input_mode in (InputMode.STDIN, InputMode.STDIN_NDJSON)
    )


def render_exec_command(
    spec: EngineSpec,
    *,
    order_path: str,
    model: str | None,
    prompt: str | None = None,
    permission: Permission | None = None,
    resume_session_id: str | None = None,
    isolation: bool = False,
) -> str:
    """For the command field of exec.jsonl (does not include the tee pipe).

    prompt is ignored for FLAG_ONLY / NONE (not put in argv; input is stdin / ARGV only).
    When permission is None, EngineSpec.danger_flag is used as before.
    _GenericAdapter.build_exec_record marks such records with
    annotations.full_access_default_applied, and exec_jsonl.append warns about them
    and lists them in full_access_default_uuids of the task_enqueued audit record.
    When permission is given, flags are generated via permission_flag_builder and
    flags emitted by the builder are removed from extra_args (_dedupe_extra_args).
    When isolation=True and the engine is claude, --disable-slash-commands is added.
    When isolation=True and the engine is codex, -c skills.include_instructions=false is added (#5541).
    sandbox="container" wraps the engine CLI with container_prefix (engine flags are
    the same as sandbox="off"; stdin is redirected on the host and forwarded via -i).
    """
    del prompt  # not put in argv for FLAG_ONLY / NONE

    perm_flags: list[str] = []
    if permission is not None:
        builder = _resolve_permission_flag_builder(spec)
        if builder:
            perm_flags = builder(permission, False)

    effective_extra_args = _dedupe_extra_args(spec.extra_args, perm_flags)
    if isolation:
        effective_extra_args = [*effective_extra_args, *spec.isolation_args]
    resume_flags: list[str] = []
    subcommand = list(spec.subcommand)
    if resume_session_id:
        if spec.resume_style == "flag":
            resume_flags = ["--resume", f"'{resume_session_id}'"]
        elif spec.resume_style == "subcommand" and spec.subcommand:
            subcommand = [
                spec.subcommand[0],
                "resume",
                f"'{resume_session_id}'",
            ]

    in_container = permission is not None and permission.sandbox == "container"

    if spec.input_mode is InputMode.ARGV:
        if in_container:
            raise ConfigError(
                f"sandbox='container' is not supported for ARGV engine {spec.name!r}",
                code="PERMISSION_INVALID",
                hint="container sandbox is only supported for stdin-based engines",
            )
        pre_args = _capability_pre_subcommand_args(spec, permission)
        parts = [spec.cli, *pre_args, *spec.subcommand]
        if spec.extra_args:
            parts.extend(spec.extra_args)
        parts.append(shlex.quote(order_path))
        return " ".join(parts)

    if spec.input_mode not in {InputMode.STDIN, InputMode.STDIN_NDJSON}:
        raise ConfigError(
            f"Unknown input_mode: {spec.input_mode!r}",
            code="ENGINE_INPUT_MODE_INVALID",
            hint="set EngineSpec.input_mode to InputMode.STDIN, InputMode.STDIN_NDJSON or InputMode.ARGV",
        )

    pre_args = _capability_pre_subcommand_args(spec, permission)
    if in_container:
        if spec.input_mode is InputMode.STDIN_NDJSON:
            raise ConfigError(
                f"sandbox='container' is not supported for STDIN_NDJSON engine {spec.name!r}",
                code="PERMISSION_INVALID",
                hint="container sandbox is only supported for stdin-based engines",
            )
        assert permission is not None
        extra = tuple(
            n for n in engine_launch_env(spec.name) if n not in permission.container_env
        )
        container_perm = (
            dataclasses.replace(
                permission, container_env=(*permission.container_env, *extra)
            )
            if extra
            else permission
        )
        parts = [*container_prefix(container_perm), spec.cli]
    else:
        parts = [spec.cli]
    parts.extend(pre_args)
    parts.extend(subcommand)

    def _append_prompt_flag() -> None:
        if spec.prompt_flag is PromptFlag.FLAG_ONLY and spec.prompt_flag_token:
            parts.append(spec.prompt_flag_token)

    def _append_model() -> None:
        if spec.model_flag and model:
            parts.append(spec.model_flag)
            parts.append(f"'{model}'")

    def _append_danger_or_perm() -> None:
        if permission is None:
            if spec.danger_flag:
                parts.append(spec.danger_flag)
        else:
            parts.extend(shlex.quote(flag) for flag in perm_flags)

    if spec.danger_flag_position == "leading":
        # cursor: model → prompt → resume → danger/perm → extra_args
        _append_model()
        _append_prompt_flag()
        if resume_flags:
            parts.extend(resume_flags)
        _append_danger_or_perm()
        if effective_extra_args:
            parts.extend(effective_extra_args)
    else:
        # claude / cursor / codex: prompt → model → resume → extra_args → danger/perm
        _append_prompt_flag()
        _append_model()
        if resume_flags:
            parts.extend(resume_flags)
        if effective_extra_args:
            parts.extend(effective_extra_args)
        _append_danger_or_perm()

    engine_cmd = " ".join(parts)
    if spec.input_mode is InputMode.STDIN_NDJSON:
        prefix = (
            f"{shlex.quote(sys.executable)} -m ghdag.llm.ndjson_prompt "
            f"< {shlex.quote(order_path)} | "
        )
        return prefix + engine_cmd
    return engine_cmd + f" < {shlex.quote(order_path)}"


def inject_resume(spec: EngineSpec, command: str, session_id: str) -> str:
    """Insert resume flags into a render_exec_command-produced shell command string."""
    if spec.resume_style is None:
        return command

    quoted = f"'{session_id}'"
    resume_snippet = f" --resume {quoted}"

    if spec.resume_style == "subcommand":
        if _RESUME_ALREADY_CODEX.search(command):
            return command
        if len(spec.subcommand) >= 2:
            sub0, sub1 = spec.subcommand[0], spec.subcommand[1]
            pattern = re.compile(
                rf"(?<!\S){re.escape(sub0)}\s+{re.escape(sub1)}(?=\s)"
            )
            match = pattern.search(command)
            if match:
                replacement = f"{sub0} resume {quoted}"
                return command[: match.start()] + replacement + command[match.end() :]
        return command

    if spec.resume_style == "flag" and spec.input_mode is InputMode.STDIN_NDJSON:
        if _RESUME_ALREADY_CLAUDE_CURSOR.search(command):
            return command
        pipe_idx = command.rfind(" | ")
        if pipe_idx < 0:
            return command
        right = command[pipe_idx + 3 :]
        model_match = _MODEL_WITH_VALUE.search(right)
        if not model_match:
            return command
        insert_at = pipe_idx + 3 + model_match.end()
        return command[:insert_at] + resume_snippet + command[insert_at:]

    if spec.resume_style == "flag":
        if _RESUME_ALREADY_CLAUDE_CURSOR.search(command):
            return command
        positions: list[int] = []
        if spec.prompt_flag_token:
            prompt_re = re.compile(
                rf"(?<!\S){re.escape(spec.prompt_flag_token)}(?=[\s=]|$)"
            )
            match = prompt_re.search(command)
            if match:
                positions.append(match.end())
        model_match = _MODEL_WITH_VALUE.search(command)
        if model_match:
            positions.append(model_match.end())
        if positions:
            insert_at = max(positions)
            return command[:insert_at] + resume_snippet + command[insert_at:]
        if " < " in command:
            idx = command.rfind(" < ")
            return command[:idx] + resume_snippet + command[idx:]
        return command + resume_snippet

    return command


def build_llm_cmd(
    engine: str,
    model: str,
    prompt: str,
    *,
    permission: Permission = TEXT_ONLY,
    dangerously_skip_permissions: bool = False,
    resume_session_id: str | None = None,
    isolation: bool = False,
) -> list[str]:
    """Build the LLM CLI command list.

    Args:
        engine: Engine name
        model: Validated model ID
        prompt: prompt text. STDIN engines do not put it on argv (the caller passes it via stdin)
        permission: Capability-constraint value object (default: TEXT_ONLY)
        dangerously_skip_permissions: Add --dangerously-skip-permissions for the claude engine
        resume_session_id: Session ID to resume (supported engines only)
        isolation: When True, claude gets --disable-slash-commands; codex gets
            -c skills.include_instructions=false (#5541).
    Returns:
        Command list for subprocess

    Raises:
        ConfigError: permission.sandbox == "container" (only render_exec_command wraps
            commands in a container).
    """
    if permission.sandbox == "container":
        raise ConfigError(
            "sandbox='container' is not supported by build_llm_cmd; "
            "use render_exec_command",
            code="SANDBOX_CONTAINER_UNSUPPORTED",
            hint="use render_exec_command for sandbox='container', or set sandbox to 'off' or 'readonly'",
        )
    spec = ENGINE_SPECS.get(engine)
    cli = spec.cli if spec else engine
    if spec:
        pre_args = _capability_pre_subcommand_args(spec, permission)
        subcommand = list(spec.subcommand)
        if resume_session_id and spec.resume_style == "subcommand" and spec.subcommand:
            subcommand = [spec.subcommand[0], "resume", resume_session_id]
        cmd = [cli, *pre_args, *subcommand]
    else:
        cmd = [cli]

    if spec is None:
        cmd += ["--model", model, "-p", prompt]
    else:
        if spec.model_flag:
            cmd += [spec.model_flag, model]
        if (
            spec.input_mode is InputMode.STDIN
            and spec.prompt_flag is PromptFlag.FLAG_ONLY
            and spec.prompt_flag_token
        ):
            # STDIN engines never put the prompt body on argv (the caller passes it via
            # stdin; avoids Linux MAX_ARG_STRLEN). Same rule as render_exec_command.
            cmd += [spec.prompt_flag_token]
        elif spec.prompt_flag_token:
            cmd += [spec.prompt_flag_token, prompt]
        if resume_session_id and spec.resume_style == "flag":
            cmd += ["--resume", resume_session_id]

    if spec:
        cmd += _permission_flags(spec, permission, dangerously_skip_permissions)

    if isolation and spec:
        cmd += list(spec.isolation_args)

    return cmd


class EngineAdapter(Protocol):
    """Responsible for assembling exec records per engine."""

    @property
    def name(self) -> str:
        """Engine name ("claude", "cursor")."""
        ...

    def build_exec_record(
        self,
        *,
        uuid: str,
        order_path: str,
        result_path: str | None,
        model: str | None,
        depends: list[str],
        prompt: str | None = None,
        permission: Permission | None = None,
    ) -> dict:
        """Assemble one record (dict) to write to exec.jsonl.
        The command field does not include the tee pipe.
        """
        ...


class _GenericAdapter:
    """Generic adapter generated from ENGINE_SPECS. Unifies the 4 Adapter classes."""

    def __init__(self, spec: EngineSpec) -> None:
        self._spec = spec

    @property
    def name(self) -> str:
        return self._spec.name

    def build_exec_record(
        self,
        *,
        uuid: str,
        order_path: str,
        result_path: str | None,
        model: str | None,
        depends: list[str],
        prompt: str | None = None,
        permission: Permission | None = None,
    ) -> dict:
        annotations: dict = {}
        if _applies_danger_default(self._spec, permission):
            annotations[FULL_ACCESS_DEFAULT_ANNOTATION] = True
        return {
            "uuid": uuid,
            "engine": self._spec.name,
            "model": model if self._spec.model_flag else None,
            "command": render_exec_command(
                self._spec, order_path=order_path, prompt=prompt, model=model,
                permission=permission,
            ),
            "depends": depends,
            "result_path": result_path,
            "retry": 0,
            "annotations": annotations,
        }


class AdapterNotFoundError(GhdagError, ValueError):
    """Raised when an unregistered engine adapter is requested."""

    code = "ADAPTER_NOT_FOUND"
    exit_code = 3


def get_command_adapter(name: str) -> EngineAdapter:
    spec = ENGINE_SPECS.get(name)
    if spec is not None:
        return _GenericAdapter(spec)
    raise AdapterNotFoundError(f"Unknown engine: {name!r}. Available: {sorted(ENGINE_SPECS)}")
