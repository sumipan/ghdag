"""ghdag.io.audit — unified audit.jsonl writers."""

from __future__ import annotations

import functools
import getpass
import hashlib
import inspect
import logging
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ghdag.config.env import pending_env_denied_count
from ghdag.core.models.metrics import FailureClass
from ghdag.core.timefmt import (
    FILE_STAMP_COMPACT,
    file_stamp,
    record_epoch,
    record_now,
    record_utc,
    resolve_tz,
)
from ghdag.io._rotate import _MAX_AUDIT_BYTES, _do_rotate, _maybe_rotate
from ghdag.io.atomic import append_jsonl, file_lock
from ghdag.io.redact import redact_json_value

logger = logging.getLogger(__name__)

_MAX_FRAMES = 5

__all__ = [
    "AuditContext",
    "AuditRecordError",
    "AuditWriteError",
    "append_audit_record",
    "compute_prompt_hash",
    "now_ts",
    "epoch_ts",
    "write_audit_log",
    "write_llm_audit_log",
    "write_llm_inference_audit",
    "write_rate_limit_audit",
    "write_quarantine_audit",
    "write_task_exit_audit",
    "write_task_retry_audit",
    "write_repair_turn_audit",
    "write_workflow_load_failed_audit",
    "write_exec_line_skipped_audit",
    "write_task_skipped_by_upstream_audit",
    "_MAX_AUDIT_BYTES",
    "_do_rotate",
    "_maybe_rotate",
    "file_ts",
    "write_task_redo_audit",
]


class AuditWriteError(OSError):
    """An audit record that must exist could not be written to audit.jsonl."""


class AuditRecordError(ValueError):
    """An audit record has an unlisted event_type or an invalid schema_version.

    Not an OSError: write helpers that log OSError must not swallow it.
    """


@functools.cache
def _known_event_types() -> frozenset[str]:
    from ghdag.schemas import load_schema

    return frozenset(load_schema("audit-record")["properties"]["event_type"]["enum"])


def _check_audit_record(record: dict) -> None:
    event_type = record.get("event_type")
    if not isinstance(event_type, str) or event_type not in _known_event_types():
        raise AuditRecordError(
            f"unknown audit event_type {event_type!r}; see `ghdag schema show audit-record`"
        )
    version = record.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise AuditRecordError(
            f"audit record schema_version must be an integer >= 1, got {version!r}"
        )


def _append_required(audit_path: Path, record: dict) -> None:
    """Append a record the caller depends on; raise AuditWriteError on failure."""
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        raise AuditWriteError(
            f"failed to write {record.get('event_type', 'unknown')} audit record to "
            f"{audit_path}: {e}"
        ) from e


def file_ts(tz_name: str | None, now: datetime | None = None) -> str:
    """Format an aware or current instant as YYYYMMDDHHmmSS in the resolved timezone."""
    tz = resolve_tz(tz_name)
    if now is None:
        dt = datetime.now(tz)
    else:
        dt = now.astimezone(tz)
    return file_stamp(dt, FILE_STAMP_COMPACT)


def now_ts(tz_name: str | None = "UTC") -> str:
    """Return current time as ISO-8601 in the given IANA timezone."""
    return record_now(resolve_tz(tz_name))


def epoch_ts(epoch: float, tz_name: str | None = "UTC") -> str:
    """Return epoch seconds as ISO-8601 in the given IANA timezone."""
    return record_epoch(epoch, resolve_tz(tz_name))


def _redact_audit_record(record: dict) -> dict:
    redacted, _ = redact_json_value(record)
    if isinstance(redacted, dict):
        return redacted
    return record


def _aware_instant(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None and dt.utcoffset() is not None else None


def _utc_timestamp(record: dict) -> str:
    """Return the record's instant as ISO-8601 in UTC.

    Uses ``timestamp``, then ``observed_at``, then the current time.
    """
    for key in ("timestamp", "observed_at"):
        dt = _aware_instant(record.get(key))
        if dt is not None:
            return record_utc(dt)
    return record_now()


def _lookup_host() -> str:
    try:
        return socket.gethostname() or "unknown"
    except OSError:
        return "unknown"


def _lookup_os_user() -> str:
    try:
        return getpass.getuser() or "unknown"
    except (OSError, KeyError):
        return "unknown"


def _lookup_ghdag_version() -> str:
    from ghdag import __version__

    return __version__ or "unknown"


def _origin_value(lookup) -> str:
    try:
        value = lookup()
    except Exception:  # noqa: BLE001 - identity must never break audit writes
        return "unknown"
    return value if isinstance(value, str) and value else "unknown"


@functools.cache
def _origin_fields() -> dict[str, str]:
    return {
        "host": _origin_value(_lookup_host),
        "os_user": _origin_value(_lookup_os_user),
        "ghdag_version": _origin_value(_lookup_ghdag_version),
    }


def append_audit_record(audit_path: Path, record: dict) -> None:
    """Rotate if needed, then append one JSON line to audit.jsonl.

    The size check, the rotation and the append run under one exclusive lock
    on ``<name>.lock`` next to the audit file.

    ``timestamp`` is always written in UTC (see ``_utc_timestamp``); the
    caller's dict is not modified. ``host``, ``os_user`` and ``ghdag_version`` are
    added when the record lacks them. String values are redacted before persistence.

    Raises ``AuditRecordError`` (before touching the disk) when ``event_type`` is
    not listed in the schema or ``schema_version`` is not an integer >= 1.
    """
    _check_audit_record(record)
    full = {**record, "timestamp": _utc_timestamp(record)}
    for key, value in _origin_fields().items():
        current = full.get(key)
        if not (isinstance(current, str) and current):
            full[key] = value
    safe = _redact_audit_record(full)
    audit_path = Path(audit_path)
    with file_lock(audit_path.with_name(audit_path.name + ".lock")):
        _maybe_rotate(audit_path)
        append_jsonl(audit_path, safe)


@dataclass
class AuditContext:
    """Metadata about the enqueue path.

    ``requested_by`` names the person or agent that asked for the work. It is a
    claim by the caller; ghdag does not verify it.
    """

    source: str = "unknown"
    correlation_id: str | None = None
    request_id: str | None = None
    parent_correlation_id: str | None = None
    orchestration_id: str | None = None
    requested_by: str | None = None


def write_audit_log(
    audit_path: Path,
    *,
    task_uuids: list[str],
    exec_lines_count: int,
    context: AuditContext,
    idempotency_key: str | None = None,
    default_permission_uuids: list[str] | None = None,
    full_access_default_uuids: list[str] | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one task_enqueued line to audit.jsonl.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    if exec_lines_count == 0:
        return

    record = {
        "schema_version": 3,
        "event_type": "task_enqueued",
        "timestamp": now_ts(tz_name),
        "task_uuids": task_uuids,
        "source": context.source,
        "correlation_id": context.correlation_id,
        "request_id": context.request_id,
        "parent_correlation_id": context.parent_correlation_id,
        "orchestration_id": context.orchestration_id,
        "requested_by": context.requested_by or "unknown",
        "caller_stack": _capture_caller_stack(),
        "exec_lines_count": exec_lines_count,
        "idempotency_key": idempotency_key,
    }
    if default_permission_uuids:
        record["default_permission_uuids"] = default_permission_uuids
    if full_access_default_uuids:
        record["full_access_default_uuids"] = full_access_default_uuids

    _append_required(audit_path, record)


def compute_prompt_hash(prompt: str) -> str:
    """Return the first 16 characters of the SHA-256 hash of the prompt string."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def write_llm_inference_audit(
    audit_path: Path,
    *,
    prompt_hash: str,
    latency_ms: float,
    engine: str,
    model: str,
    correlation_id: str | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one LLM inference event line to audit.jsonl.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "llm.inference",
        "timestamp": now_ts(tz_name),
        "uuid": str(uuid.uuid4()),
        "prompt_hash": prompt_hash,
        "latency_ms": round(latency_ms, 1),
        "engine": engine,
        "model": model,
        "correlation_id": correlation_id,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write llm inference audit: %s; check the audit file path and permissions",
            e,
        )


def write_llm_audit_log(
    audit_path: Path,
    *,
    engine: str,
    model: str,
    exit_code: int,
    correlation_id: str | None = None,
    timeout_sec: int | None = None,
    request_id: str | None = None,
    result_event_count: int | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one audit log line for the llm subcommand.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 3,
        "event_type": "llm_call",
        "timestamp": now_ts(tz_name),
        "request_id": request_id or str(uuid.uuid4()),
        "source": "llm_cli",
        "correlation_id": correlation_id,
        "engine": engine,
        "model": model,
        "exit_code": exit_code,
        "timeout_sec": timeout_sec,
    }
    if result_event_count is not None:
        record["result_event_count"] = result_event_count

    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning("[audit] warning: failed to write audit log: %s; check the audit file path and permissions", e)


def write_task_exit_audit(
    audit_path: Path,
    *,
    event_type: str,
    uuid: str,
    status: str,
    elapsed_sec: float | None = None,
    token_count: int | None = None,
    model: str | None = None,
    engine: str | None = None,
    correlation_id: str | None = None,
    failure_class: FailureClass | None = None,
    schema_version: int = 3,
    request_id: str | None = None,
    parent_correlation_id: str | None = None,
    orchestration_id: str | None = None,
    env_denied_count: int | None = None,
    stderr_path: str | None = None,
    token_count_version: int | None = None,
    result_event_count: int | None = None,
    order_sha256: str | None = None,
    result_sha256: str | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one task lifecycle line to audit.jsonl.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    denied = env_denied_count
    if denied is None and event_type == "task_started":
        denied = pending_env_denied_count()
    record = {
        "schema_version": schema_version,
        "event_type": event_type,
        "timestamp": now_ts(tz_name),
        "uuid": uuid,
        "status": status,
        "failure_class": failure_class.value if failure_class else None,
        "elapsed_sec": elapsed_sec,
        "token_count": token_count,
        "model": model,
        "engine": engine,
        "correlation_id": correlation_id,
        "request_id": request_id,
        "parent_correlation_id": parent_correlation_id,
        "orchestration_id": orchestration_id,
        "stderr_path": stderr_path,
    }
    if denied is not None and denied > 0:
        record["env_denied_count"] = denied
    if token_count_version is not None:
        record["token_count_version"] = token_count_version
    if result_event_count is not None:
        record["result_event_count"] = result_event_count
    if order_sha256 is not None:
        record["order_sha256"] = order_sha256
    if result_sha256 is not None:
        record["result_sha256"] = result_sha256

    _append_required(audit_path, record)


def write_rate_limit_audit(
    audit_path: Path,
    *,
    remaining: int,
    limit: int,
    reset: int,
    used: int | None = None,
    correlation_id: str | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one rate limit snapshot line to audit.jsonl.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "github_rate_limit",
        "timestamp": now_ts(tz_name),
        "remaining": remaining,
        "limit": limit,
        "reset": reset,
        "used": used,
        "correlation_id": correlation_id,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write rate limit audit: %s; check the audit file path and permissions",
            e,
        )


def write_task_retry_audit(
    audit_path: Path,
    *,
    uuid: str,
    attempt: int,
    failure_class: FailureClass,
    stderr_excerpt: str | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one task_retry line to audit.jsonl.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "task_retry",
        "timestamp": now_ts(tz_name),
        "uuid": uuid,
        "attempt": attempt,
        "failure_class": failure_class.value,
        "stderr_excerpt": stderr_excerpt,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write task retry audit: %s; check the audit file path and permissions",
            e,
        )


def write_task_redo_audit(
    audit_path: Path,
    *,
    uuid: str,
    attempt: int,
    max_redo: int,
    range_uuids: list[str],
    reason_path: str | None,
    tz_name: str | None = "UTC",
) -> None:
    """Record that check step ``uuid`` sent its redo range back to run again.

    ``attempt`` is the attempt number the check step runs next; ``max`` is the
    redo limit from ``annotations.redo``; ``range`` lists the steps run again.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "task_redo",
        "timestamp": now_ts(tz_name),
        "uuid": uuid,
        "attempt": attempt,
        "max": max_redo,
        "range": list(range_uuids),
        "reason_path": reason_path,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write task redo audit: %s; check the audit file path and permissions",
            e,
        )


def write_quarantine_audit(
    audit_path: Path,
    *,
    engine: str,
    action: str,
    cooldown_sec: int | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one quarantine line to audit.jsonl.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "engine_quarantine",
        "timestamp": now_ts(tz_name),
        "engine": engine,
        "action": action,
        "cooldown_sec": cooldown_sec,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write quarantine audit: %s; check the audit file path and permissions",
            e,
        )


def write_exec_line_skipped_audit(
    audit_path: Path,
    *,
    file: str,
    line: int,
    code: str,
    message: str,
    head: str,
    tz_name: str | None = "UTC",
) -> None:
    """Append one exec_line_skipped event when a line in exec.jsonl is skipped.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "exec_line_skipped",
        "timestamp": now_ts(tz_name),
        "file": file,
        "line": line,
        "code": code,
        "message": message,
        "head": head,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write exec line skipped audit: %s; check the audit file path and permissions",
            e,
        )


def write_task_skipped_by_upstream_audit(
    audit_path: Path,
    *,
    uuid: str,
    source_uuid: str,
    reason: str,
    correlation_id: str | None = None,
    order_sha256: str | None = None,
    result_sha256: str | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one task_skipped_by_upstream event for a task closed by an upstream skip.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "task_skipped_by_upstream",
        "timestamp": now_ts(tz_name),
        "uuid": uuid,
        "status": "skipped_by_upstream",
        "failure_class": None,
        "source_uuid": source_uuid,
        "reason": reason,
        "correlation_id": correlation_id,
    }
    if order_sha256 is not None:
        record["order_sha256"] = order_sha256
    if result_sha256 is not None:
        record["result_sha256"] = result_sha256
    _append_required(audit_path, record)


def write_workflow_load_failed_audit(
    audit_path: Path,
    *,
    file: str,
    workflow: str | None,
    code: str,
    message: str,
    hint: str | None,
    tz_name: str | None = "UTC",
) -> None:
    """Append one workflow_load_failed event when a workflow file fails to load.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "workflow_load_failed",
        "timestamp": now_ts(tz_name),
        "file": file,
        "workflow": workflow,
        "code": code,
        "message": message,
        "hint": hint,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write workflow load failed audit: %s; "
            "check the audit file path and permissions",
            e,
        )


def write_repair_turn_audit(
    audit_path: Path,
    *,
    uuid: str,
    engine: str,
    turn: int,
    code: str,
    message: str,
    hint: str | None = None,
    correlation_id: str | None = None,
    tz_name: str | None = "UTC",
) -> None:
    """Append an LLM contract repair-turn audit record.

    ``tz_name`` is accepted for compatibility and no longer affects audit records,
    whose ``timestamp`` is always UTC.
    """
    record = {
        "schema_version": 1,
        "event_type": "llm.repair_turn",
        "timestamp": now_ts(tz_name),
        "uuid": uuid,
        "engine": engine,
        "turn": turn,
        "code": code,
        "message": message,
        "hint": hint,
        "correlation_id": correlation_id,
    }
    try:
        append_audit_record(audit_path, record)
    except OSError as e:
        logger.warning(
            "[audit] warning: failed to write repair turn audit: %s; check the audit file path and permissions",
            e,
        )


def _capture_caller_stack() -> list[str]:
    frames = []
    for fi in inspect.stack():
        if "/ghdag/" in fi.filename:
            continue
        frames.append(f"{fi.filename}:{fi.lineno}:{fi.function}")
        if len(frames) >= _MAX_FRAMES:
            break
    return frames
