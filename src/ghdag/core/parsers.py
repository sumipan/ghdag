"""Shared token usage parsing utilities."""

from __future__ import annotations

from ghdag.core.models.metrics import TokenUsage


def _usage_int(usage: dict, key: str) -> int | None:
    value = usage.get(key)
    return value if isinstance(value, int) else None


def _usage_int_or_zero(usage: dict, key: str) -> int:
    value = _usage_int(usage, key)
    return value if value is not None else 0


def _top_level_int(data: dict, key: str) -> int | None:
    value = data.get(key)
    return value if isinstance(value, int) else None


def parse_token_usage_json(stdout_json: dict) -> TokenUsage:
    """Build TokenUsage from a claude --output-format json response."""
    usage = stdout_json.get("usage") or {}
    input_tokens = _usage_int(usage, "input_tokens")
    output_tokens = _usage_int(usage, "output_tokens")
    total = (
        _usage_int_or_zero(usage, "input_tokens")
        + _usage_int_or_zero(usage, "output_tokens")
        + _usage_int_or_zero(usage, "cache_read_input_tokens")
        + _usage_int_or_zero(usage, "cache_creation_input_tokens")
    )
    has_count = total > 0
    return TokenUsage(
        token_count=total if has_count else None,
        cost_usd=stdout_json.get("total_cost_usd"),
        cache_read_tokens=usage.get("cache_read_input_tokens"),
        cache_creation_tokens=usage.get("cache_creation_input_tokens"),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        num_turns=_top_level_int(stdout_json, "num_turns"),
        token_count_version=2 if has_count else None,
    )
