"""Tests for CodexJsonlAdapter (--json JSONL → result / session_id / error).

Fixtures are slimmed from real `codex exec --json` captures (2026-09-09):
success / empty agent_message / auth failure (401 Unauthorized error events).
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.metrics import QuotaWindow
from ghdag.core.ports.output import EngineErrorKind
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.codex_jsonl import CodexJsonlAdapter

_FIXTURES = Path(__file__).parent / "fixtures"
_SUCCESS = (_FIXTURES / "codex_jsonl_success.jsonl").read_bytes()
_EMPTY = (_FIXTURES / "codex_jsonl_empty.jsonl").read_bytes()
_AUTH_FAIL = (_FIXTURES / "codex_jsonl_auth_fail.jsonl").read_bytes()


def _turn_completed_usage(stdout: bytes) -> dict[str, int]:
    for line in stdout.decode("utf-8").splitlines():
        obj = json.loads(line)
        if obj.get("type") == "turn.completed":
            raw = obj["usage"]
            assert isinstance(raw, dict)
            return raw
    raise AssertionError("turn.completed with usage not found in fixture")


class TestCodexJsonlAdapterExtraction:
    def test_extract_token_usage_aligns_input_and_counts_cache(self):
        """Refs #10346 AC3 — input excludes cached; token_count uses raw usage fields."""
        raw_usage = _turn_completed_usage(_SUCCESS)
        adapter = CodexJsonlAdapter()
        usage = adapter.extract_token_usage(_SUCCESS, b"")
        assert usage is not None
        assert usage.token_count_version == 2
        assert usage.input_tokens == (
            raw_usage["input_tokens"] - raw_usage["cached_input_tokens"]
        )
        assert usage.output_tokens == raw_usage["output_tokens"]
        assert usage.token_count == (
            raw_usage["input_tokens"]
            + raw_usage["output_tokens"]
            + raw_usage["cache_write_input_tokens"]
        )

    def test_extract_token_usage_without_usage_dict_returns_none(self):
        """Refs #10346 AC4."""
        adapter = CodexJsonlAdapter()
        assert adapter.extract_token_usage(b'{"type":"turn.completed"}\n', b"") is None

    def test_extract_result_text_from_success(self):
        adapter = CodexJsonlAdapter()
        assert adapter.extract_result_text(_SUCCESS, b"") == b"pong"

    def test_extract_result_text_empty_message(self):
        adapter = CodexJsonlAdapter()
        assert adapter.extract_result_text(_EMPTY, b"") == b""

    def test_extract_error_from_auth_fail(self):
        adapter = CodexJsonlAdapter()
        err = adapter.extract_error(_AUTH_FAIL, b"")
        assert err is not None
        assert err.kind == EngineErrorKind.AUTH
        assert "401" in err.message or "Unauthorized" in err.message or "auth" in err.message.lower()

    def test_is_terminal_result_event(self):
        adapter = CodexJsonlAdapter()
        assert adapter.is_terminal_result_event(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "pong"},
            }
        )
        assert not adapter.is_terminal_result_event({"type": "turn.started"})
        assert not adapter.is_terminal_result_event(
            {"type": "item.completed", "item": {"type": "command_execution"}}
        )

    def test_get_output_adapter_returns_codex_jsonl(self):
        adapter = get_output_adapter("codex")
        assert isinstance(adapter, CodexJsonlAdapter)


_THREAD_ID = "01a085df-dac8-7060-8452-030f649c1b94"
_PRIMARY_RESET = 1765503600
_SECONDARY_RESET = 1766103600


def _install_rollout(tmp_path: Path, *, home: Path, thread_id: str = _THREAD_ID) -> None:
    day_dir = home / "sessions" / "2026" / "12" / "12"
    day_dir.mkdir(parents=True)
    target = day_dir / f"rollout-2026-12-12T00-00-00-{thread_id}.jsonl"
    shutil.copy(_FIXTURES / "codex_rollout_rate_limits.jsonl", target)


def test_extract_quota_windows_from_session_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 AC-8."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _install_rollout(tmp_path, home=tmp_path)
    adapter = CodexJsonlAdapter()
    windows = adapter.extract_quota_windows(_SUCCESS, b"")
    assert windows == (
        QuotaWindow(
            300,
            85.0,
            datetime.fromtimestamp(_PRIMARY_RESET, tz=timezone.utc),
        ),
        QuotaWindow(
            10080,
            13.0,
            datetime.fromtimestamp(_SECONDARY_RESET, tz=timezone.utc),
        ),
    )


def test_extract_quota_windows_from_isolation_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 AC-9."""
    isolated = tmp_path / "isolated"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty_home"))
    codex = dataclasses.replace(
        ENGINE_SPECS["codex"],
        isolation_home=("CODEX_HOME", str(isolated)),
    )
    monkeypatch.setitem(ENGINE_SPECS, "codex", codex)
    _install_rollout(tmp_path, home=isolated)
    adapter = CodexJsonlAdapter()
    windows = adapter.extract_quota_windows(_SUCCESS, b"")
    assert windows == (
        QuotaWindow(
            300,
            85.0,
            datetime.fromtimestamp(_PRIMARY_RESET, tz=timezone.utc),
        ),
        QuotaWindow(
            10080,
            13.0,
            datetime.fromtimestamp(_SECONDARY_RESET, tz=timezone.utc),
        ),
    )


def test_extract_quota_windows_empty_without_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 AC-10."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    adapter = CodexJsonlAdapter()
    assert adapter.extract_quota_windows(b"not json\n", b"") == ()
    assert adapter.extract_quota_windows(_EMPTY, b"") == ()


def _isolate_codex_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    codex = dataclasses.replace(
        ENGINE_SPECS["codex"],
        isolation_home=("CODEX_HOME", str(tmp_path / "isolated")),
    )
    monkeypatch.setitem(ENGINE_SPECS, "codex", codex)


def test_extract_quota_windows_empty_when_thread_has_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 AC-10."""
    _isolate_codex_homes(tmp_path, monkeypatch)
    _install_rollout(tmp_path, home=tmp_path / "home", thread_id="other-thread")
    adapter = CodexJsonlAdapter()
    assert adapter.extract_quota_windows(_SUCCESS, b"") == ()


def test_extract_quota_windows_empty_when_sessions_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 — unreadable session dirs are skipped, not raised."""
    _isolate_codex_homes(tmp_path, monkeypatch)
    _install_rollout(tmp_path, home=tmp_path / "home")

    def _deny(self: Path):
        raise PermissionError(str(self))

    monkeypatch.setattr(Path, "iterdir", _deny)
    adapter = CodexJsonlAdapter()
    assert adapter.extract_quota_windows(_SUCCESS, b"") == ()
