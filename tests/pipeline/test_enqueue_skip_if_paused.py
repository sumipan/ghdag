"""Enqueue skip_if_paused — Refs #10481."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ghdag.core.exceptions import EnginePausedError
from ghdag.core.models.workflow import StepConfig
from ghdag.io.audit import AuditContext
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.quota import QuotaGate

_TEST_AUDIT = AuditContext(source="test")
JST = timezone(timedelta(hours=9))


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 19, hour, minute, tzinfo=JST)


def _make_queue(tmp_path) -> TaskQueue:
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    return TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=tmp_path / "exec.jsonl",
        order_builder=InlineOrderBuilder(),
        queue_dir=str(queue_dir),
    )


def _quota_gate(tmp_path) -> QuotaGate:
    return QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=None)


def test_enqueue_raises_and_writes_nothing_when_engine_paused(tmp_path) -> None:
    """Refs #10481 AC1."""
    observed = datetime.now(JST)
    resume_at = observed + timedelta(hours=1)
    gate = _quota_gate(tmp_path)
    gate.report(
        engine="claude",
        status="paused",
        observed_at=observed,
        resume_at=resume_at,
        reason="budget",
        kind="budget",
    )
    api = _make_queue(tmp_path)
    steps = [
        StepConfig(
            id="only",
            template="echo",
            engine="claude",
            skip_if_paused=True,
        ),
    ]
    with pytest.raises(EnginePausedError) as exc_info:
        api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    err = exc_info.value
    assert err.code == "ENGINE_PAUSED"
    assert err.engines == ("claude",)
    assert err.reason == "budget: budget"
    assert err.resume_at == resume_at
    exec_jsonl = tmp_path / "exec.jsonl"
    assert not exec_jsonl.exists() or exec_jsonl.read_text(encoding="utf-8") == ""
    assert list((tmp_path / "queue").glob("*")) == []


def test_enqueue_without_skip_if_paused_still_queues_when_paused(tmp_path) -> None:
    """Refs #10481 AC2."""
    observed = datetime.now(JST)
    resume_at = observed + timedelta(hours=1)
    gate = _quota_gate(tmp_path)
    gate.report(
        engine="claude",
        status="paused",
        observed_at=observed,
        resume_at=resume_at,
        reason="budget",
        kind="budget",
    )
    api = _make_queue(tmp_path)
    steps = [StepConfig(id="only", template="echo", engine="claude")]
    lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    assert len(lines) == 1
    assert (tmp_path / "exec.jsonl").read_text(encoding="utf-8").count("\n") >= 1


def test_enqueue_route_raises_only_when_every_candidate_paused(tmp_path) -> None:
    """Refs #10481 AC3."""
    observed = datetime.now(JST)
    resume_at = observed + timedelta(hours=1)
    gate = _quota_gate(tmp_path)
    gate.report(
        engine="claude",
        status="paused",
        observed_at=observed,
        resume_at=resume_at,
        reason="budget",
        kind="budget",
    )
    api = _make_queue(tmp_path)
    steps = [
        StepConfig(
            id="routed",
            template="echo",
            engine="claude",
            route=[("claude", None), ("codex", None)],
            skip_if_paused=True,
        ),
    ]
    lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    assert len(lines) == 1

    gate.report(
        engine="codex",
        status="paused",
        observed_at=observed,
        resume_at=resume_at,
        reason="budget",
        kind="budget",
    )
    with pytest.raises(EnginePausedError) as exc_info:
        api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    assert exc_info.value.engines == ("claude", "codex")


@pytest.mark.parametrize(
    "prepare",
    [
        "expired_resume_at",
        "cleared",
    ],
    ids=["expired_resume_at", "cleared"],
)
def test_enqueue_skip_if_paused_queues_after_pause_ends(
    tmp_path,
    prepare: str,
) -> None:
    """Refs #10481 AC4."""
    observed = _dt(12, 0)
    gate = _quota_gate(tmp_path)
    if prepare == "expired_resume_at":
        gate.report(
            engine="claude",
            status="paused",
            observed_at=observed - timedelta(minutes=10),
            resume_at=observed - timedelta(minutes=1),
            reason="budget",
            kind="budget",
        )
    else:
        gate.report(
            engine="claude",
            status="paused",
            observed_at=observed,
            resume_at=observed + timedelta(hours=1),
            reason="budget",
            kind="budget",
        )
        gate.clear(engine="claude", observed_at=observed + timedelta(minutes=1))
    api = _make_queue(tmp_path)
    steps = [
        StepConfig(
            id="only",
            template="echo",
            engine="claude",
            skip_if_paused=True,
        ),
    ]
    lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    assert len(lines) == 1


def test_enqueue_writes_no_step_when_a_later_step_is_paused(tmp_path) -> None:
    """Refs #10481 AC5."""
    observed = datetime.now(JST)
    resume_at = observed + timedelta(hours=1)
    gate = _quota_gate(tmp_path)
    gate.report(
        engine="codex",
        status="paused",
        observed_at=observed,
        resume_at=resume_at,
        reason="budget",
        kind="budget",
    )
    api = _make_queue(tmp_path)
    steps = [
        StepConfig(id="a", template="echo", engine="claude", skip_if_paused=True),
        StepConfig(
            id="b",
            template="echo",
            engine="codex",
            skip_if_paused=True,
            depends=["a"],
        ),
    ]
    with pytest.raises(EnginePausedError) as exc_info:
        api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    assert exc_info.value.step_id == "b"
    exec_jsonl = tmp_path / "exec.jsonl"
    assert not exec_jsonl.exists() or exec_jsonl.read_text(encoding="utf-8") == ""
    assert list((tmp_path / "queue").glob("*")) == []
