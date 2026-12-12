"""Pure helpers for empty task result text (internal to ghdag)."""

from __future__ import annotations

from ghdag.core.engine_spec import ENGINE_SPECS, InputMode


def is_empty_result_text(text: str) -> bool:
    """Return True when result body is empty after stripping whitespace."""
    return text.strip() == ""


def empty_result_is_failure(engine: str | None) -> bool:
    """Return True when an empty result should be treated as EMPTY_RESULT."""
    if engine is None:
        return False
    spec = ENGINE_SPECS.get(engine)
    if spec is not None and spec.input_mode is InputMode.ARGV:
        return False
    return True
