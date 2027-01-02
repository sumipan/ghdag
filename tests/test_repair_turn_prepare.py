"""prepare_repair_turn: cases where no repair turn starts; fallback_decision."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pytest

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.metrics import FailureClass
from ghdag.dag.completion import CompletionDecision, ContractErrorFact
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.repair_turn import (
    _replace_stdin_order,
    fallback_decision,
    prepare_repair_turn,
)
from ghdag.io.task_counts import TaskCounts, read_counts, write_counts
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

UUID = "11111111-2222-3333-4444-555555555555"
RESUMABLE = next(n for n, s in ENGINE_SPECS.items() if s.resume_style is not None)
NOT_RESUMABLE = next(n for n, s in ENGINE_SPECS.items() if s.resume_style is None)
FACT = ContractErrorFact(code="REPLY_BLOCK_INVALID", message="bad block")


def _setup(tmp_path: Path, max_turns: int = 2):
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        quota_state_path=tmp_path / "quota-gate.json",
        audit_path=tmp_path / "audit.jsonl",
        max_repair_turns=max_turns,
    )
    store = SessionStore(tmp_path / ".sessions")
    store.record(UUID, RESUMABLE, "sid")
    task = Task(uuid=UUID, command=f"cat < {tmp_path / 'order.md'}")
    return config, store, QuotaGate(config.quota_state_path), task


def _assert_untouched(tmp_path: Path, task: Task, command: str, result: Path) -> None:
    assert not list(tmp_path.rglob(f"*-order-{UUID}-repair*.md"))
    assert task.command == command
    assert "_command_without_resume" not in task.annotations
    assert result.exists()
    assert not list(tmp_path.glob("result.md.repair*"))


def _earlier_count(tmp_path: Path) -> None:
    write_counts(tmp_path, UUID, TaskCounts(repair_turns=1))


def _pause_report(gate: QuotaGate) -> None:
    now = datetime.now(timezone.utc)
    gate.report(
        engine=RESUMABLE,
        status="paused",
        observed_at=now,
        resume_at=now + timedelta(hours=1),
    )


def _drain(gate: QuotaGate) -> None:
    gate.drain(engine=RESUMABLE)


@pytest.mark.parametrize(
    "max_turns,engine,before",
    [
        (0, RESUMABLE, None),
        (1, RESUMABLE, _earlier_count),
        (2, NOT_RESUMABLE, None),
        (2, None, None),
    ],
    ids=["disabled", "limit-reached", "engine-cannot-resume", "no-engine"],
)
def test_no_turn_starts(
    tmp_path: Path,
    max_turns: int,
    engine: str | None,
    before: Callable[[Path], None] | None,
) -> None:
    config, store, gate, task = _setup(tmp_path, max_turns)
    if before is not None:
        before(tmp_path)
    command = task.command
    result = tmp_path / "result.md"
    result.write_text("reply", encoding="utf-8")
    before_turns = read_counts(tmp_path, UUID).repair_turns

    out = prepare_repair_turn(
        UUID, task, engine, FACT,
        result_path=str(result), config=config, session_store=store, quota_gate=gate,
    )

    assert out is None
    assert read_counts(tmp_path, UUID).repair_turns == before_turns
    _assert_untouched(tmp_path, task, command, result)


@pytest.mark.parametrize("pause", [_pause_report, _drain], ids=["report", "drain"])
def test_quota_gate_refusal_starts_no_turn(
    tmp_path: Path, pause: Callable[[QuotaGate], None]
) -> None:
    config, store, gate, task = _setup(tmp_path)
    _earlier_count(tmp_path)
    pause(gate)
    command = task.command
    result = tmp_path / "result.md"
    result.write_text("reply", encoding="utf-8")

    out = prepare_repair_turn(
        UUID, task, RESUMABLE, FACT,
        result_path=str(result), config=config, session_store=store, quota_gate=gate,
    )

    assert out is None
    assert read_counts(tmp_path, UUID).repair_turns == 1
    _assert_untouched(tmp_path, task, command, result)


def test_fallback_decision_returns_fallback_unchanged() -> None:
    plain = CompletionDecision(done="1")
    assert fallback_decision(UUID, CompletionDecision(fallback=plain)) is plain

    fanout = CompletionDecision(failure_class=FailureClass.FANOUT_PARSE_FAILED)
    wrapper = CompletionDecision(fallback=fanout, repair=FACT)
    assert fallback_decision(UUID, wrapper) is fanout


def test_replace_stdin_order_path_with_space(tmp_path: Path) -> None:
    import subprocess

    d = tmp_path / "my project"
    d.mkdir()
    (d / "order-repair1.md").write_text("fixed\n")
    old = f"cat < '{d / 'order.md'}' | tee r.md"
    out = _replace_stdin_order(old, str(d / "order-repair1.md"))
    assert "order-repair1.md" in out and out.endswith("| tee r.md")
    res = subprocess.run(["bash", "-c", out], capture_output=True, text=True, check=True, cwd=tmp_path)
    assert res.stdout.startswith("fixed")
    assert _replace_stdin_order("echo hi", "x.md") == "echo hi"
