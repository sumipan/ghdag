"""Tests for ghdag.llm.adapters.agy_stream."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ghdag.core.models.metrics import FailureClass, TokenUsage
from ghdag.dag.task_launcher import _RESUME_ERROR_RE
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.agy_stream import agy_quota_windows

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


@pytest.fixture
def adapter():
    return get_output_adapter("agy")


def _read_fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def test_success_fixture(adapter) -> None:
    """Refs sumipan/ghdag#8298 AC6."""
    stdout = _read_fixture("agy_stream_success.jsonl")
    assert adapter.extract_result_text(stdout, b"") == b"PONG\n"
    usage = adapter.extract_token_usage(stdout, b"")
    assert usage == TokenUsage(token_count=16593, cache_read_tokens=0)
    assert adapter.extract_session_id(stdout, b"") == (
        "874a7f1b-4416-40da-9b64-cc6b5325cd58"
    )
    assert adapter.classify_failure(0, stdout, b"") is None


def test_denied_actions_is_rejected(adapter) -> None:
    """Refs sumipan/ghdag#8298 AC7."""
    stdout = _read_fixture("agy_stream_denied.jsonl")
    stderr = _read_fixture("agy_stream_denied.stderr")
    assert adapter.classify_failure(0, stdout, stderr) == FailureClass.REJECTED


def test_bad_model_fixture(adapter) -> None:
    """Refs sumipan/ghdag#8298 AC8."""
    stdout = _read_fixture("agy_stream_bad_model.jsonl")
    error = adapter.extract_error(stdout, b"")
    assert error is not None
    assert error.message.startswith("invalid model selection")
    assert adapter.classify_failure(1, stdout, b"") == (
        FailureClass.ENGINE_ENVIRONMENT_ERROR
    )


def test_usage_fixture_quota_windows(adapter) -> None:
    """Refs sumipan/ghdag#8298 AC9."""
    stdout = _read_fixture("agy_usage.json")
    windows = adapter.extract_quota_windows(stdout, b"")
    assert len(windows) == 1
    window = windows[0]
    assert window.window_minutes == 10080
    assert window.used_percent == pytest.approx(26.140958, abs=1e-4)
    assert window.resets_at == datetime(
        2026, 12, 6, 7, 43, 4, tzinfo=timezone.utc
    )


def test_resume_not_found_stderr_is_fallback_target() -> None:
    """Refs sumipan/ghdag#8339 AC10."""
    stderr = _read_fixture("agy_stream_resume_not_found.stderr")
    assert _RESUME_ERROR_RE.search(stderr.decode("utf-8"))


def test_quota_group_selection_by_model() -> None:
    """Refs sumipan/ghdag#8298 AC13."""
    payload = json.loads(_read_fixture("agy_usage.json"))
    gemini = agy_quota_windows(payload, "gemini-4-hydrogen-medium")
    assert len(gemini) == 1
    assert agy_quota_windows(payload, "claude-opus-4-6") == ()
    assert agy_quota_windows(payload, "no-such-model") == ()
