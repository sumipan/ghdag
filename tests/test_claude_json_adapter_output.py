"""Behavior tests for ClaudeJsonAdapter output parsing, quota windows and error classification."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.config.language import get_language_pack
from ghdag.core.exceptions import LLMParseError
from ghdag.core.models.metrics import FailureClass
from ghdag.core.ports.output import EngineErrorKind
from ghdag.llm.adapters.claude_json import (
    ClaudeJsonAdapter,
    extract_stream_result,
    parse_claude_result_payload,
)
from ghdag.llm.adapters.failure_classification import QUOTA_DEFAULT_PAUSE_SECONDS

FIXTURES = Path(__file__).parent / "fixtures" / "cli_output" / "claude"
adapter = ClaudeJsonAdapter()


def read_fixture(name: str) -> tuple[bytes, bytes]:
    text = (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
    _header, rest = text.split("--- stdout ---\n", 1)
    out, err = rest.split("--- stderr ---\n", 1)
    return out.encode(), err.encode()


def jl(*objs: object) -> bytes:
    return "\n".join(o if isinstance(o, str) else json.dumps(o) for o in objs).encode()


def err_result(**fields: object) -> bytes:
    return jl({"type": "result", "is_error": True, **fields})


def rate_event(windows: object) -> dict:
    return {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": windows}}


@pytest.fixture
def default_language(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    get_language_pack.cache_clear()
    yield
    get_language_pack.cache_clear()


# --- result ---


def test_last_result_line_wins_and_single_json_is_accepted():
    out = jl({"type": "result", "result": "first"}, {"type": "result", "result": "last"})
    assert parse_claude_result_payload(out)["result"] == "last"
    assert adapter.extract_result_text(out, b"") == b"first\n\nlast"
    assert extract_stream_result(out.decode()) == "first\n\nlast"
    assert adapter.extract_result_text(b'{"result": "R"}', b"") == b"R"


def test_non_string_result_is_json_encoded_and_unparseable_returns_raw():
    assert adapter.extract_result_text(jl({"type": "result", "result": [1, 2]}), b"") == b"[1, 2]"
    assert adapter.extract_result_text(b"not json", b"") == b"not json"
    assert adapter.extract_result_text(b"", b"") == b""


def test_usage_and_session_come_from_result_payload():
    out = jl(
        {"type": "system", "session_id": "ignored"},
        {"type": "result", "result": "x", "session_id": "sess",
         "usage": {"input_tokens": 7, "output_tokens": 3}},
    )
    assert adapter.extract_session_id(out, b"") == "sess"
    usage = adapter.extract_token_usage(out, b"")
    assert usage is not None and usage.token_count >= 10
    assert adapter.extract_session_id(jl({"type": "result"}), b"") is None
    assert adapter.extract_session_id(b"junk", b"") is None
    assert adapter.extract_token_usage(b"junk", b"") is None


def test_success_fixture_parses():
    out, err = read_fixture("success")
    assert adapter.extract_result_text(out, err)
    assert adapter.extract_session_id(out, err)
    assert adapter.extract_error(out, err) is None


def test_extract_stream_result_returns_last_result_or_raises():
    out = jl("noise", {"type": "result", "result": "a"}, {"type": "result", "result": {"k": 1}})
    assert extract_stream_result(out.decode()) == 'a\n\n{"k": 1}'
    with pytest.raises(LLMParseError):
        extract_stream_result("no result here")


def test_empty_texts_are_left_out_of_joined_text():
    out = jl({"type": "result", "result": "answer"}, {"type": "result", "result": ""})
    assert extract_stream_result(out.decode()) == "answer"
    assert adapter.extract_result_text(out, b"") == b"answer"
    assert adapter.extract_result_event_count(out, b"") == 2
    out = jl({"type": "result", "result": ""}, {"type": "result", "result": "  "}, {"type": "result"})
    assert extract_stream_result(out.decode()) == ""
    assert adapter.extract_result_text(out, b"") == b""


def test_result_event_count():
    one = {"type": "result", "result": "x"}
    assert adapter.extract_result_event_count(b"", b"") == 0
    assert adapter.extract_result_event_count(jl("noise", one), b"") == 1
    assert adapter.extract_result_event_count(jl(one, one), b"") == 2
    assert adapter.extract_result_event_count(b'{"result": "R"}', b"") == 0
    assert adapter.extract_result_event_count(b"\xff\xfe", b"") == 0


def test_usage_session_and_error_come_from_last_event():
    out = jl(
        {"type": "result", "result": "a", "session_id": "s1",
         "usage": {"input_tokens": 1, "output_tokens": 1}},
        {"type": "result", "result": "b", "session_id": "s2", "is_error": True,
         "usage": {"input_tokens": 70, "output_tokens": 30}},
    )
    assert parse_claude_result_payload(out)["session_id"] == "s2"
    assert adapter.extract_session_id(out, b"") == "s2"
    usage = adapter.extract_token_usage(out, b"")
    assert usage is not None and usage.token_count == 100
    error = adapter.extract_error(out, b"")
    assert error is not None and error.message == "b"


# --- errors ---


def test_error_message_source_order():
    cases = [
        ({"error": {"message": " nested "}, "error_x": 1, "message": "m", "result": "r"}, "nested"),
        ({"error": "plain", "message": "m"}, "plain"),
        ({"errors": ["first", "second"], "message": "m"}, "first"),
        ({"errors": [{"message": "from dict"}], "message": "m"}, "from dict"),
        ({"message": "m", "result": "r"}, "m"),
        ({"result": "r"}, "r"),
        ({"subtype": "error_max_turns"}, "error_max_turns"),
    ]
    for fields, expected in cases:
        err = adapter.extract_error(err_result(**fields), b"")
        assert err is not None and expected in err.message, fields
    err = adapter.extract_error(err_result(error={"message": " "}, errors=[3, {"x": 1}]), b"")
    assert err is not None and "unknown" in err.message


@pytest.mark.parametrize(
    ("message", "kind", "retryable"),
    [
        ("Rate limit reached", EngineErrorKind.RATE_LIMIT, True),
        ("API overloaded", EngineErrorKind.CAPACITY, True),
        ("Forbidden", EngineErrorKind.AUTH, False),
        ("weird", EngineErrorKind.UNKNOWN, False),
    ],
)
def test_error_message_is_classified(message, kind, retryable):
    err = adapter.extract_error(err_result(error={"message": message}), b"")
    assert err is not None
    assert (err.kind, err.retryable, err.resume_at) == (kind, retryable, None)


def test_quota_exhausted_uses_reset_time_with_timezone():
    msg = "Quota exhausted. Resets at 2030-01-02T03:04:05+00:00"
    err = adapter.extract_error(err_result(result=msg), b"")
    assert err is not None and err.kind is EngineErrorKind.QUOTA_EXHAUSTED and not err.retryable
    assert err.resume_at == datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "msg",
    ["Quota exhausted", "Quota exhausted, resets at 2030-01-02T03:04:05", "Quota exhausted resets at 99-99-99T99:99:99"],
)
def test_quota_exhausted_without_usable_reset_time_pauses_by_default(msg):
    before = datetime.now(timezone.utc)
    err = adapter.extract_error(err_result(result=msg), b"")
    assert err is not None
    assert err.resume_at is not None
    assert err.resume_at > before
    assert err.resume_at - before <= timedelta(seconds=QUOTA_DEFAULT_PAUSE_SECONDS + 60)


def test_non_error_result_and_unparseable_stdout_give_no_error():
    assert adapter.extract_error(jl({"type": "result", "result": "ok"}), b"") is None
    assert adapter.extract_error(b"junk", b"") is None
    assert adapter.extract_error(jl({"type": "result", "subtype": "error"}), b"") is not None


def test_classify_failure_capacity_and_question(default_language):
    capacity = err_result(error="server overloaded")
    assert adapter.classify_failure(1, capacity, b"") is FailureClass.ENGINE_ERROR
    assert adapter.classify_failure(0, capacity, b"") is None
    question = jl({"type": "result", "result": "Should I continue?"})
    assert adapter.classify_failure(1, question, b"") is FailureClass.INTERACTIVE_PROMPT
    assert adapter.classify_failure(1, err_result(error="weird"), b"") is None


# --- quota windows ---


def test_quota_windows_from_last_rate_limit_event():
    stale = rate_event({"five_hour": {"utilization": 0.9, "resetsAt": 1}})
    last = rate_event({
        "five_hour": {"utilization": 0.25, "resetsAt": 1_900_000_000},
        "seven_day": {"utilization": 1, "resetsAt": 1_900_100_000},
    })
    five, seven = adapter.extract_quota_windows(jl(stale, "junk", last, {"type": "result"}), b"")
    assert five.used_percent == pytest.approx(25.0)
    assert five.resets_at == datetime.fromtimestamp(1_900_000_000, tz=timezone.utc)
    assert five.resets_at.utcoffset() == timedelta(0)
    assert seven.used_percent == pytest.approx(100.0)
    assert seven.window_minutes > five.window_minutes


@pytest.mark.parametrize(
    "stdout",
    [
        b"",
        jl({"type": "result"}),
        jl({"type": "rate_limit_event", "rate_limit_info": "x"}),
        jl({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": []}}),
        jl(rate_event({"five_hour": "x"})),
        jl(rate_event({"five_hour": {"utilization": 1.5, "resetsAt": 1}})),
        jl(rate_event({"five_hour": {"utilization": -0.1, "resetsAt": 1}})),
        jl(rate_event({"five_hour": {"utilization": "0.5", "resetsAt": 1}})),
        jl(rate_event({"five_hour": {"utilization": 0.5, "resetsAt": "1"}})),
        jl(rate_event({"five_hour": {"utilization": 0.5, "resetsAt": 1.5}})),
        b"\xff\xfe",
    ],
)
def test_malformed_quota_windows_are_skipped(stdout):
    assert adapter.extract_quota_windows(stdout, b"") == ()


def test_one_invalid_window_does_not_hide_the_other():
    ev = rate_event({
        "five_hour": {"utilization": 7, "resetsAt": 1},
        "seven_day": {"utilization": 0.5, "resetsAt": 1_900_000_000},
    })
    windows = adapter.extract_quota_windows(jl(ev), b"")
    assert len(windows) == 1 and windows[0].used_percent == pytest.approx(50.0)


# --- mixed output ---


def test_non_json_lines_are_skipped_everywhere():
    out = jl("banner", "", "[1]", "7", {"type": "result", "result": "R", "session_id": "s"}, "trailer {")
    assert parse_claude_result_payload(out)["result"] == "R"
    assert adapter.extract_session_id(out, b"") == "s"
    ev = rate_event({"five_hour": {"utilization": 0.5, "resetsAt": 1_900_000_000}})
    assert len(adapter.extract_quota_windows(jl("junk", ev, "[2]"), b"")) == 1


def test_invalid_utf8_stdout_has_no_payload():
    assert parse_claude_result_payload(b'{"type":"result"}\xff') is None
    assert parse_claude_result_payload(b"") is None
    assert parse_claude_result_payload(b"[1]") is None
