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


def _redact(text: str):
    from ghdag.io.redact import redact_text

    init_redact_patterns(None)
    return redact_text(text)


def test_new_token_formats_are_redacted() -> None:
    cases = [
        ("sk-ant-" + "Ab1_" * 8, "anthropic_sk"),
        ("sk-proj-" + "Zy9-" * 8, "openai_project_sk"),
        ("gho_" + "A" * 36, "github_token"),
        ("ghs_" + "B" * 36, "github_token"),
        ("github_pat_" + "C" * 30, "github_pat"),
    ]
    for secret, name in cases:
        out = _redact(f"key={secret} end")
        assert f"[REDACTED:{name}]" in out.text
        assert secret[:12] not in out.text
        assert out.count == 1


_BODY = ["MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", "KcwggSjAgEAAoIBAQC7VJTUt9Us8cKj", "abcDEF012+/=="]
_KEY = "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(_BODY) + "\n-----END RSA PRIVATE KEY-----"


def test_private_key_whole_block() -> None:
    out = _redact(f"before\n{_KEY}\nafter")
    assert out.text == "before\n[REDACTED:private_key]\nafter"


def test_private_key_cut_block_keeps_following_text() -> None:
    cut = _KEY[:70]
    out = _redact(cut)
    assert out.text == "[REDACTED:private_key]"
    out = _redact("-----BEGIN RSA PRIVATE KEY-----\n" + _BODY[0] + "\nHello world")
    assert out.text == "[REDACTED:private_key]\nHello world"


def test_private_key_inside_json_stays_valid() -> None:
    import json

    for raw in (_KEY, _KEY[:70]):
        out = _redact(json.dumps({"text": raw}))
        loaded = json.loads(out.text)
        assert not any(line in loaded["text"] for line in _BODY)
        assert "[REDACTED:private_key]" in loaded["text"]


def test_existing_formats_and_ordinary_text() -> None:
    for secret in (
        "ghp_" + "a" * 36,
        "sk-" + "a" * 24,
        "AKIA" + "A" * 16,
        "AIza" + "a" * 35,
        "xoxb-1234-abcd",
        "x-access-token:abc123@",
    ):
        assert _redact(f"v {secret} v").count == 1
    for plain in ("task-ant-abcdefghijklmnopqrstuvwxyz", "A plain sentence."):
        out = _redact(plain)
        assert out.text == plain and out.count == 0
