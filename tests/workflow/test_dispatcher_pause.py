"""Tests for WorkflowDispatcher pause-file behavior (Issue #2683)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from ghdag.core.models.workflow import (
    HandlerConfig,
    StepConfig,
    TriggerConfig,
    WorkflowConfig,
)
from ghdag.core.ports.forge import ForgePort
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.dispatcher import WorkflowDispatcher


def _make_workflow() -> WorkflowConfig:
    return WorkflowConfig(
        name="wf",
        triggers=[TriggerConfig(label="wf:ready", handler="h")],
        handlers={
            "h": HandlerConfig(
                steps=[StepConfig(template="t", model="claude-opus-4-6")],
            ),
        },
        polling_interval=0,
    )


def _make_dispatcher(tmp_path: Path, pause_file: Path | None = None) -> WorkflowDispatcher:
    github_client = MagicMock(spec=ForgePort)
    github_client.list_all_issues.return_value = []
    github_client.get_last_rate_limit.return_value = None
    github_client.get_rate_limit.return_value = None
    task_queue = MagicMock(spec=TaskQueue)
    return WorkflowDispatcher(
        workflows=[_make_workflow()],
        github_client=github_client,
        task_queue=task_queue,
        queue_dir=str(tmp_path),
        pause_file=pause_file,
    )


def _read_audit_events(tmp_path: Path) -> list[dict]:
    audit_path = tmp_path / "audit.jsonl"
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text().splitlines()]


def test_pause_file_skips_poll_once(tmp_path):
    """While the pause file exists, do not call poll_once / dispatch."""
    pause_file = tmp_path / "pause.txt"
    pause_file.write_text("quota exhausted", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path, pause_file=pause_file)
    poll_calls = 0
    dispatch_calls = 0

    def record_poll_once() -> list:
        nonlocal poll_calls
        poll_calls += 1
        return []

    def record_dispatch(*_args, **_kwargs) -> None:
        nonlocal dispatch_calls
        dispatch_calls += 1

    dispatcher.poll_once = record_poll_once  # type: ignore[method-assign]
    dispatcher.dispatch = record_dispatch  # type: ignore[method-assign]

    dispatcher.run(max_iterations=2)

    assert poll_calls == 0
    assert dispatch_calls == 0


def test_pause_and_resume_events_are_recorded_once(tmp_path):
    """pause / resume events are recorded once each, only on transition."""
    pause_file = tmp_path / "pause.txt"
    pause_file.write_text("quota exhausted", encoding="utf-8")
    dispatcher = _make_dispatcher(tmp_path, pause_file=pause_file)
    dispatcher.poll_once = MagicMock(return_value=[])  # type: ignore[method-assign]

    def _sleep_and_remove(_: float) -> None:
        if pause_file.exists():
            pause_file.unlink()

    with patch("ghdag.workflow.dispatcher.time.sleep", side_effect=_sleep_and_remove):
        dispatcher.run(max_iterations=3)

    events = _read_audit_events(tmp_path)
    pause_events = [ev for ev in events if ev.get("event_type") == "dispatcher_pause"]
    resume_events = [ev for ev in events if ev.get("event_type") == "dispatcher_resume"]
    assert len(pause_events) == 1
    assert len(resume_events) == 1
    assert pause_events[0]["reason"] == "quota exhausted"
    assert resume_events[0]["reason"] == "pause file removed"
