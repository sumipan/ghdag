"""ghdag.tool.schema — ToolDef dataclass definitions."""

from __future__ import annotations

from dataclasses import dataclass, field

from ghdag.core.exceptions import ConfigError

TOOL_EXIT_CODES: frozenset[str] = frozenset({
    "success",
    "failure",
    "retry",
    "skip",
})

_DEFAULT_EXIT_CODES: list[str] = ["success", "failure"]


@dataclass
class FallbackEntry:
    engine: str
    model: str


@dataclass
class ToolDef:
    name: str
    engine: str
    model: str
    fallback: list[FallbackEntry] = field(default_factory=list)
    exit_codes: list[str] = field(default_factory=lambda: list(_DEFAULT_EXIT_CODES))

    def __post_init__(self) -> None:
        if not self.name:
            raise ConfigError(
                "ToolDef.name must not be empty",
                code="TOOL_REGISTRY_INVALID",
                hint="set a non-empty tool name",
            )
        if not self.engine:
            raise ConfigError(
                "ToolDef.engine must not be empty",
                code="TOOL_REGISTRY_INVALID",
                hint="set the engine that runs this tool",
            )
        if not self.model:
            raise ConfigError(
                "ToolDef.model must not be empty",
                code="TOOL_REGISTRY_INVALID",
                hint="set the model for this tool",
            )
        if not self.exit_codes:
            raise ConfigError(
                "ToolDef.exit_codes must not be empty",
                code="TOOL_REGISTRY_INVALID",
                hint="list at least one exit code mapping",
            )
        invalid = [code for code in self.exit_codes if code not in TOOL_EXIT_CODES]
        if invalid:
            raise ConfigError(
                f"ToolDef has invalid exit_code(s): {invalid!r}; "
                f"must be subset of {sorted(TOOL_EXIT_CODES)}",
                code="TOOL_REGISTRY_INVALID",
                hint=f"use exit codes from {sorted(TOOL_EXIT_CODES)}",
            )
