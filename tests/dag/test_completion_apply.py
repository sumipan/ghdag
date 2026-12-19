"""Tests for completion decision application (#8985)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from ghdag_dag_conftest_helpers import MemoryHooks

from ghdag.core.models.metrics import FailureClass, TaskMetrics, TokenUsage
from ghdag.core.vocabulary import (
    DONE_CANCELLED,
    DONE_EMPTY_RESULT,
    DONE_ENGINE_ENV_ERROR,
    DONE_ENGINE_ERROR,
    DONE_REJECTED_FINAL,
    DONE_TIMEOUT,
    PIPELINE_REPLY_BLOCK_FAILED,
    PIPELINE_WAIT_QUOTA,
    PIPELINE_WAIT_SLOT,
)
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.completion import (
    CircuitAction,
    CompletionDecision,
    CompletionFacts,
    EngineErrorFact,
    FanoutFact,
    FanoutState,
    HookDecision,
    HookKind,
    WaitQuotaFact,
    WaitSlotFact,
    decide_completion,
)
from ghdag.dag.completion_apply import (
    CompletionApplyServices,
    apply_completion,
    call_task_failure,
    extract_completion_usage,
)
from ghdag.dag.completion_facts import ExitContext
from ghdag.dag.engine_quarantine import EngineQuarantine
from ghdag.dag.fanout import FanoutError
from ghdag.dag.hooks import DagHooks
from ghdag.dag.launch_gates import QuotaWaitingGate
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.redo_manager import RedoManager
from ghdag.io import redo_state
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate


def _base_facts(**overrides) -> CompletionFacts:
    base = CompletionFacts(
        returncode=0,
        cancelled=False,
        timed_out=False,
        retry=0,
        engine="cursor",
        stderr_text="",
    )
    return replace(base, **overrides)


def _exit_ctx(
    tmp_path: Path,
    task: Task,
    *,
    engine: str | None = "cursor",
    returncode: int = 0,
    stderr_text: str = "",
) -> ExitContext:
    return ExitContext(
        was_cancelled=False,
        was_timeout=False,
        finished_at=1_700_000_001.0,
        returncode=returncode,
        stderr_text=stderr_text,
        stdout_data=b"",
        stderr_bytes=stderr_text.encode("utf-8"),
        task=task,
        engine=engine,
        model=None,
        started_at=1_700_000_000.0,
    )


def _make_services(
    tmp_path: Path,
    *,
    hooks: DagHooks | None = None,
    fanout_manager: MagicMock | None = None,
    promote_fn=None,
    circuit_breaker: CircuitBreakerPolicy | None = None,
) -> CompletionApplyServices:
    jobs = tmp_path / "jobs"
    done = jobs / "done"
    done.mkdir(parents=True, exist_ok=True)
    config = DagConfig(
        exec_jsonl_path=jobs / "exec.jsonl",
        exec_done_dir=done,
        max_repair_turns=1,
    )
    gate = QuotaGate(jobs / "quota-gate.json", audit_path=jobs / "audit.jsonl")
    holder = [gate]
    quota_waiting = QuotaWaitingGate(jobs, holder)
    hooks = hooks or MagicMock(spec=DagHooks)
    fanout_manager = fanout_manager or MagicMock()
    circuit_breaker = circuit_breaker or CircuitBreakerPolicy(float("inf"), 2**31)
    return CompletionApplyServices(
        config=config,
        hooks=hooks,
        quota_gate=gate,
        quota_waiting=quota_waiting,
        engine_quarantine=EngineQuarantine(),
        circuit_breaker=circuit_breaker,
        fanout_manager=fanout_manager,
        session_store=SessionStore(jobs / ".sessions"),
        promote_fn=promote_fn or (lambda _: None),
        redo=RedoManager(config, jobs / "audit.jsonl"),
    )


def _claude_result_stdout_line(**extra: object) -> bytes:
    payload = {
        "type": "result",
        "session_id": "sess-1",
        "num_turns": 7,
        "usage": {
            "cache_read_input_tokens": 458116,
            "cache_creation_input_tokens": 65129,
            "input_tokens": 2,
            "output_tokens": 3643,
        },
    }
    payload.update(extra)
    return (json.dumps(payload) + "\n").encode("utf-8")


def test_completion_success_metrics_carry_token_count_version(tmp_path: Path) -> None:
    """Refs #10348 AC1."""
    captured: list[TaskMetrics] = []
    hooks = MagicMock(spec=DagHooks)
    hooks.on_task_success.side_effect = (
        lambda _uuid, _task, metrics: captured.append(metrics)
    )
    services = _make_services(tmp_path, hooks=hooks)
    result = tmp_path / "jobs" / "result.md"
    result.write_text("ok\n", encoding="utf-8")
    task = Task(uuid="u-ver", command="true", result_path=str(result))
    exit_ctx = _exit_ctx(tmp_path, task, engine="claude")
    decision = CompletionDecision(
        done=0,
        metrics_status="success",
        hook=HookDecision(kind=HookKind.SUCCESS),
    )
    apply_completion(
        services,
        "u-ver",
        exit_ctx,
        _base_facts(engine="claude"),
        decision,
        effective_result_path=str(result),
        usage=TokenUsage(token_count=10, token_count_version=2),
    )
    assert len(captured) == 1
    assert captured[0].token_count == 10
    assert captured[0].token_count_version == 2


def test_apply_completion_records_claude_usage_breakdown(tmp_path: Path) -> None:
    """Refs #10305 AC2 — success TaskMetrics carries claude usage and session."""
    captured: list[TaskMetrics] = []
    hooks = MagicMock(spec=DagHooks)
    hooks.on_task_success.side_effect = (
        lambda _uuid, _task, metrics: captured.append(metrics)
    )
    services = _make_services(tmp_path, hooks=hooks)
    result = tmp_path / "jobs" / "result.md"
    result.write_text("ok\n", encoding="utf-8")
    task = Task(uuid="u-usage", command="claude -p x", engine="claude", result_path=str(result))
    exit_ctx = replace(
        _exit_ctx(tmp_path, task, engine="claude"),
        stdout_data=_claude_result_stdout_line(),
    )
    decision = CompletionDecision(
        done=0,
        metrics_status="success",
        hook=HookDecision(kind=HookKind.SUCCESS),
    )
    apply_completion(
        services,
        "u-usage",
        exit_ctx,
        _base_facts(engine="claude"),
        decision,
        effective_result_path=str(result),
        usage=extract_completion_usage(exit_ctx),
    )
    assert len(captured) == 1
    metrics = captured[0]
    assert metrics.cache_read_tokens == 458116
    assert metrics.cache_creation_tokens == 65129
    assert metrics.input_tokens == 2
    assert metrics.output_tokens == 3643
    assert metrics.num_turns == 7
    assert metrics.session_id == "sess-1"


def test_apply_completion_without_usage_leaves_new_fields_empty(tmp_path: Path) -> None:
    """Refs #10305 AC3 — non-LLM tasks record empty usage breakdown."""
    captured: list[TaskMetrics] = []
    hooks = MagicMock(spec=DagHooks)
    hooks.on_task_success.side_effect = (
        lambda _uuid, _task, metrics: captured.append(metrics)
    )
    services = _make_services(tmp_path, hooks=hooks)
    result = tmp_path / "jobs" / "result.md"
    result.write_text("ok\n", encoding="utf-8")
    task = Task(uuid="u-shell", command="true", result_path=str(result))
    exit_ctx = _exit_ctx(tmp_path, task, engine=None)
    decision = CompletionDecision(
        done=0,
        metrics_status="success",
        hook=HookDecision(kind=HookKind.SUCCESS),
    )
    apply_completion(
        services,
        "u-shell",
        exit_ctx,
        _base_facts(engine=None),
        decision,
        effective_result_path=str(result),
        usage=extract_completion_usage(exit_ctx),
    )
    assert hooks.on_task_success.called
    metrics = captured[0]
    assert metrics.input_tokens is None
    assert metrics.output_tokens is None
    assert metrics.num_turns is None
    assert metrics.session_id is None


def test_apply_completion_success_preserves_effect_order(tmp_path: Path) -> None:
    """Refs #8985 AC1 — success hook, circuit reset, then promotion."""
    order: list[str] = []
    hooks = MagicMock(spec=DagHooks)
    hooks.on_task_success.side_effect = lambda *a, **k: order.append("success")
    original_reset = CircuitBreakerPolicy.reset

    def track_reset(self: CircuitBreakerPolicy) -> None:
        order.append("circuit_reset")
        original_reset(self)

    services = _make_services(
        tmp_path,
        hooks=hooks,
        promote_fn=lambda _path: order.append("promote"),
    )
    result = tmp_path / "jobs" / "result.md"
    result.write_text("ok\n", encoding="utf-8")
    task = Task(uuid="u1", command="true", result_path=str(result))
    exit_ctx = _exit_ctx(tmp_path, task)
    decision = CompletionDecision(
        done=0,
        metrics_status="success",
        hook=HookDecision(kind=HookKind.SUCCESS),
        circuit=CircuitAction.RESET,
        promote=True,
    )

    with patch.object(CircuitBreakerPolicy, "reset", track_reset):
        apply_completion(
            services,
            "u1",
            exit_ctx,
            _base_facts(),
            decision,
            effective_result_path=str(result),
            usage=None,
        )

    assert (tmp_path / "jobs" / "done" / "u1").read_text(encoding="utf-8") == "0"
    assert result.exists()
    assert order == ["success", "circuit_reset", "promote"]


class _FailureMatrixHooks(MemoryHooks):
    def __init__(self) -> None:
        super().__init__()
        self.cancelled: list[tuple] = []

    def on_task_cancelled(self, uuid, task) -> None:
        self.cancelled.append((uuid, task))


@pytest.mark.parametrize(
    ("facts", "max_retry", "task_timeout", "expect_done", "expect_hook"),
    [
        (
            _base_facts(
                engine_error=EngineErrorFact(
                    kind="RATE_LIMIT",
                    message="slow down",
                    retryable=True,
                ),
                returncode=1,
            ),
            2,
            60.0,
            DONE_ENGINE_ERROR,
            HookKind.FAILURE,
        ),
        (
            _base_facts(timed_out=True, returncode=-9),
            2,
            30.0,
            DONE_TIMEOUT,
            HookKind.FAILURE,
        ),
        (
            _base_facts(cancelled=True, returncode=-15),
            2,
            60.0,
            DONE_CANCELLED,
            HookKind.CANCELLED,
        ),
        (
            _base_facts(rejected=True, retry=0),
            2,
            60.0,
            DONE_REJECTED_FINAL,
            HookKind.REJECTED,
        ),
        (
            _base_facts(result_empty=True),
            2,
            60.0,
            DONE_EMPTY_RESULT,
            HookKind.EMPTY_RESULT,
        ),
        (
            _base_facts(
                pipeline_status=PIPELINE_REPLY_BLOCK_FAILED,
                reply_block_error=None,
            ),
            2,
            60.0,
            f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}",
            HookKind.FAILURE,
        ),
        (
            _base_facts(
                returncode=1,
                failure_class=FailureClass.ENGINE_ENVIRONMENT_ERROR,
                stderr_text="missing binary",
            ),
            2,
            60.0,
            DONE_ENGINE_ENV_ERROR,
            HookKind.FAILURE,
        ),
    ],
)
def test_apply_completion_failure_matrix(
    tmp_path: Path,
    facts: CompletionFacts,
    max_retry: int,
    task_timeout: float,
    expect_done: str | int,
    expect_hook: HookKind,
) -> None:
    """Refs #8985 AC2."""
    hooks = _FailureMatrixHooks()
    services = _make_services(tmp_path, hooks=hooks)
    result = tmp_path / "jobs" / "result.md"
    result.write_text("body\n", encoding="utf-8")
    task = Task(uuid="u-fail", command="true", result_path=str(result))
    exit_ctx = _exit_ctx(tmp_path, task, returncode=facts.returncode, stderr_text="diag")
    decision = decide_completion(facts, max_retry=max_retry, task_timeout=task_timeout)

    apply_completion(
        services,
        "u-fail",
        exit_ctx,
        facts,
        decision,
        effective_result_path=str(result),
        usage=None,
    )

    assert (tmp_path / "jobs" / "done" / "u-fail").read_text(encoding="utf-8") == str(
        expect_done
    )
    assert result.exists()
    if expect_hook == HookKind.FAILURE:
        assert len(hooks.failures) == 1
        _uuid, _task, _rc, _msg, metrics = hooks.failures[0]
        assert metrics.status == "failure"
    elif expect_hook == HookKind.CANCELLED:
        assert len(hooks.cancelled) == 1
    elif expect_hook == HookKind.REJECTED:
        assert len(hooks.rejected_events) == 1
    elif expect_hook == HookKind.EMPTY_RESULT:
        assert len(hooks.empty_results) == 1


def test_apply_completion_wait_slot_keeps_quota_status_and_records_waiting(
    tmp_path: Path,
) -> None:
    """Refs #10036 AC1."""
    services = _make_services(tmp_path)
    services.quota_gate.report(
        engine="codex",
        status="available",
        observed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    result = tmp_path / "jobs" / "slot-result.md"
    result.write_text("slot\n", encoding="utf-8")
    task = Task(uuid="ws", command="true", result_path=str(result))
    exit_ctx = _exit_ctx(tmp_path, task)
    facts = _base_facts(
        pipeline_status=PIPELINE_WAIT_SLOT,
        wait_slot=WaitSlotFact(engines=("codex",), reason="engine_limit"),
    )
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)
    apply_completion(
        services,
        "ws",
        exit_ctx,
        facts,
        decision,
        effective_result_path=str(result),
        usage=None,
    )
    assert not (tmp_path / "jobs" / "done" / "ws").exists()
    assert not result.exists()
    snap = services.quota_gate.snapshot()
    codex = snap.engines.get("codex")
    assert codex is None or codex.status != "paused"
    waiting_path = tmp_path / "jobs" / "quota-waiting" / "ws.json"
    assert waiting_path.exists()
    payload = json.loads(waiting_path.read_text(encoding="utf-8"))
    assert payload["wait_kind"] == "slot"
    audit_lines = (tmp_path / "jobs" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in audit_lines if line.strip()]
    waiting_events = [r for r in records if r.get("event_type") == "task_waiting"]
    assert len(waiting_events) == 1
    assert waiting_events[0]["wait_kind"] == "slot"
    assert waiting_events[0]["reason"] == "engine_limit"


def test_waiting_reply_reason_is_written_to_audit(tmp_path: Path) -> None:
    """Refs #10036 AC4."""
    services = _make_services(tmp_path)
    exit_slot = _exit_ctx(tmp_path, Task(uuid="slot", command="true"))
    apply_completion(
        services,
        "slot",
        exit_slot,
        _base_facts(
            pipeline_status=PIPELINE_WAIT_SLOT,
            wait_slot=WaitSlotFact(engines=("codex",), reason="engine_limit"),
        ),
        decide_completion(
            _base_facts(
                pipeline_status=PIPELINE_WAIT_SLOT,
                wait_slot=WaitSlotFact(engines=("codex",), reason="engine_limit"),
            ),
            max_retry=2,
            task_timeout=60.0,
        ),
        effective_result_path=None,
        usage=None,
    )
    exit_wq = _exit_ctx(tmp_path, Task(uuid="wq", command="true"))
    apply_completion(
        services,
        "wq",
        exit_wq,
        _base_facts(
            pipeline_status=PIPELINE_WAIT_QUOTA,
            wait_quota=WaitQuotaFact(engines=("claude",), reason="engine_limit"),
        ),
        decide_completion(
            _base_facts(
                pipeline_status=PIPELINE_WAIT_QUOTA,
                wait_quota=WaitQuotaFact(engines=("claude",), reason="engine_limit"),
            ),
            max_retry=2,
            task_timeout=60.0,
        ),
        effective_result_path=None,
        usage=None,
    )
    records = [
        json.loads(line)
        for line in (tmp_path / "jobs" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_uuid = {
        r["uuid"]: r
        for r in records
        if r.get("event_type") == "task_waiting"
    }
    assert by_uuid["slot"]["reason"] == "engine_limit"
    assert by_uuid["wq"]["reason"] == "engine_limit"


def test_apply_completion_wait_quota_records_pause_without_done(tmp_path: Path) -> None:
    """Refs #8985 AC3."""
    services = _make_services(tmp_path)
    result = tmp_path / "jobs" / "result.md"
    result.write_text("wait\n", encoding="utf-8")
    task = Task(uuid="wq", command="true", result_path=str(result))
    exit_ctx = _exit_ctx(tmp_path, task)
    after = datetime(2099, 1, 1, tzinfo=timezone.utc)
    facts = _base_facts(
        pipeline_status=PIPELINE_WAIT_QUOTA,
        wait_quota=WaitQuotaFact(engines=("claude",), after=after),
    )
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)

    apply_completion(
        services,
        "wq",
        exit_ctx,
        facts,
        decision,
        effective_result_path=str(result),
        usage=None,
    )

    assert not (tmp_path / "jobs" / "done" / "wq").exists()
    assert not result.exists()
    snap = services.quota_gate.snapshot()
    assert snap.engines["claude"].status == "paused"
    assert (tmp_path / "jobs" / "quota-waiting" / "wq.json").exists()
    audit_lines = (tmp_path / "jobs" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    waiting = [json.loads(line) for line in audit_lines if line.strip()]
    assert any(r.get("event_type") == "task_waiting" for r in waiting)


def test_apply_completion_wait_quota_respects_prior_manual_override(
    tmp_path: Path,
) -> None:
    """Refs #9892 AC6."""
    services = _make_services(tmp_path)
    manual_at = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    services.quota_gate.report(
        engine="claude",
        status="available",
        observed_at=manual_at,
        kind="manual",
        set_by="operator",
    )
    launch_wall = manual_at - timedelta(hours=1)
    finished_wall = manual_at + timedelta(minutes=5)
    task = Task(uuid="wq", command="true")
    exit_ctx = replace(
        _exit_ctx(tmp_path, task, engine="claude"),
        started_at=launch_wall.timestamp(),
        finished_at=finished_wall.timestamp(),
    )
    facts = _base_facts(
        pipeline_status=PIPELINE_WAIT_QUOTA,
        wait_quota=WaitQuotaFact(engines=("claude",)),
    )
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)
    apply_completion(
        services,
        "wq",
        exit_ctx,
        facts,
        decision,
        effective_result_path=None,
        usage=None,
    )
    assert services.quota_gate.snapshot(now=manual_at).engines["claude"].status == "available"


def test_apply_completion_fanout_failure_returns_repair_relaunch(tmp_path: Path) -> None:
    """Refs #8985 AC4."""
    fanout = MagicMock()
    fanout.spawn.side_effect = FanoutError("spawn failed", hint="fix")
    services = _make_services(tmp_path, fanout_manager=fanout)
    services.session_store.record("fanout-u", "claude", "sess-1")
    result = tmp_path / "jobs" / "result.md"
    result.write_text(
        "```ghdag\nstatus: ok\nchildren:\n"
        '  - id: child-1\n    command: "true"\n```\n',
        encoding="utf-8",
    )
    task = Task(
        uuid="fanout-u",
        command="claude -p < order.md",
        engine="claude",
        result_path=str(result),
    )
    exit_ctx = _exit_ctx(tmp_path, task, engine="claude")
    facts = _base_facts(engine="claude", fanout=FanoutFact(state=FanoutState.PRESENT))
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)
    assert decision.fanout_spawn is True

    relaunch = apply_completion(
        services,
        "fanout-u",
        exit_ctx,
        facts,
        decision,
        effective_result_path=str(result),
        usage=TokenUsage(token_count=10),
    )

    assert relaunch is not None
    assert relaunch.command
    assert not (tmp_path / "jobs" / "done" / "fanout-u").exists()


def test_failure_hook_persists_bounded_stderr_path(tmp_path: Path) -> None:
    """Refs #8985 AC6."""
    services = _make_services(tmp_path)
    hooks = services.hooks
    captured: list[TaskMetrics] = []

    def record_failure(_uuid, _task, _rc, _msg, metrics: TaskMetrics) -> None:
        captured.append(metrics)

    hooks.on_task_failure.side_effect = record_failure
    task = Task(uuid="stderr-u", command="true", retry=0)
    diagnostic = "x" * (1_048_576 + 64) + "TAIL"
    metrics = TaskMetrics(
        uuid="stderr-u",
        engine="cursor",
        model=None,
        wall_time_sec=1.0,
        token_count=None,
        status="failure",
        started_at=1.0,
        finished_at=2.0,
        correlation_id=None,
        failure_class=FailureClass.UNKNOWN_FAILURE,
    )

    call_task_failure(services, "stderr-u", task, 1, diagnostic, metrics)

    assert len(captured) == 1
    rel = captured[0].stderr_path
    assert rel is not None
    artifact = tmp_path / "jobs" / rel
    assert artifact.exists()
    assert artifact.stat().st_size <= 1_048_576
    assert artifact.read_bytes().endswith(b"TAIL")


def _failure_metrics(uuid: str) -> TaskMetrics:
    return TaskMetrics(
        uuid=uuid,
        engine="cursor",
        model=None,
        wall_time_sec=1.0,
        token_count=None,
        status="failure",
        started_at=1.0,
        finished_at=2.0,
        correlation_id=None,
        failure_class=FailureClass.UNKNOWN_FAILURE,
    )


def _second_attempt(tmp_path: Path, uuid: str) -> None:
    redo_state.write_state(
        redo_state.state_dir(tmp_path / "jobs"),
        "check-u",
        {
            "check": "check-u",
            "used": 1,
            "reason_path": None,
            "rewinding": False,
            "steps": {uuid: {"attempt": 2, "previous_result": None}},
        },
    )


def test_redo_second_attempt_names_stderr_by_redo_count(tmp_path: Path) -> None:
    """Refs #9994 AC5 — stderr record of the 2nd attempt is -r1."""
    services = _make_services(tmp_path)
    _second_attempt(tmp_path, "redo-u")
    captured: list[TaskMetrics] = []
    services.hooks.on_task_failure.side_effect = (
        lambda _u, _t, _rc, _msg, metrics: captured.append(metrics)
    )

    call_task_failure(
        services, "redo-u", Task(uuid="redo-u", command="true"), 1, "boom", _failure_metrics("redo-u")
    )

    assert captured[0].stderr_path is not None
    assert captured[0].stderr_path.endswith("-r1.log")


def test_redo_second_attempt_records_task_retry_attempt_two(tmp_path: Path) -> None:
    """Refs #9994 AC5 — task_retry attempt is the attempt number (2)."""
    services = _make_services(tmp_path)
    _second_attempt(tmp_path, "redo-u")
    task = Task(uuid="redo-u", command="true")
    facts = _base_facts(
        returncode=1, failure_class=FailureClass.ENGINE_ERROR, stderr_text="flaky"
    )
    decision = decide_completion(facts, max_retry=2, task_timeout=None)

    apply_completion(
        services,
        "redo-u",
        _exit_ctx(tmp_path, task, returncode=1, stderr_text="flaky"),
        facts,
        decision,
        effective_result_path=None,
        usage=None,
    )

    audit = Path(services.config.audit_path).read_text(encoding="utf-8").splitlines()
    retries = [json.loads(line) for line in audit if '"task_retry"' in line]
    assert [r["attempt"] for r in retries] == [2]
