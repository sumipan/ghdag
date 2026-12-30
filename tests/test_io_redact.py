"""Unit tests for byte redaction in ghdag.io.redact."""

from __future__ import annotations

from ghdag.io.redact import init_redact_patterns, redact_bytes

SECRET = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"


def test_redact_bytes_replaces_secret() -> None:
    init_redact_patterns(None)
    out = redact_bytes(f"token={SECRET}\n".encode())
    assert out == b"token=[REDACTED:ghp]\n"


def test_redact_bytes_no_match_returns_same_object() -> None:
    init_redact_patterns(None)
    data = b"nothing secret here\n"
    assert redact_bytes(data) is data


def test_redact_bytes_no_match_keeps_invalid_utf8() -> None:
    init_redact_patterns(None)
    data = b"bad \xff\xfe bytes\n"
    assert redact_bytes(data) is data


def test_redact_bytes_keeps_invalid_utf8_around_secret() -> None:
    init_redact_patterns(None)
    data = b"\xff " + SECRET.encode() + b" \xfe\n"
    assert redact_bytes(data) == b"\xff [REDACTED:ghp] \xfe\n"
