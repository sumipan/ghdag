"""Behavior tests for CursorStreamAdapter output parsing and error classification."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ghdag.config.language import get_language_pack
from ghdag.core.models.metrics import FailureClass
from ghdag.core.ports.output import EngineErrorKind
from ghdag.llm.adapters.cursor_stream import CursorStreamAdapter, parse_cursor_result_payload

FIXTURES = Path(__file__).parent / "fixtures" / "cli_output" / "cursor"
adapter = CursorStreamAdapter()


def read_fixture(name: str) -> tuple[bytes, bytes]:
    text = (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
    _header, rest = text.split("--- stdout ---\n", 1)
    out, err = rest.split("--- stderr ---\n", 1)
    return out.encode(), err.encode()


def jl(*objs: object) -> bytes:
    return "\n".join(o if isinstance(o, str) else json.dumps(o) for o in objs).encode()


def asst(text: str, **extra: object) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, **extra}


def delta(text: str) -> dict:
    return asst(text, timestamp_ms=1)


TOOL = {"type": "tool_call"}


@pytest.fixture
def default_language(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    get_language_pack.cache_clear()
    yield
    get_language_pack.cache_clear()


# --- result text ---


def test_turns_are_joined_with_blank_line_and_final_text_is_last_turn():
    out = jl(asst("one"), TOOL, asst("two"), {"type": "result", "result": "ignored"})
    assert adapter.extract_result_text(out, b"") == b"one\n\ntwo"
    assert adapter.extract_final_text(out, b"") == b"two"


def test_single_turn_has_no_final_text():
    out = jl(asst("only"), {"type": "result", "result": "x"})
    assert adapter.extract_final_text(out, b"") is None
    assert adapter.extract_final_text(b"", b"") is None


def test_last_complete_event_wins_over_deltas():
    out = jl(delta("a"), delta("b"), asst("full", model_call_id="m1"), delta("tail"))
    assert adapter.extract_result_text(out, b"") == b"full"


def test_deltas_are_joined_without_complete_event():
    out = jl(delta("he"), delta("llo"), TOOL, delta("x"), delta("y"))
    assert adapter.extract_result_text(out, b"") == b"hello\n\nxy"


def test_result_field_used_only_without_assistant_text():
    assert adapter.extract_result_text(jl({"type": "result", "result": "R"}), b"") == b"R"
    assert adapter.extract_result_text(jl({"type": "result"}), b"") == b""
    assert adapter.extract_result_text(jl({"type": "result", "result": {"a": 1}}), b"") == b'{"a": 1}'


def test_single_json_without_type_and_unparseable_stdout():
    assert adapter.extract_result_text(b'{"result": "R"}', b"") == b"R"
    assert adapter.extract_result_text(b'{"k": 1}', b"") == b'{"k": 1}'
    assert adapter.extract_result_text(b"plain text", b"") == b"plain text"
    assert adapter.extract_result_text(b"", b"") == b""


def test_success_fixture_yields_text_usage_and_session():
    out, err = read_fixture("success")
    assert adapter.extract_result_text(out, err)
    assert adapter.extract_session_id(out, err)
    assert adapter.extract_error(out, err) is None


# --- usage and session ---


def test_token_usage_sums_all_token_kinds():
    usage = {"inputTokens": 10, "outputTokens": 5, "cacheReadTokens": 3, "cacheWriteTokens": 2}
    got = adapter.extract_token_usage(jl({"type": "result", "usage": usage}), b"")
    assert got is not None
    assert got.token_count == 20
    assert (got.input_tokens, got.output_tokens) == (10, 5)
    assert (got.cache_read_tokens, got.cache_creation_tokens) == (3, 2)


@pytest.mark.parametrize(
    "result",
    [
        {"type": "result", "usage": {"inputTokens": 0, "outputTokens": 0}},
        {"type": "result", "usage": {"inputTokens": "9", "outputTokens": None}},
        {"type": "result", "usage": "nope"},
        {"type": "result"},
    ],
)
def test_token_usage_none_when_total_zero_or_missing(result):
    assert adapter.extract_token_usage(jl(result), b"") is None


def test_token_usage_none_for_unparseable_stdout():
    assert adapter.extract_token_usage(b"garbage", b"") is None


def test_session_id_prefers_session_id_over_chat_id_on_result():
    out = jl({"type": "result", "chat_id": "c", "session_id": "s"})
    assert adapter.extract_session_id(out, b"") == "s"
    assert adapter.extract_session_id(jl({"type": "result", "chat_id": "c"}), b"") == "c"


def test_session_id_scans_all_lines_when_result_has_none():
    out = jl({"chat_id": "c1"}, {"session_id": "s1"}, {"session_id": "s2"}, {"type": "result"})
    assert adapter.extract_session_id(out, b"") == "s1"
    out = jl({"chat_id": "c1"}, {"chat_id": "c2"}, {"type": "result"})
    assert adapter.extract_session_id(out, b"") == "c1"
    assert adapter.extract_session_id(jl({"type": "result"}), b"") is None


# --- errors ---


@pytest.mark.parametrize(
    ("message", "kind", "retryable"),
    [
        ("Quota exhausted for plan", EngineErrorKind.QUOTA_EXHAUSTED, False),
        ("Hit a rate limit", EngineErrorKind.RATE_LIMIT, True),
        ("model is overloaded", EngineErrorKind.CAPACITY, True),
        ("Unauthorized request", EngineErrorKind.AUTH, False),
        ("something odd", EngineErrorKind.UNKNOWN, False),
    ],
)
def test_result_line_error_message_is_classified(message, kind, retryable):
    err = adapter.extract_error(jl({"type": "result", "is_error": True, "result": message}), b"")
    assert err is not None
    assert (err.kind, err.retryable, err.message) == (kind, retryable, message)


def test_error_subtype_without_message_is_unknown_and_success_has_no_error():
    err = adapter.extract_error(jl({"type": "result", "subtype": "error"}), b"")
    assert err is not None and err.kind is EngineErrorKind.UNKNOWN
    assert adapter.extract_error(jl({"type": "result", "subtype": "success"}), b"") is None


def test_non_string_error_message_is_stringified():
    out = jl({"type": "result", "is_error": True, "result": ["rate limit"]})
    err = adapter.extract_error(out, b"")
    assert err is not None and "rate limit" in err.message


def test_stderr_resource_exhausted_is_retryable_rate_limit():
    err = adapter.extract_error(b"", b"noise\nRetriableError: [resource_exhausted] slow down\n")
    assert err is not None
    assert (err.kind, err.retryable) == (EngineErrorKind.RATE_LIMIT, True)


@pytest.mark.parametrize("line", ["RetriableError: [internal] boom", "RetriableError: boom"])
def test_stderr_other_or_missing_code_is_retryable_capacity(line):
    err = adapter.extract_error(b"", line.encode())
    assert err is not None
    assert (err.kind, err.retryable) == (EngineErrorKind.CAPACITY, True)


@pytest.mark.parametrize("code", ["unauthenticated", "permission_denied"])
def test_stderr_auth_codes_give_no_error(code):
    assert adapter.extract_error(b"", f"RetriableError: [{code}] no".encode()) is None


def test_stderr_empty_available_models_is_retryable_capacity():
    err = adapter.extract_error(b"", b"Cannot use this model: foo. Available models: \n")
    assert err is not None
    assert (err.kind, err.retryable) == (EngineErrorKind.CAPACITY, True)
    assert adapter.extract_error(b"", b"all good\n") is None


def test_unknown_model_fixture_with_models_listed_is_no_capacity_error():
    out, err = read_fixture("unknown_model")
    assert adapter.extract_error(out, err) is None


def test_classify_failure_question_result_is_interactive_prompt(default_language):
    out = jl({"type": "result", "result": "Which file do you mean?"})
    assert adapter.classify_failure(1, out, b"") is FailureClass.INTERACTIVE_PROMPT
    assert adapter.classify_failure(0, out, b"") is None


def test_classify_failure_capacity_is_engine_error(default_language):
    err = b"RetriableError: [unavailable] try later"
    assert adapter.classify_failure(1, b"", err) is FailureClass.ENGINE_ERROR
    assert adapter.classify_failure(0, b"", err) is None
    assert adapter.classify_failure(1, b"", b"RetriableError: [resource_exhausted]") is None


# --- mixed output ---


def test_non_json_and_non_object_lines_are_skipped():
    out = jl("starting...", "", "[1, 2]", "42", {"session_id": "s"}, asst("hi"),
             "oops {", {"type": "result", "result": "R", "session_id": "s"})
    assert parse_cursor_result_payload(out) == {"type": "result", "result": "R", "session_id": "s"}
    assert adapter.extract_result_text(out, b"") == b"hi"
    assert adapter.extract_session_id(out, b"") == "s"


def test_invalid_utf8_stdout_has_no_payload():
    assert parse_cursor_result_payload(b'{"type":"result"}\xff\xfe') is None
    assert parse_cursor_result_payload(b"") is None
    assert parse_cursor_result_payload(b"[1]") is None
