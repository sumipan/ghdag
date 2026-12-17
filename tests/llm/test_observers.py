"""Tests for post-call LLM observers (#9685)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.llm.observers import CallObservation, load_call_observers, notify_call_observers


@dataclass
class _StubResult:
    ok: bool = True


def test_load_rejects_unimportable_observer() -> None:
    """Refs #9685 AC-7."""
    with pytest.raises(ConfigError) as exc_info:
        load_call_observers(["no_such_module_xyz:fn"])
    assert exc_info.value.code == "CALL_OBSERVER_IMPORT_FAILED"


def _observer_raises(_event: CallObservation) -> None:
    raise RuntimeError("observer boom")


def _observer_records(event: CallObservation, sink: list[CallObservation]) -> None:
    sink.append(event)


def test_notify_continues_after_observer_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refs #9685 AC-5."""
    recorded: list[CallObservation] = []

    def recording(event: CallObservation) -> None:
        _observer_records(event, recorded)

    gate = MagicMock()
    event = CallObservation(
        engine="codex",
        model=None,
        result=_StubResult(),
        windows=(),
        quota_gate=gate,
    )
    with caplog.at_level(logging.WARNING, logger="ghdag.llm.observers"):
        notify_call_observers(
            (_observer_raises, recording),
            event,
            observer_names=("broken_mod:on_call", "good_mod:record"),
        )
    assert len(recorded) == 1
    warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("broken_mod:on_call" in message for message in warning_messages)
    assert any("observer_modules" in message for message in warning_messages)


def test_load_resolves_callable_from_cwd_module(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 — observer modules resolve from cwd like engine_modules."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "host_observer.py").write_text(
        "OBS = []\ndef capture(event):\n    OBS.append(event)\n",
        encoding="utf-8",
    )
    observers = load_call_observers(["host_observer:capture"])
    assert len(observers) == 1
    observers[0](SimpleNamespace(engine="codex"))
