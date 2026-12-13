"""Tests for WorkflowDispatcher rate-limit poll skipping (#3752)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from ghdag_workflow_conftest_helpers import _write_folder_workflow

from ghdag.core.exceptions import RateLimitError
from ghdag.core.models.workflow import (
    HandlerConfig,
    StepConfig,
    TriggerConfig,
    WorkflowConfig,
)
from ghdag.core.ports.forge import ForgePort
from ghdag.pipeline.order import TemplateOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.dispatcher import WorkflowDispatcher
from ghdag.workflow.loader import load_workflows

_FIXED_WALL_EPOCH = 1_700_000_000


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


def _make_dispatcher(tmp_path: Path) -> tuple[WorkflowDispatcher, MagicMock]:
    github_client = MagicMock(spec=ForgePort)
    github_client.list_all_issues.return_value = []
    github_client.get_last_rate_limit.return_value = None
    dispatcher = WorkflowDispatcher(
        workflows=[_make_workflow()],
        github_client=github_client,
        task_queue=MagicMock(spec=TaskQueue),
        queue_dir=str(tmp_path),
    )
    return dispatcher, github_client


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def test_poll_skipped_until_reset(tmp_path, caplog, monkeypatch):
    """Subsequent iterations do not call the API before reset_at."""
    monkeypatch.setattr(
        "ghdag.workflow.dispatcher.time.time", lambda: _FIXED_WALL_EPOCH,
    )
    dispatcher, github = _make_dispatcher(tmp_path)
    reset_at = _FIXED_WALL_EPOCH + 600
    poll_states: list[str] = []

    def list_then_rate_limit(state="open"):
        poll_states.append(state)
        if len(poll_states) == 1:
            raise RateLimitError("rate limited", status_code=403, reset_at=reset_at)
        return []

    github.list_all_issues.side_effect = list_then_rate_limit

    with caplog.at_level(logging.INFO, logger="ghdag.workflow.dispatcher"):
        dispatcher.run(max_iterations=3)

    assert len(poll_states) == 1
    skip_lines = [
        r for r in caplog.records if "rate limited: skip poll until" in r.getMessage()
    ]
    assert len(skip_lines) == 3


def test_poll_resumes_after_reset(tmp_path, monkeypatch):
    """The first iteration past reset_at polls normally and clears the state."""
    monkeypatch.setattr(
        "ghdag.workflow.dispatcher.time.time", lambda: _FIXED_WALL_EPOCH,
    )
    dispatcher, github = _make_dispatcher(tmp_path)
    dispatcher._rate_limited_until = _FIXED_WALL_EPOCH - 1

    poll_states: list[str] = []
    github.list_all_issues.side_effect = lambda state="open": poll_states.append(
        state
    ) or []

    dispatcher.run(max_iterations=1)

    assert poll_states == ["open"]
    assert dispatcher._rate_limited_until is None


def test_rate_limit_without_reset_does_not_skip(tmp_path):
    dispatcher, github = _make_dispatcher(tmp_path)
    poll_states: list[str] = []

    def always_rate_limited(state="open"):
        poll_states.append(state)
        raise RateLimitError("rate limited", status_code=403)

    github.list_all_issues.side_effect = always_rate_limited

    dispatcher.run(max_iterations=2)

    assert len(poll_states) == 2
    assert dispatcher._rate_limited_until is None


def _two_matches(dispatcher: WorkflowDispatcher) -> list[dict]:
    workflow = dispatcher._workflows[0]
    trigger = workflow.triggers[0]
    handler = workflow.handlers[trigger.handler]
    base = {
        "_workflow": workflow,
        "_handler": handler,
        "_trigger": trigger,
        "_trigger_rank": 0,
        "_github": dispatcher._githubs[0],
    }
    return [
        {**base, "_issue_data": {"number": 1}, "handler": trigger.handler},
        {**base, "_issue_data": {"number": 2}, "handler": trigger.handler},
    ]


def test_dispatch_rate_limit_sets_skip_and_stops_remaining_matches(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(
        "ghdag.workflow.dispatcher.time.time", lambda: _FIXED_WALL_EPOCH,
    )
    dispatcher, _github = _make_dispatcher(tmp_path)
    reset_at = _FIXED_WALL_EPOCH + 600
    matches = _two_matches(dispatcher)
    dispatch_attempts: list[int] = []
    dispatcher.poll_once = MagicMock(return_value=matches)  # type: ignore[method-assign]

    def dispatch_rate_limited(*_args, **_kwargs):
        dispatch_attempts.append(1)
        raise RateLimitError("rate limited", status_code=403, reset_at=reset_at)

    dispatcher.dispatch = dispatch_rate_limited  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="ghdag.workflow.dispatcher"):
        dispatcher.run(max_iterations=1)

    assert len(dispatch_attempts) == 1
    assert dispatcher._rate_limited_until == reset_at
    audit_path = tmp_path / "audit.jsonl"
    assert audit_path.exists()
    events = [
        json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()
    ]
    failed = [e for e in events if e.get("event_type") == "dispatcher_dispatch_failed"]
    assert len(failed) == 1
    assert failed[0]["exception_class"] == "RateLimitError"
    skip_lines = [
        r.getMessage() for r in caplog.records if "rate limited: skip poll until" in r.getMessage()
    ]
    assert len(skip_lines) == 1


def test_dispatch_rate_limit_without_reset_continues(tmp_path):
    dispatcher, _github = _make_dispatcher(tmp_path)
    matches = _two_matches(dispatcher)
    dispatch_attempts: list[int] = []
    dispatcher.poll_once = MagicMock(return_value=matches)  # type: ignore[method-assign]

    def dispatch_rate_limited(*_args, **_kwargs):
        dispatch_attempts.append(1)
        raise RateLimitError("rate limited", status_code=403)

    dispatcher.dispatch = dispatch_rate_limited  # type: ignore[method-assign]

    dispatcher.run(max_iterations=1)

    assert len(dispatch_attempts) == 2
    assert dispatcher._rate_limited_until is None


def _write_workflow_dir_fixture(wf_dir: Path, *, order_marker: str) -> str:
    """Write a minimal workflow; return resolved template_dir path."""
    yaml_content = """\
name: wf-dir
template_dir: templates
triggers:
  - label: "wf:ready"
    handler: run
handlers:
  run:
    steps:
      - template: step
        model: bash
        engine: shell
"""
    wf_sub = _write_folder_workflow(wf_dir, "wf", yaml_content)
    tdir = wf_sub / "templates"
    tdir.mkdir(parents=True)
    (tdir / "step.md").write_text(order_marker, encoding="utf-8")
    return str(tdir.resolve())


def _dispatch_loaded_workflow(tmp_path: Path, workflow) -> None:
    queue = tmp_path / "queue"
    queue.mkdir()
    template_root = Path(workflow.template_dir or tmp_path)
    task_queue = TaskQueue(
        state_dir=tmp_path / ".pipeline-state",
        exec_jsonl_path=queue / "exec.jsonl",
        order_builder=TemplateOrderBuilder(template_root),
        queue_dir=str(queue),
    )
    github = MagicMock(spec=ForgePort)
    dispatcher = WorkflowDispatcher(
        workflows=[workflow],
        github_client=github,
        task_queue=task_queue,
        queue_dir=str(queue),
    )
    issue = {
        "number": 42,
        "title": "t",
        "body": "",
        "labels": [{"name": "wf:ready"}],
        "url": "https://example/issues/42",
    }
    dispatcher.dispatch(
        issue,
        workflow,
        workflow.handlers["run"],
        trigger=workflow.triggers[0],
        trigger_rank=0,
    )


def test_dispatch_expands_workflow_dir_in_order(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9063 AC1."""
    expected_dir = _write_workflow_dir_fixture(
        tmp_path, order_marker="ORDER_DIR=${workflow_dir}\n",
    )
    workflow = load_workflows(tmp_path)[0]
    _dispatch_loaded_workflow(tmp_path, workflow)
    order_files = list((tmp_path / "queue").glob("*-shell-order-*.md"))
    assert len(order_files) == 1
    assert order_files[0].read_text(encoding="utf-8") == f"ORDER_DIR={expected_dir}\n"


def test_dispatch_records_workflow_dir_annotation(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9063 AC2."""
    expected_dir = _write_workflow_dir_fixture(
        tmp_path, order_marker="true\n",
    )
    workflow = load_workflows(tmp_path)[0]
    _dispatch_loaded_workflow(tmp_path, workflow)
    exec_path = tmp_path / "queue" / "exec.jsonl"
    lines = [json.loads(line) for line in exec_path.read_text().splitlines() if line.strip()]
    assert lines
    for record in lines:
        assert record["annotations"]["workflow_dir"] == expected_dir


def _write_workflow_without_template_dir(wf_dir: Path, *, marker: str) -> None:
    yaml_content = """\
name: cwd-wf
triggers:
  - label: "pipe:ready"
    handler: run
handlers:
  run:
    steps:
      - id: step1
        template: p1
        model: bash
        engine: shell
"""
    wf_sub = _write_folder_workflow(wf_dir, "wf", yaml_content)
    (wf_sub / "p1.md").write_text(marker)
