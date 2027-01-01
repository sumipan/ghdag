"""Apply ``CompletionDecision`` side effects after task exit (#8985)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ghdag.core.engine_spec import ENGINE_SPECS, InputMode
from ghdag.core.models.metrics import FailureClass, TaskMetrics, TokenUsage
from ghdag.core.timefmt import (
    FILE_STAMP_UTC_MICRO,
    file_stamp,
    record_now,
    record_ts,
)
from ghdag.dag._util import _runner_state_dir, _task_request_id
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.completion import (
    CircuitAction,
    CompletionDecision,
    CompletionFacts,
    ContractErrorFact,
    FanoutFact,
    FanoutState,
    HookKind,
    QuotaPauseFact,
    ResultActionKind,
    decide_completion,
)
from ghdag.dag.completion_facts import ExitContext
from ghdag.dag.engine_quarantine import EngineQuarantine
from ghdag.dag.fanout import FanoutError, parse_fanout_spec
from ghdag.dag.fanout_manager import FanOutManager
from ghdag.dag.hooks import DagHooks
from ghdag.dag.launch_gates import QuotaWaitingGate
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.recover import prev_result_path, prev_timestamp
from ghdag.dag.redo_manager import RedoManager
from ghdag.dag.repair_turn import fallback_decision, prepare_repair_turn
from ghdag.io.atomic import atomic_write_bytes
from ghdag.io.audit import (
    AuditWriteError,
    append_audit_record,
    now_ts,
    write_quarantine_audit,
    write_task_retry_audit,
)
from ghdag.io.done import mark_done_after as state_mark_done_after
from ghdag.io.redact import redact_text
from ghdag.io.task_counts import read_counts, remove_counts, write_counts
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.base import optional_adapter_method
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

logger = logging.getLogger(__name__)

_STDERR_ARTIFACT_MAX_BYTES = 1_048_576


def stderr_payload_bytes(text: str) -> bytes:
    """Redact and cap diagnostic text at 1 MiB, keeping the UTF-8 tail."""
    redacted = redact_text(text).text
    payload = redacted.encode("utf-8")
    if len(payload) <= _STDERR_ARTIFACT_MAX_BYTES:
        return payload
    tail = payload[-_STDERR_ARTIFACT_MAX_BYTES:]
    while tail and (tail[0] & 0xC0) == 0x80:
        tail = tail[1:]
    return tail


def _queue_audit_path(config: DagConfig) -> Path:
    state = _runner_state_dir(config)
    return Path(config.audit_path or state / "audit.jsonl")


@dataclass
class CompletionApplyServices:
    config: DagConfig
    hooks: DagHooks
    quota_gate: QuotaGate
    quota_waiting: QuotaWaitingGate
    engine_quarantine: EngineQuarantine
    circuit_breaker: CircuitBreakerPolicy
    fanout_manager: FanOutManager
    session_store: SessionStore
    promote_fn: Callable[[str | None], None]
    redo: RedoManager


@dataclass(frozen=True)
class RepairRelaunch:
    engine: str | None
    command: str
    fallback: CompletionDecision


def extract_completion_usage(exit_ctx: ExitContext) -> TokenUsage | None:
    adapter = get_output_adapter(exit_ctx.engine)
    return adapter.extract_token_usage(exit_ctx.stdout_data, exit_ctx.stderr_bytes)


def _persist_failure_stderr(
    config: DagConfig,
    uuid: str,
    retry_depth: int,
    diagnostic: str,
) -> str | None:
    if not diagnostic:
        return None
    try:
        payload = stderr_payload_bytes(diagnostic)
        if not payload:
            return None
        queue_dir = _runner_state_dir(config)
        dest_dir = queue_dir / "stderr" / uuid
        dest_dir.mkdir(parents=True, exist_ok=True)
        ts = file_stamp(datetime.now(timezone.utc), FILE_STAMP_UTC_MICRO)
        stem = f"{ts}-r{retry_depth}"
        dest_path = dest_dir / f"{stem}.log"
        suffix = 0
        while dest_path.exists():
            suffix += 1
            dest_path = dest_dir / f"{stem}-{suffix}.log"
        atomic_write_bytes(dest_path, payload)
        return dest_path.relative_to(queue_dir).as_posix()
    except OSError as exc:
        logger.warning(
            "Failed to persist stderr artifact for [%s]: %s; check queue directory permissions",
            uuid,
            exc,
        )
        return None


def _redo_count(services: CompletionApplyServices, uuid: str, task: Task) -> int:
    """How many times ``uuid`` ran before this attempt (attempt number - 1)."""
    return services.redo.attempt_number(uuid, task.retry) - 1


def _enrich_metrics_stderr_path(
    services: CompletionApplyServices,
    uuid: str,
    task: Task,
    diagnostic: str,
    metrics: TaskMetrics,
) -> TaskMetrics:
    rel = _persist_failure_stderr(
        services.config, uuid, _redo_count(services, uuid, task), diagnostic
    )
    if rel is None:
        return metrics
    return replace(metrics, stderr_path=rel)


def call_task_failure(
    services: CompletionApplyServices,
    uuid: str,
    task: Task,
    returncode: int,
    diagnostic: str,
    metrics: TaskMetrics,
) -> None:
    metrics = _enrich_metrics_stderr_path(
        services, uuid, task, diagnostic, metrics
    )
    services.hooks.on_task_failure(uuid, task, returncode, diagnostic, metrics)


def call_task_empty_result(
    services: CompletionApplyServices,
    uuid: str,
    task: Task,
    stderr_text: str,
    metrics: TaskMetrics,
) -> None:
    metrics = _enrich_metrics_stderr_path(
        services, uuid, task, stderr_text, metrics
    )
    services.hooks.on_task_empty_result(uuid, task, stderr_text, metrics)


def _unlink_task_result(task: Task) -> None:
    if task.result_path and Path(task.result_path).exists():
        Path(task.result_path).unlink()


def _report_quota_pause(
    services: CompletionApplyServices,
    pause: QuotaPauseFact,
    engine: str | None,
    uuid: str,
) -> None:
    engines = pause.engines
    if not engines and isinstance(engine, str):
        engines = (engine,)
    observed = datetime.now(timezone.utc)
    for eng in engines:
        if not eng:
            continue
        if pause.set_by is not None:
            services.quota_gate.report(
                engine=eng,
                status="paused",
                observed_at=observed,
                resume_at=pause.resume_at,
                reason=pause.reason,
                set_by=pause.set_by,
            )
        else:
            services.quota_gate.report(
                engine=eng,
                status="paused",
                observed_at=observed,
                resume_at=pause.resume_at,
                reason=pause.reason,
            )


def _apply_result_action(
    task: Task,
    effective_result_path: str | None,
    decision: CompletionDecision,
) -> None:
    if decision.result_action == ResultActionKind.WRITE_ENGINE_ERROR:
        if task.result_path is not None and decision.engine_error_summary:
            Path(task.result_path).write_text(
                redact_text(decision.engine_error_summary).text, encoding="utf-8"
            )


def _build_completion_metrics(
    uuid: str,
    exit_ctx: ExitContext,
    decision: CompletionDecision,
    *,
    usage: TokenUsage | None,
) -> TaskMetrics | None:
    if decision.metrics_status is None:
        return None
    adapter = get_output_adapter(exit_ctx.engine)
    session_id = adapter.extract_session_id(
        exit_ctx.stdout_data, exit_ctx.stderr_bytes
    )
    count_fn = optional_adapter_method(adapter, "extract_result_event_count")
    result_event_count = (
        count_fn(exit_ctx.stdout_data, exit_ctx.stderr_bytes)
        if count_fn is not None
        else None
    )
    return TaskMetrics(
        uuid=uuid,
        engine=exit_ctx.engine,
        model=exit_ctx.model,
        wall_time_sec=round(exit_ctx.finished_at - exit_ctx.started_at, 3),
        token_count=usage.token_count if usage else None,
        status=decision.metrics_status,
        started_at=exit_ctx.started_at,
        finished_at=exit_ctx.finished_at,
        correlation_id=exit_ctx.task.idempotency_key,
        failure_class=decision.failure_class,
        failure_class_reason=decision.failure_class_reason,
        request_id=_task_request_id(exit_ctx.task),
        cost_usd=usage.cost_usd if usage else None,
        cache_read_tokens=usage.cache_read_tokens if usage else None,
        cache_creation_tokens=usage.cache_creation_tokens if usage else None,
        input_tokens=usage.input_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        num_turns=usage.num_turns if usage else None,
        session_id=session_id,
        token_count_version=usage.token_count_version if usage else None,
        result_event_count=result_event_count,
    )


def _run_success_postprocess(
    services: CompletionApplyServices,
    uuid: str,
    task: Task,
    component: str,
    callback: Callable[[], None],
) -> None:
    try:
        callback()
    except AuditWriteError:
        raise
    except Exception as exc:
        logger.exception(
            "Success postprocess %s failed for task [%s]: %s",
            component,
            uuid,
            exc,
        )
        try:
            append_audit_record(
                _queue_audit_path(services.config),
                {
                    "schema_version": 3,
                    "event_type": "task_success_postprocess_failed",
                    "timestamp": now_ts(services.config.timezone),
                    "uuid": uuid,
                    "status": "success",
                    "component": component,
                    "exception_type": type(exc).__name__,
                    "error_message": str(exc),
                    "correlation_id": task.idempotency_key,
                    "request_id": _task_request_id(task),
                },
            )
        except Exception:
            logger.exception(
                "Failed to write success postprocess audit for task [%s] component %s",
                uuid,
                component,
            )


def _apply_completion_state(
    services: CompletionApplyServices,
    uuid: str,
    exit_ctx: ExitContext,
    decision: CompletionDecision,
    effective_result_path: str | None,
) -> None:
    _apply_result_action(exit_ctx.task, effective_result_path, decision)

    if decision.quota_pause is not None:
        _report_quota_pause(services, decision.quota_pause, exit_ctx.engine, uuid)

    wait_quota_active = (
        decision.wait_quota is not None
        and decision.wait_quota.invalid_reason is None
    )
    wait_slot_active = (
        decision.wait_slot is not None and decision.wait_slot.invalid_reason is None
    )
    if decision.result_action == ResultActionKind.UNLINK and decision.done is None:
        if not wait_quota_active and not wait_slot_active:
            _unlink_task_result(exit_ctx.task)

    if (
        decision.wait_quota is not None
        and decision.wait_quota.invalid_reason is None
        and decision.wait_quota.engines
    ):
        launch_observed = datetime.fromtimestamp(exit_ctx.started_at, tz=timezone.utc)
        finished_observed = datetime.fromtimestamp(exit_ctx.finished_at, tz=timezone.utc)
        resume_at = decision.wait_quota.after
        if resume_at is None:
            ttl = services.config.quota_pause_ttl_seconds
            if ttl is not None:
                resume_at = finished_observed + timedelta(seconds=ttl)
        wait_reason = decision.wait_quota.reason or "pipeline WAIT_QUOTA"
        for eng_name in decision.wait_quota.engines:
            services.quota_gate.report(
                engine=eng_name,
                status="paused",
                observed_at=launch_observed,
                resume_at=resume_at,
                reason=wait_reason,
                set_by=f"task:{uuid}",
            )
        append_audit_record(
            _queue_audit_path(services.config),
            {
                "schema_version": 1,
                "event_type": "task_waiting",
                "uuid": uuid,
                "engines": list(decision.wait_quota.engines),
                "after": (
                    record_ts(decision.wait_quota.after)
                    if decision.wait_quota.after is not None
                    else None
                ),
                "wait_kind": "quota",
                "reason": wait_reason,
                "observed_at": record_ts(finished_observed),
                "correlation_id": uuid,
            },
        )
        services.quota_waiting.enter(uuid, tuple(decision.wait_quota.engines))
        if effective_result_path:
            try:
                Path(effective_result_path).unlink()
            except OSError:
                logger.warning(
                    "Failed to remove WAIT_QUOTA result for [%s]; remove it by hand",
                    uuid,
                    exc_info=True,
                )

    if (
        decision.wait_slot is not None
        and decision.wait_slot.invalid_reason is None
        and decision.wait_slot.engines
    ):
        finished_observed = datetime.fromtimestamp(exit_ctx.finished_at, tz=timezone.utc)
        slot_reason = decision.wait_slot.reason or "pipeline WAIT_SLOT"
        append_audit_record(
            _queue_audit_path(services.config),
            {
                "schema_version": 1,
                "event_type": "task_waiting",
                "uuid": uuid,
                "engines": list(decision.wait_slot.engines),
                "wait_kind": "slot",
                "reason": slot_reason,
                "observed_at": record_ts(finished_observed),
                "correlation_id": uuid,
            },
        )
        services.quota_waiting.enter(
            uuid,
            tuple(decision.wait_slot.engines),
            wait_kind="slot",
        )
        if effective_result_path:
            try:
                Path(effective_result_path).unlink()
            except OSError:
                logger.warning(
                    "Failed to remove WAIT_SLOT result for [%s]; remove it by hand",
                    uuid,
                    exc_info=True,
                )

    if decision.quarantine and isinstance(exit_ctx.engine, str):
        services.engine_quarantine.enter(exit_ctx.engine, cooldown=300)
        write_quarantine_audit(
            _queue_audit_path(services.config),
            engine=exit_ctx.engine,
            action="enter",
            cooldown_sec=300,
        )

    if decision.done is not None and decision.result_action == ResultActionKind.UNLINK:
        _unlink_task_result(exit_ctx.task)

    if decision.redo:
        remove_counts(_runner_state_dir(services.config), uuid)

    if decision.retry_relaunch:
        state_dir = _runner_state_dir(services.config)
        counts = read_counts(state_dir, uuid)
        write_counts(
            state_dir,
            uuid,
            replace(
                counts,
                engine_retries=counts.engine_retries + 1,
                repair_turns=0,
                rerun_pending=False,
            ),
        )
        result_src = effective_result_path or exit_ctx.task.result_path
        if result_src:
            src = Path(result_src)
            if src.is_file():
                try:
                    src.replace(prev_result_path(src, prev_timestamp()))
                except OSError:
                    logger.warning(
                        "Failed to move previous result for [%s]; check queue directory permissions",
                        uuid,
                        exc_info=True,
                    )
        stderr_text = exit_ctx.stderr_text
        write_task_retry_audit(
            _queue_audit_path(services.config),
            uuid=uuid,
            attempt=services.redo.attempt_number(
                uuid, exit_ctx.task.retry + counts.engine_retries + 1
            ),
            failure_class=FailureClass.ENGINE_ERROR,
            stderr_excerpt=(stderr_text[:200] if stderr_text else None),
        )


def _close_after_record(
    services: CompletionApplyServices,
    uuid: str,
    exit_ctx: ExitContext,
    decision: CompletionDecision,
    metrics: TaskMetrics | None,
) -> None:
    """Dispatch the terminal hook, then write the done marker (when closing)."""
    if decision.done is None:
        _dispatch_completion_hook(services, uuid, exit_ctx, decision, metrics)
        return
    state_mark_done_after(
        services.config.exec_done_dir,
        uuid,
        decision.done,
        lambda: _dispatch_completion_hook(services, uuid, exit_ctx, decision, metrics),
    )
    remove_counts(_runner_state_dir(services.config), uuid)


def _dispatch_completion_hook(
    services: CompletionApplyServices,
    uuid: str,
    exit_ctx: ExitContext,
    decision: CompletionDecision,
    metrics: TaskMetrics | None,
) -> None:
    hook = decision.hook
    if hook is None:
        return
    if hook.kind == HookKind.CANCELLED:
        on_cancel = getattr(services.hooks, "on_task_cancelled", None)
        if on_cancel is not None:
            on_cancel(uuid, exit_ctx.task)
    elif hook.kind == HookKind.FAILURE and metrics is not None:
        call_task_failure(
            services,
            uuid,
            exit_ctx.task,
            hook.returncode if hook.returncode is not None else exit_ctx.returncode,
            hook.message or "",
            metrics,
        )
    elif hook.kind == HookKind.REJECTED and metrics is not None:
        services.hooks.on_task_rejected(
            uuid,
            exit_ctx.task,
            _redo_count(services, uuid, exit_ctx.task),
            bool(hook.is_final),
            metrics,
        )
    elif hook.kind == HookKind.EMPTY_RESULT and metrics is not None:
        call_task_empty_result(
            services, uuid, exit_ctx.task, exit_ctx.stderr_text, metrics
        )
    elif hook.kind == HookKind.SUCCESS and metrics is not None:
        _run_success_postprocess(
            services,
            uuid,
            exit_ctx.task,
            "on_task_success",
            lambda: services.hooks.on_task_success(uuid, exit_ctx.task, metrics),
        )


def _breaker_exempt(task: Task, decision: CompletionDecision) -> bool:
    if task.annotations.get("_source") != "mcp":
        return False
    spec = ENGINE_SPECS.get(task.engine or "")
    if spec is None or spec.input_mode is not InputMode.ARGV:
        return False
    return isinstance(decision.done, int) and decision.failure_class in (
        None,
        FailureClass.PROCESS_ERROR,
    )


def _apply_completion_circuit(
    services: CompletionApplyServices,
    uuid: str,
    exit_ctx: ExitContext,
    decision: CompletionDecision,
) -> None:
    if _breaker_exempt(exit_ctx.task, decision):
        logger.debug(
            "Circuit breaker skipped for one-off shell task [%s] (exit %s)",
            uuid,
            decision.done,
        )
        return
    if decision.circuit == CircuitAction.RECORD_FAILURE:
        if services.circuit_breaker.record_failure():
            append_audit_record(
                _queue_audit_path(services.config),
                {
                    "schema_version": 1,
                    "event_type": "circuit_breaker_tripped",
                    "trigger_uuid": uuid,
                    "consecutive_failures": services.circuit_breaker.consecutive_failures,
                    "observed_at": record_now(),
                },
            )
    elif decision.circuit == CircuitAction.RESET:
        _run_success_postprocess(
            services,
            uuid,
            exit_ctx.task,
            "circuit_breaker.reset",
            services.circuit_breaker.reset,
        )


def _spawn_completion_fanout(
    services: CompletionApplyServices,
    uuid: str,
    exit_ctx: ExitContext,
    facts: CompletionFacts,
    decision: CompletionDecision,
    metrics: TaskMetrics | None,
    *,
    effective_result_path: str | None,
    usage: TokenUsage | None,
) -> RepairRelaunch | None:
    if not decision.fanout_spawn or metrics is None:
        return None
    fanout_spec = parse_fanout_spec(effective_result_path)
    assert fanout_spec is not None
    try:
        services.fanout_manager.spawn(
            uuid,
            exit_ctx.task,
            fanout_spec,
            metrics,
            queue_dir=_runner_state_dir(services.config),
        )
    except FanoutError as exc:
        spawn_facts = replace(
            facts,
            fanout=FanoutFact(
                state=FanoutState.SPAWN_FAILED,
                error=ContractErrorFact(exc.code, exc.message, exc.hint),
            ),
        )
        spawn_decision = decide_completion(
            spawn_facts,
            max_retry=services.config.max_retry,
            task_timeout=services.config.task_timeout,
        )
        return apply_completion(
            services,
            uuid,
            exit_ctx,
            spawn_facts,
            spawn_decision,
            effective_result_path=effective_result_path,
            usage=usage,
        )
    return None


def apply_completion(
    services: CompletionApplyServices,
    uuid: str,
    exit_ctx: ExitContext,
    facts: CompletionFacts,
    decision: CompletionDecision,
    *,
    effective_result_path: str | None,
    usage: TokenUsage | None,
) -> RepairRelaunch | None:
    """Apply one completion decision. Return repair relaunch request when needed."""
    if decision.repair is not None:
        engine = exit_ctx.engine if isinstance(exit_ctx.engine, str) else None
        command = prepare_repair_turn(
            uuid,
            exit_ctx.task,
            engine,
            decision.repair,
            result_path=effective_result_path,
            config=services.config,
            session_store=services.session_store,
            quota_gate=services.quota_gate,
        )
        if command is not None:
            return RepairRelaunch(
                engine=engine,
                command=command,
                fallback=fallback_decision(uuid, decision),
            )
        decision = fallback_decision(uuid, decision)

    _apply_completion_state(services, uuid, exit_ctx, decision, effective_result_path)
    metrics = _build_completion_metrics(
        uuid,
        exit_ctx,
        decision,
        usage=usage,
    )
    _close_after_record(services, uuid, exit_ctx, decision, metrics)
    if decision.redo:
        services.redo.rewind(uuid, exit_ctx.task, effective_result_path)
    _apply_completion_circuit(services, uuid, exit_ctx, decision)
    fanout_relaunch = _spawn_completion_fanout(
        services,
        uuid,
        exit_ctx,
        facts,
        decision,
        metrics,
        effective_result_path=effective_result_path,
        usage=usage,
    )
    if fanout_relaunch is not None:
        return fanout_relaunch

    if decision.promote:
        _run_success_postprocess(
            services,
            uuid,
            exit_ctx.task,
            "promote",
            lambda: services.promote_fn(effective_result_path),
        )
    return None
