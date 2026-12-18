"""Collect completion facts from a finished task process."""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ghdag.core.models.metrics import FailureClass
from ghdag.core.ports.output import EngineOutputAdapter
from ghdag.core.reply_block import ReplyBlockError, parse_reply_block
from ghdag.core.result_text import empty_result_is_failure, is_empty_result_text
from ghdag.core.vocabulary import (
    PIPELINE_REPLY_BLOCK_FAILED,
    PIPELINE_WAIT_QUOTA,
    PIPELINE_WAIT_SLOT,
    canonical_final_path_for_result,
)
from ghdag.dag._util import (
    WaitReplyParseError,
    _extract_tee_target,
    check_pipeline_status,
    default_check_rejected,
    parse_wait_reply_result_path,
)
from ghdag.dag.completion import (
    CompletionFacts,
    ContractErrorFact,
    EngineErrorFact,
    FanoutFact,
    FanoutState,
    WaitQuotaFact,
    WaitSlotFact,
)
from ghdag.dag.fanout import FanoutError, parse_fanout_spec
from ghdag.dag.launch_gates import _effective_cwd
from ghdag.dag.models import Task
from ghdag.llm.adapters import extract_final_text, get_output_adapter
from ghdag.llm.adapters.failure_classification import last_nonempty_line
from ghdag.llm.engines import list_engines
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

logger = logging.getLogger(__name__)


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _remove_canonical_final_artifact(result_path: Path) -> None:
    final_path = canonical_final_path_for_result(result_path)
    if final_path is not None and final_path.exists():
        final_path.unlink()


def _sync_canonical_final_artifact(
    result_path: Path,
    adapter: EngineOutputAdapter,
    stdout: bytes,
    stderr: bytes,
) -> None:
    final_path = canonical_final_path_for_result(result_path)
    if final_path is None:
        return
    final_bytes = extract_final_text(adapter, stdout, stderr)
    if final_bytes is not None:
        _atomic_write_bytes(final_path, final_bytes)
    elif final_path.exists():
        final_path.unlink()


@dataclass
class ExitContext:
    was_cancelled: bool
    was_timeout: bool
    finished_at: float
    returncode: int
    stderr_text: str
    stdout_data: bytes
    stderr_bytes: bytes
    task: Task
    engine: str | None
    model: str | None
    started_at: float


def observe_exit(
    uuid: str,
    exit_ctx: ExitContext,
    *,
    quota_gate: QuotaGate,
    session_store: SessionStore,
    cwd: str | None,
) -> None:
    adapter = get_output_adapter(exit_ctx.engine)
    if isinstance(exit_ctx.engine, str):
        try:
            windows = adapter.extract_quota_windows(
                exit_ctx.stdout_data, exit_ctx.stderr_bytes
            )
            quota_gate.observe(
                engine=exit_ctx.engine,
                windows=windows,
                observed_at=datetime.now(timezone.utc),
            )
        except (OSError, ValueError) as exc:
            logger.warning(
                "quota usage observe failed for %s: %s; repair quota-gate state or permissions",
                exit_ctx.engine,
                exc,
            )

    if (
        exit_ctx.was_cancelled
        or exit_ctx.was_timeout
        or exit_ctx.returncode != 0
    ):
        return
    err = adapter.extract_error(exit_ctx.stdout_data, exit_ctx.stderr_bytes)
    if err is not None:
        return
    session_id = adapter.extract_session_id(
        exit_ctx.stdout_data, exit_ctx.stderr_bytes
    )
    if session_id and isinstance(exit_ctx.engine, str):
        resumed = (
            "resumed_session_id" in exit_ctx.task.annotations
            and exit_ctx.task.annotations.get("_resume_fallback_launched") != "true"
        )
        session_store.record(
            uuid,
            exit_ctx.engine,
            session_id,
            cwd=_effective_cwd(cwd),
            resumed=resumed,
        )


def reply_block_error_from_result(result_path: str | None) -> ReplyBlockError | None:
    if not result_path:
        return None
    try:
        content = Path(result_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        parse_reply_block(content)
    except ReplyBlockError as exc:
        return exc
    return None


def read_completion_facts(
    exit_ctx: ExitContext,
) -> tuple[CompletionFacts, str | None]:
    adapter = get_output_adapter(exit_ctx.engine)

    engine_error_fact: EngineErrorFact | None = None
    err = adapter.extract_error(exit_ctx.stdout_data, exit_ctx.stderr_bytes)
    if err is not None:
        engine_error_fact = EngineErrorFact(
            kind=err.kind.value,
            message=err.message,
            retryable=err.retryable,
            resume_at=err.resume_at,
        )

    effective_result_path: str | None = None
    rejected = False
    pipeline_status: str | None = None
    wait_quota: WaitQuotaFact | None = None
    wait_slot: WaitSlotFact | None = None
    reply_block_error: ContractErrorFact | None = None
    result_empty = False
    fanout: FanoutFact | None = None
    failure_class: FailureClass | None = None
    failure_output = ""
    failure_class_reason: str | None = None

    decided_early = (
        exit_ctx.was_cancelled
        or exit_ctx.was_timeout
        or engine_error_fact is not None
    )
    if not decided_early and exit_ctx.returncode == 0:
        transformed = adapter.extract_result_text(
            exit_ctx.stdout_data, exit_ctx.stderr_bytes
        )
        task = exit_ctx.task
        if task.result_path is not None:
            rp = Path(task.result_path)
            policy = task.result_finalize or "preserve_nonempty"
            preserve_existing = False
            if rp.exists():
                existing = rp.read_text(encoding="utf-8", errors="replace")
                preserve_existing = not is_empty_result_text(existing)
            if policy == "stdout_only" or not preserve_existing:
                _atomic_write_bytes(rp, transformed)
                _sync_canonical_final_artifact(
                    rp,
                    adapter,
                    exit_ctx.stdout_data,
                    exit_ctx.stderr_bytes,
                )
            else:
                _remove_canonical_final_artifact(rp)
            effective_result_path = task.result_path
        else:
            effective_result_path = _extract_tee_target(task.command)

        if effective_result_path and default_check_rejected(effective_result_path):
            rejected = True
        elif effective_result_path:
            pipeline_status = check_pipeline_status(effective_result_path)
            if pipeline_status == PIPELINE_WAIT_QUOTA:
                known = frozenset(list_engines())
                parsed = parse_wait_reply_result_path(
                    effective_result_path,
                    known_engines=known,
                )
                if isinstance(parsed, WaitReplyParseError):
                    wait_quota = WaitQuotaFact(invalid_reason=parsed.reason)
                elif parsed.kind != "quota":
                    wait_quota = WaitQuotaFact(
                        invalid_reason="reply block status is not wait_quota",
                    )
                else:
                    wait_quota = WaitQuotaFact(
                        engines=tuple(parsed.engines),
                        after=parsed.after,
                        reason=parsed.reason,
                    )
            elif pipeline_status == PIPELINE_WAIT_SLOT:
                known = frozenset(list_engines())
                parsed_slot = parse_wait_reply_result_path(
                    effective_result_path,
                    known_engines=known,
                )
                if isinstance(parsed_slot, WaitReplyParseError):
                    wait_slot = WaitSlotFact(invalid_reason=parsed_slot.reason)
                elif parsed_slot.kind != "slot":
                    wait_slot = WaitSlotFact(
                        invalid_reason="reply block status is not wait_slot",
                    )
                else:
                    wait_slot = WaitSlotFact(
                        engines=tuple(parsed_slot.engines),
                        reason=parsed_slot.reason,
                    )
            elif pipeline_status == PIPELINE_REPLY_BLOCK_FAILED:
                block_err = reply_block_error_from_result(effective_result_path)
                if block_err is not None:
                    reply_block_error = ContractErrorFact(
                        block_err.code,
                        block_err.message,
                        block_err.hint,
                    )
            elif pipeline_status and pipeline_status.endswith("_FAILED"):
                pass
            elif (
                empty_result_is_failure(exit_ctx.engine)
                and os.path.exists(effective_result_path)
                and is_empty_result_text(
                    Path(effective_result_path).read_text(
                        encoding="utf-8", errors="replace"
                    )
                )
            ):
                result_empty = True
            else:
                try:
                    fanout_spec = parse_fanout_spec(effective_result_path)
                except FanoutError as exc:
                    fanout = FanoutFact(
                        state=FanoutState.PARSE_FAILED,
                        error=ContractErrorFact(exc.code, exc.message, exc.hint),
                    )
                else:
                    if fanout_spec:
                        fanout = FanoutFact(state=FanoutState.PRESENT)
                    else:
                        fanout = FanoutFact(state=FanoutState.NONE)
    elif not decided_early:
        failure_class = adapter.classify_failure(
            exit_ctx.returncode,
            exit_ctx.stdout_data,
            exit_ctx.stderr_bytes,
        )
        if failure_class == FailureClass.INTERACTIVE_PROMPT:
            full_question = adapter.extract_result_text(
                exit_ctx.stdout_data, exit_ctx.stderr_bytes
            ).decode("utf-8", errors="replace")
            failure_output = full_question
            failure_class_reason = last_nonempty_line(full_question) or None

    resume_failed = exit_ctx.task.annotations.get("_resume_runtime_failed") == "true"

    facts = CompletionFacts(
        returncode=exit_ctx.returncode,
        cancelled=exit_ctx.was_cancelled,
        timed_out=exit_ctx.was_timeout,
        retry=exit_ctx.task.retry,
        engine=exit_ctx.engine if isinstance(exit_ctx.engine, str) else None,
        stderr_text=exit_ctx.stderr_text,
        engine_error=engine_error_fact,
        failure_class=failure_class,
        failure_output=failure_output,
        failure_class_reason=failure_class_reason,
        rejected=rejected,
        pipeline_status=pipeline_status,
        wait_quota=wait_quota,
        wait_slot=wait_slot,
        reply_block_error=reply_block_error,
        result_empty=result_empty,
        fanout=fanout,
        resume_failed=resume_failed,
    )
    return facts, effective_result_path
