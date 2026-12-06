"""Shared token usage parsing utilities."""

from __future__ import annotations

from ghdag.core.models.metrics import TokenUsage


def parse_token_usage_json(stdout_json: dict) -> TokenUsage:
    """Build TokenUsage from a claude --output-format json response."""
    usage = stdout_json.get("usage") or {}
    input_tokens = usage.get("input_tokens") or 0
    output_tokens = usage.get("output_tokens") or 0
    total = input_tokens + output_tokens
    return TokenUsage(
        token_count=total if total > 0 else None,
        cost_usd=stdout_json.get("total_cost_usd"),
        cache_read_tokens=stdout_json.get("cache_read_input_tokens"),
        cache_creation_tokens=stdout_json.get("cache_creation_input_tokens"),
    )
