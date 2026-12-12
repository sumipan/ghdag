"""Empty result text helpers — Refs sumipan/ghdag#9680."""

from __future__ import annotations

import pytest

from ghdag.core.result_text import empty_result_is_failure, is_empty_result_text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", True),
        ("\n", True),
        ("  \n\t", True),
        ("a", False),
        (" a \n", False),
    ],
)
def test_is_empty_result_text(text: str, expected: bool) -> None:
    """Refs sumipan/ghdag#9680 AC5."""
    assert is_empty_result_text(text) is expected


@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        (None, False),
        ("shell", False),
        ("claude", True),
        ("no-such-engine", True),
    ],
)
def test_empty_result_is_failure(engine: str | None, expected: bool) -> None:
    """Refs sumipan/ghdag#9680 AC6."""
    assert empty_result_is_failure(engine) is expected
