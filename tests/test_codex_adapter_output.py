"""Behavior tests for CodexAdapter parsing of codex JSONL output."""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.metrics import FailureClass
from ghdag.core.ports.output import EngineErrorKind
from ghdag.llm.adapters.codex import CodexAdapter


def _jsonl(*events: object) -> bytes:
    return "\n".join(json.dumps(e) for e in events).encode("utf-8")


def _agent_message(text: str) -> dict:
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


def _error(message: str) -> dict:
    return {"type": "error", "message": message}


@pytest.fixture
def adapter() -> CodexAdapter:
    return CodexAdapter()


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point CODEX_HOME and the codex isolation home at directories under tmp_path."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    monkeypatch.setitem(
        ENGINE_SPECS,
        "codex",
        dataclasses.replace(
            ENGINE_SPECS["codex"], isolation_home=("CODEX_HOME", str(tmp_path / "isolated"))
        ),
    )
    return tmp_path / "home"


def _write_rollout(home: Path, thread_id: str, content: str | bytes) -> Path:
    day_dir = home / "sessions" / "2026" / "09" / "10"
    day_dir.mkdir(parents=True, exist_ok=True)
    path = day_dir / f"rollout-2026-09-10T00-00-00-{thread_id}.jsonl"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _token_count(primary: dict | None = None, secondary: dict | None = None, **limits: object) -> dict:
    rate_limits: dict = dict(limits)
    if primary is not None:
        rate_limits["primary"] = primary
    if secondary is not None:
        rate_limits["secondary"] = secondary
    return {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": rate_limits}}


def _lines(*events: object) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


# --- result text ---


def test_result_text_joins_agent_messages_in_order_and_skips_noise(adapter):
    stdout = (
        b"not json at all\n\n"
        + _jsonl(
            {"type": "thread.started", "thread_id": "t"},
            _agent_message("first"),
            {"type": "item.completed", "item": {"type": "reasoning", "text": "hidden"}},
            {"type": "item.started", "item": {"type": "agent_message", "text": "pending"}},
            _agent_message("second"),
        )
    )
    assert adapter.extract_result_text(stdout, b"") == b"first\nsecond"


def test_result_text_empty_without_agent_messages(adapter):
    assert adapter.extract_result_text(_jsonl({"type": "turn.started"}), b"") == b""


def test_classify_failure_uses_last_agent_message_as_question(adapter):
    stdout = _jsonl(_agent_message("Working on it."), _agent_message("Should I proceed with the change?"))
    assert adapter.classify_failure(1, stdout, b"") is FailureClass.INTERACTIVE_PROMPT


def test_classify_failure_question_ignored_when_last_message_is_statement(adapter):
    stdout = _jsonl(_agent_message("Should I proceed with the change?"), _agent_message("Done."))
    assert adapter.classify_failure(1, stdout, b"") is not FailureClass.INTERACTIVE_PROMPT


# --- token usage ---


def test_token_usage_maps_usage_fields(adapter):
    usage = {
        "input_tokens": 1000,
        "cached_input_tokens": 300,
        "output_tokens": 50,
        "cache_write_input_tokens": 20,
    }
    result = adapter.extract_token_usage(_jsonl({"type": "turn.completed", "usage": usage}), b"")
    assert result is not None
    assert result.input_tokens == 700
    assert result.output_tokens == 50
    assert result.cache_read_tokens == 300
    assert result.cache_creation_tokens == 20
    assert result.token_count == 1000 + 50 + 20


def test_token_usage_net_input_floored_at_zero(adapter):
    usage = {"input_tokens": 10, "cached_input_tokens": 25, "output_tokens": 3}
    result = adapter.extract_token_usage(_jsonl({"type": "turn.completed", "usage": usage}), b"")
    assert result is not None
    assert result.input_tokens == 0


def test_token_usage_uses_first_turn_completed(adapter):
    stdout = _jsonl(
        {"type": "turn.completed", "usage": {"input_tokens": 11, "output_tokens": 2}},
        {"type": "turn.completed", "usage": {"input_tokens": 99, "output_tokens": 98}},
    )
    result = adapter.extract_token_usage(stdout, b"")
    assert result is not None
    assert (result.input_tokens, result.output_tokens) == (11, 2)


@pytest.mark.parametrize(
    "stdout",
    [
        _jsonl({"type": "turn.started"}, _agent_message("hi")),
        _jsonl({"type": "turn.completed", "usage": "many"}),
        _jsonl({"type": "turn.completed"}),
        b"",
    ],
    ids=["no-turn-completed", "non-dict-usage", "missing-usage", "empty"],
)
def test_token_usage_absent_returns_none(adapter, stdout):
    assert adapter.extract_token_usage(stdout, b"") is None


# --- session id ---


def test_session_id_prefers_thread_started_over_earlier_session_id(adapter):
    stdout = _jsonl({"session_id": "legacy"}, {"type": "thread.started", "thread_id": "thread-1"})
    assert adapter.extract_session_id(stdout, b"") == "thread-1"


def test_session_id_falls_back_to_first_non_empty_session_id(adapter):
    stdout = _jsonl({"session_id": ""}, {"session_id": "first"}, {"session_id": "second"})
    assert adapter.extract_session_id(stdout, b"") == "first"


def test_session_id_none_without_any_id(adapter):
    stdout = b"garbage\n" + _jsonl([1], {"type": "turn.started"})
    assert adapter.extract_session_id(stdout, b"") is None


# --- error classification ---


@pytest.mark.parametrize(
    ("message", "kind", "retryable"),
    [
        ("Your quota has been exhausted", EngineErrorKind.QUOTA_EXHAUSTED, False),
        ("You've hit your usage limit.", EngineErrorKind.QUOTA_EXHAUSTED, False),
        ("Authentication failed", EngineErrorKind.AUTH, False),
        ("401 Unauthorized", EngineErrorKind.AUTH, False),
        ("403 Forbidden", EngineErrorKind.AUTH, False),
        ("Rate limit reached", EngineErrorKind.RATE_LIMIT, True),
        ("The server is overloaded", EngineErrorKind.CAPACITY, True),
        ("Selected model is at capacity", EngineErrorKind.CAPACITY, True),
    ],
)
def test_extract_error_classifies_message(adapter, message, kind, retryable):
    err = adapter.extract_error(_jsonl(_error(message)), b"")
    assert err is not None
    assert err.kind is kind
    assert err.retryable is retryable
    assert err.message == message


@pytest.mark.parametrize(
    "event",
    [
        {"type": "turn.failed", "error": {"message": "nested boom"}},
        {"type": "error", "detail": "nested boom"},
        {"type": "error", "error": "nested boom"},
    ],
)
def test_extract_error_message_sources(adapter, event):
    err = adapter.extract_error(_jsonl(event), b"")
    assert err is not None
    assert err.message == "nested boom"


def test_extract_error_reports_first_error_event(adapter):
    stdout = _jsonl(_agent_message("fine"), _error("Rate limit reached"), _error("quota exhausted"))
    err = adapter.extract_error(stdout, b"")
    assert err is not None
    assert err.kind is EngineErrorKind.RATE_LIMIT


def test_extract_error_none_without_error_events(adapter):
    assert adapter.extract_error(_jsonl(_agent_message("ok"), {"type": "turn.completed"}), b"") is None


def test_quota_reset_iso_timestamp_with_offset_becomes_resume_at(adapter):
    message = "Quota exhausted, resets at 2026-09-10T02:13:00+09:00"
    err = adapter.extract_error(_jsonl(_error(message)), b"")
    assert err is not None
    assert err.resume_at == datetime(2026, 9, 9, 17, 13, tzinfo=timezone.utc)


def test_quota_reset_human_form_is_aware_local_time(adapter):
    message = "You've hit your usage limit. Please try again at Sep 10th, 2026 2:13 AM."
    err = adapter.extract_error(_jsonl(_error(message)), b"")
    assert err is not None
    assert err.resume_at is not None
    assert err.resume_at.tzinfo is not None
    assert err.resume_at.replace(tzinfo=None) == datetime(2026, 9, 10, 2, 13)


def test_quota_without_reset_time_resumes_later_than_now(adapter):
    before = datetime.now(timezone.utc)
    err = adapter.extract_error(_jsonl(_error("quota exhausted")), b"")
    assert err is not None
    assert err.resume_at is not None
    assert err.resume_at > before + timedelta(seconds=1)


def test_non_quota_errors_have_no_resume_at(adapter):
    err = adapter.extract_error(_jsonl(_error("Rate limit reached")), b"")
    assert err is not None
    assert err.resume_at is None


def test_classify_failure_capacity_error_is_engine_error(adapter):
    stdout = _jsonl(_error("Selected model is at capacity"))
    assert adapter.classify_failure(1, stdout, b"") is FailureClass.ENGINE_ERROR


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr"),
    [
        (137, b"", b""),
        (1, b"", b"process received SIGKILL"),
        (1, b"", b"failed to load models cache"),
    ],
)
def test_classify_failure_process_level_failures(adapter, returncode, stdout, stderr):
    assert adapter.classify_failure(returncode, stdout, stderr) is FailureClass.ENGINE_ERROR


def test_classify_failure_clean_success_is_none(adapter):
    assert adapter.classify_failure(0, _jsonl(_agent_message("All done.")), b"") is None


# --- quota windows ---


def _stdout_for(thread_id: str) -> bytes:
    return _jsonl({"type": "thread.started", "thread_id": thread_id})


def test_quota_windows_read_last_token_count_record(adapter, homes):
    thread_id = uuid.uuid4().hex
    older = 1_800_000_000
    newer = 1_800_086_400
    _write_rollout(
        homes,
        thread_id,
        _lines(
            _token_count(
                {"window_minutes": 300, "used_percent": 10, "resets_at": older},
                {"window_minutes": 10080, "used_percent": 20, "resets_at": older},
            ),
            {"type": "event_msg", "payload": {"type": "agent_message"}},
            _token_count(
                {"window_minutes": 300, "used_percent": 42.5, "resets_at": newer},
                {"window_minutes": 10080, "used_percent": 61, "resets_at": newer + 60},
            ),
        ),
    )
    primary, secondary = adapter.extract_quota_windows(_stdout_for(thread_id), b"")
    assert primary.window_minutes == 300
    assert primary.used_percent == 42.5
    assert primary.resets_at == datetime.fromtimestamp(newer, tz=timezone.utc)
    assert secondary.window_minutes == 10080
    assert secondary.used_percent == 61.0
    assert secondary.resets_at == datetime.fromtimestamp(newer + 60, tz=timezone.utc)


def test_quota_windows_found_in_isolation_home(adapter, homes, tmp_path):
    thread_id = uuid.uuid4().hex
    _write_rollout(
        tmp_path / "isolated",
        thread_id,
        _lines(_token_count({"window_minutes": 60, "used_percent": 5, "resets_at": 1_800_000_000})),
    )
    windows = adapter.extract_quota_windows(_stdout_for(thread_id), b"")
    assert [w.window_minutes for w in windows] == [60]


def test_quota_windows_skip_malformed_window_but_keep_valid_one(adapter, homes):
    thread_id = uuid.uuid4().hex
    _write_rollout(
        homes,
        thread_id,
        _lines(
            _token_count(
                {"window_minutes": 300, "used_percent": 1, "resets_at": "soon"},
                {"window_minutes": 10080, "used_percent": 2, "resets_at": 1_800_000_000},
            )
        ),
    )
    windows = adapter.extract_quota_windows(_stdout_for(thread_id), b"")
    assert [w.window_minutes for w in windows] == [10080]


def test_quota_windows_empty_without_thread_id(adapter, homes):
    _write_rollout(
        homes,
        uuid.uuid4().hex,
        _lines(_token_count({"window_minutes": 1, "used_percent": 1, "resets_at": 1})),
    )
    assert adapter.extract_quota_windows(_jsonl({"type": "turn.started"}), b"") == ()


def test_quota_windows_empty_without_sessions_directory(adapter, homes):
    assert adapter.extract_quota_windows(_stdout_for(uuid.uuid4().hex), b"") == ()


def test_quota_windows_empty_when_no_rollout_for_thread(adapter, homes):
    _write_rollout(
        homes,
        uuid.uuid4().hex,
        _lines(_token_count({"window_minutes": 1, "used_percent": 1, "resets_at": 1})),
    )
    assert adapter.extract_quota_windows(_stdout_for(uuid.uuid4().hex), b"") == ()


@pytest.mark.parametrize(
    "content",
    [
        "{not json\n[1, 2]\n\"text\"\n",
        _lines(_token_count({"window_minutes": "300", "used_percent": "x", "resets_at": "2026-09-10"})),
        _lines(_token_count(primary=None, secondary=None)),
        _lines({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": None}}),
        b"\xff\xfe\x00 not utf-8 \xc3\x28\n",
    ],
    ids=["invalid-json", "wrong-types", "no-windows", "null-rate-limits", "not-utf8"],
)
def test_quota_windows_broken_record_returns_empty(adapter, homes, content):
    thread_id = uuid.uuid4().hex
    _write_rollout(homes, thread_id, content)
    assert adapter.extract_quota_windows(_stdout_for(thread_id), b"") == ()
