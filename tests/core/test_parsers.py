"""Tests for ghdag.core.parsers."""

from __future__ import annotations

from ghdag.core.models.metrics import TokenUsage
from ghdag.core.parsers import parse_token_usage_json


def test_parse_token_usage_json_reads_usage_block() -> None:
    """Refs #10305 AC1 — cache, input/output breakdown, and num_turns from claude JSON."""
    payload = {
        "num_turns": 7,
        "usage": {
            "cache_read_input_tokens": 458116,
            "cache_creation_input_tokens": 65129,
            "input_tokens": 2,
            "output_tokens": 3643,
        },
        "total_cost_usd": 0.42,
    }
    usage = parse_token_usage_json(payload)
    assert usage == TokenUsage(
        token_count=3645,
        cost_usd=0.42,
        cache_read_tokens=458116,
        cache_creation_tokens=65129,
        input_tokens=2,
        output_tokens=3643,
        num_turns=7,
    )
