"""Tests for ghdag.core.parsers."""

from __future__ import annotations

import json
from pathlib import Path

from ghdag.core.models.metrics import TokenUsage
from ghdag.core.parsers import parse_token_usage_json

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _token_breakdown_total(usage: TokenUsage) -> int:
    return (
        (usage.input_tokens or 0)
        + (usage.output_tokens or 0)
        + (usage.cache_read_tokens or 0)
        + (usage.cache_creation_tokens or 0)
    )


def test_parse_token_usage_json_includes_cache_in_token_count() -> None:
    """Refs #10346 AC1 — cache read/write are included in token_count (version 2)."""
    payload = json.loads((_FIXTURES / "claude_json_cache_usage.json").read_text())
    usage = parse_token_usage_json(payload)
    assert usage.token_count == _token_breakdown_total(usage)
    assert usage.token_count_version == 2
    assert usage.cost_usd == payload["total_cost_usd"]
    assert usage.num_turns is None


def test_parse_token_usage_json_without_usage_leaves_counts_unset() -> None:
    """Refs #10346 AC4 — missing usage yields no token_count or version."""
    usage = parse_token_usage_json({"result": "ok"})
    assert usage.token_count is None
    assert usage.token_count_version is None
