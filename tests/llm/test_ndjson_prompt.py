"""Tests for ghdag.llm.ndjson_prompt — stream-json stdin NDJSON wrapping."""

from __future__ import annotations

import json

from ghdag.llm.ndjson_prompt import wrap_prompt


def test_wrap_prompt_roundtrip() -> None:
    """Refs sumipan/ghdag#8298 AC5."""
    text = 'a\n"b"\n\u3042'
    wrapped = wrap_prompt(text)
    assert wrapped.count("\n") == 1
    assert wrapped.endswith("\n")
    payload = json.loads(wrapped.strip())
    assert payload["event"] == "user"
    assert payload["message"]["content"] == text
