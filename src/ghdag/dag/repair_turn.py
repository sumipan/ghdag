"""Repair-turn preparation for reply-block and fan-out contract violations."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from ghdag.core.command import inject_resume
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.metrics import FailureClass
from ghdag.dag._process_host import find_stdin_redirect, replace_stdin_path
from ghdag.dag._util import _runner_state_dir
from ghdag.dag.completion import CompletionDecision, ContractErrorFact
from ghdag.dag.models import DagConfig, Task
from ghdag.io.audit import file_ts, write_repair_turn_audit
from ghdag.io.task_counts import read_counts, write_counts
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

logger = logging.getLogger(__name__)


def _replace_stdin_order(command: str, order_path: str) -> str:
    redirect = find_stdin_redirect(command)
    if redirect is None:
        return command
    return replace_stdin_path(command, redirect, order_path)


def _repair_order_body(*, code: str, message: str, hint: str | None) -> str:
    hint_line = f"hint: {hint}\n" if hint else ""
    return (
        "Your previous reply violated the ghdag result contract.\n\n"
        f"code: {code}\n"
        f"message: {message}\n"
        f"{hint_line}\n"
        "Reply again with only the corrected "
        + "```"
        + "ghdag"
        + " block; "
        "do not repeat the previous answer.\n"
    )


def engine_supports_repair_resume(engine: str | None) -> bool:
    if not isinstance(engine, str):
        return False
    spec = ENGINE_SPECS.get(engine)
    return spec is not None and spec.resume_style is not None


def prepare_repair_turn(
    uuid: str,
    task: Task,
    engine: str | None,
    repair: ContractErrorFact,
    *,
    result_path: str | None,
    config: DagConfig,
    session_store: SessionStore,
    quota_gate: QuotaGate,
) -> str | None:
    queue_dir = _runner_state_dir(config)
    counts = read_counts(queue_dir, uuid)
    if config.max_repair_turns <= 0:
        return None
    if counts.repair_turns >= config.max_repair_turns:
        return None
    if not engine_supports_repair_resume(engine):
        return None
    resolved = session_store.lookup(uuid)
    if resolved is None:
        return None

    engine_name = engine or resolved.engine
    decision = quota_gate.begin_run(task_uuid=uuid, engine=engine_name)
    if not decision.allowed:
        logger.info(
            "Repair turn skipped by quota gate: uuid=%s engine=%s reason=%s",
            uuid,
            engine_name,
            decision.reason,
        )
        return None

    turn = counts.repair_turns + 1
    write_counts(queue_dir, uuid, replace(counts, repair_turns=turn))
    base_command = task.annotations.get("_command_without_resume") or task.command
    ts = file_ts(config.timezone)
    order_name = f"{ts}-{engine_name}-order-{uuid}-repair{turn}.md"
    order_path = queue_dir / order_name
    order_path.write_text(
        _repair_order_body(
            code=repair.code,
            message=repair.message,
            hint=repair.hint,
        ),
        encoding="utf-8",
    )
    relaunch_command = _replace_stdin_order(base_command, str(order_path))
    spec = ENGINE_SPECS.get(engine_name)
    if spec is not None:
        relaunch_command = inject_resume(
            spec, relaunch_command, resolved.session_id
        )
    if "_command_without_resume" not in task.annotations:
        task.annotations["_command_without_resume"] = task.command

    if result_path:
        rp = Path(result_path)
        if rp.exists():
            archive = rp.with_name(f"{rp.name}.repair{turn}.md")
            try:
                rp.replace(archive)
            except OSError:
                logger.warning(
                    "Failed to archive result for repair turn [%s]; check queue directory permissions",
                    uuid,
                    exc_info=True,
                )

    task.command = relaunch_command
    audit_path = Path(config.audit_path or queue_dir / "audit.jsonl")
    write_repair_turn_audit(
        audit_path,
        uuid=uuid,
        engine=engine_name,
        turn=turn,
        code=repair.code,
        message=repair.message,
        hint=repair.hint,
        correlation_id=task.idempotency_key,
        tz_name=config.timezone,
    )
    return relaunch_command


def fallback_decision(uuid: str, decision: CompletionDecision) -> CompletionDecision:
    assert decision.fallback is not None
    resolved = decision.fallback
    if resolved.failure_class == FailureClass.FANOUT_PARSE_FAILED:
        rep = decision.repair
        if rep is not None:
            logger.error("FanOut error for [%s]: %s", uuid, rep.message)
    return resolved
