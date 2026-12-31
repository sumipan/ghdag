"""ghdag.status — public API returning the current state per Issue x handler."""

from __future__ import annotations

import enum
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ghdag.core.exceptions import ConfigError
from ghdag.core.timefmt import record_epoch
from ghdag.core.vocabulary import (
    DONE_CANCELLED,
    DONE_DEP_FAILED,
    DONE_SKIPPED_BY_UPSTREAM,
    DONE_SKIPPED_MISSING_INPUT,
)
from ghdag.io import audit_query, exec_jsonl, parse_idempotency_key, read_jsonl
from ghdag.io.done import (
    dep_succeeded,
    done_failure_class,
    interpret_done,
    read_done_content,
)

logger = logging.getLogger(__name__)

EXCLUSIVE_STATE_FILE = "exclusive.json"

__all__ = [
    "EXCLUSIVE_STATE_FILE",
    "CoreStepStatus",
    "IssueStepStatus",
    "StepStatus",
    "compute_step_status",
    "issue_status",
    "issue_statuses",
    "read_exclusive_gate",
    "read_step_records",
    "to_recover_status",
    "running_tasks",
]

class IssueStepStatus(enum.StrEnum):
    """Status of a step as reported by :func:`issue_status`."""

    SUCCESS = "success"
    FAILED = "failed"
    PENDING = "pending"
    RUNNING = "running"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    DEP_FAILED = "dep_failed"


class CoreStepStatus(enum.StrEnum):
    """Status computed by :func:`compute_step_status`."""

    SUCCESS = "success"
    RUNNING = "running"
    DEFERRED = "deferred"
    PENDING = "pending"
    DEP_FAILED = "dep_failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    REJECTED = "rejected"
    EMPTY_RESULT = "empty_result"
    ENGINE_ERROR = "engine_error"
    FAILED_EXIT = "failed_exit"
    OTHER = "other"


# issue_status() collapses terminal non-success kinds into AC-1 vocabulary.
_ISSUE_STATUS_VALUES = frozenset(IssueStepStatus)

_COLLAPSE_TO_FAILED = frozenset(
    {
        "rejected",
        "empty_result",
        "engine_error",
        "other",
        "failed_exit",
    }
)

_TERMINAL_FAILURE = frozenset(
    {
        "failed",
        "failed_exit",
        "rejected",
        "empty_result",
        "engine_error",
        "other",
        "dep_failed",
        "cancelled",
        "skipped",
    }
)


@dataclass
class StepStatus:
    uuid: str
    step_name: str
    depends: list[str]
    status: IssueStepStatus
    started_at: str | None
    elapsed_sec: float | None
    result_path: str | None
    done_value: str | None = None
    failure_class: str | None = None
    cause: str | None = None
    retry_policy: str | None = None
    blocked_by: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.status, IssueStepStatus):
            return
        try:
            self.status = IssueStepStatus(self.status)
        except ValueError:
            raise ConfigError(
                f"StepStatus: unknown status {self.status!r}",
                code="STEP_STATUS_INVALID",
                hint="status must be one of: "
                + ", ".join(m.value for m in IssueStepStatus),
            ) from None


def read_exclusive_gate(queue_dir: Path) -> tuple[str, str] | None:
    """Return (gate uuid, state) from ``exclusive.json``, or None if absent or invalid."""
    path = Path(queue_dir) / EXCLUSIVE_STATE_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    uid = data.get("uuid")
    state = data.get("state")
    if not isinstance(uid, str) or not isinstance(state, str):
        return None
    if state not in ("waiting", "running"):
        return None
    return uid, state


@dataclass
class IssueStatus:
    generation: int
    steps: list[StepStatus]
    running: bool
    orphan_uuids: list[str]


@dataclass
class RunningTask:
    uuid: str
    started_at: str
    elapsed_sec: float
    engine: str | None
    pid: int | None


@dataclass
class _StepRecord:
    """Internal step snapshot shared by issue_status and plan_recover."""

    uuid: str
    step_name: str
    depends: list[str]
    command: str
    result_path: str | None
    status: CoreStepStatus


def _first_line(raw: str) -> str:
    lines = raw.strip().splitlines()
    return lines[0].strip() if lines else ""


def _step_done_metadata(
    raw: str | None,
    *,
    status: str,
) -> tuple[str | None, str | None, str | None, str | None]:
    if status in ("pending", "running") or raw is None:
        return None, None, None, None
    done_value = _first_line(raw) or None
    failure = done_failure_class(raw)
    if failure is None:
        return done_value, None, None, None
    return done_value, failure.value, failure.cause, failure.retry_policy


def _done_kind(raw: str | None) -> str | None:
    """Map done-marker body to a core status token (or None if absent)."""
    if raw is None:
        return None
    first = _first_line(raw)
    if first == DONE_CANCELLED:
        return "cancelled"
    if first == DONE_DEP_FAILED:
        return "dep_failed"
    if first in (DONE_SKIPPED_MISSING_INPUT, DONE_SKIPPED_BY_UPSTREAM):
        return "skipped"
    kind = interpret_done(raw)
    return str(kind)


def _dep_outcome(
    done_dir: Path,
    dep_uuid: str,
    *,
    running_uuids: set[str],
) -> str:
    """Return success | failed | pending | running for a dependency uuid."""
    if dep_uuid in running_uuids:
        return "running"
    kind = _done_kind(read_done_content(done_dir, dep_uuid))
    if kind is None:
        return "pending"
    if kind == "success":
        return "success"
    return "failed"


def compute_step_status(
    uuid: str,
    done_dir: str | Path,
    *,
    depends: list[str] | set[str] | None = None,
    running_uuids: set[str] | None = None,
    deferred_uuids: set[str] | None = None,
) -> CoreStepStatus:
    """Canonical English step status shared by issue_status and pipeline.task_status.

    Inputs: the step ``uuid``, the ``done_dir`` holding ``<done_dir>/<uuid>``
    markers, the step's ``depends`` uuids, and optional sets of running and
    deferred uuids.

    Returns a :class:`CoreStepStatus` member: ``success``, ``running``, ``deferred``, ``pending``,
    ``dep_failed``, ``cancelled``, ``skipped``, ``rejected``, ``empty_result``,
    ``engine_error``, ``failed_exit`` or ``other``.

    Priority:
    1. running_uuids (takes precedence over a stale done marker)
    2. done marker content
    3. deferred_uuids
    4. dependency outcomes → dep_failed | pending
    5. pending (ready / waiting without terminal dep failure)
    """
    done_path = Path(done_dir)
    running = running_uuids or set()

    if uuid in running:
        return CoreStepStatus.RUNNING

    done_status = _done_kind(read_done_content(done_path, uuid))
    if done_status is not None:
        return CoreStepStatus(done_status)

    if deferred_uuids and uuid in deferred_uuids:
        return CoreStepStatus.DEFERRED

    dep_list = list(depends) if depends else []
    if dep_list:
        any_failed = False
        any_unsatisfied = False
        for dep in dep_list:
            outcome = _dep_outcome(done_path, str(dep), running_uuids=running)
            if outcome == "failed":
                any_failed = True
            elif outcome != "success":
                any_unsatisfied = True
        if any_failed:
            return CoreStepStatus.DEP_FAILED
        if any_unsatisfied:
            return CoreStepStatus.PENDING

    return CoreStepStatus.PENDING


def _to_issue_status_value(core_status: str) -> IssueStepStatus:
    if core_status in _ISSUE_STATUS_VALUES:
        return IssueStepStatus(core_status)
    if core_status in _COLLAPSE_TO_FAILED:
        return IssueStepStatus.FAILED
    if core_status == "deferred":
        return IssueStepStatus.PENDING
    return IssueStepStatus.FAILED


def to_recover_status(core_status: str) -> str:
    """Coarsen a :func:`compute_step_status` value to RecoverStepInfo vocabulary.

    Mapping: ``success`` -> ``success``; ``running`` -> ``running``;
    ``pending`` and ``deferred`` -> ``pending``; every other value -> ``failed``.
    """
    if core_status == "success":
        return "success"
    if core_status == "running":
        return "running"
    if core_status == "pending" or core_status == "deferred":
        return "pending"
    return "failed"


def _propagate_dep_failed(records: list[_StepRecord]) -> None:
    """Mark pending steps as dep_failed when any in-graph dependency is terminal."""
    by_uuid = {rec.uuid: rec for rec in records}
    changed = True
    while changed:
        changed = False
        for rec in records:
            if rec.status != "pending":
                continue
            for dep in rec.depends:
                dep_rec = by_uuid.get(dep)
                if dep_rec is not None and dep_rec.status in _TERMINAL_FAILURE:
                    rec.status = CoreStepStatus.DEP_FAILED
                    changed = True
                    break


def _step_records_from_rows(
    rows: list[dict],
    *,
    done_dir: str | Path,
    running_uuids: set[str] | None,
) -> list[_StepRecord]:
    """Build status-annotated step records from current-generation rows."""
    running = running_uuids or set()
    done_path = Path(done_dir)
    step_records: list[_StepRecord] = []
    for rec in rows:
        uuid = str(rec["uuid"])
        annotations = rec.get("annotations") or {}
        step_name = str(annotations.get("step_name") or uuid)
        depends = [str(d) for d in rec.get("depends", [])]
        result_path = rec.get("result_path") or None
        if result_path is not None:
            result_path = str(result_path)
        status = compute_step_status(
            uuid,
            done_path,
            depends=depends,
            running_uuids=running,
        )
        step_records.append(
            _StepRecord(
                uuid=uuid,
                step_name=step_name,
                depends=depends,
                command=str(rec.get("command", "")),
                result_path=result_path,
                status=status,
            )
        )
    _propagate_dep_failed(step_records)
    return step_records


def read_step_records(
    *,
    state_dir: str | Path,
    exec_jsonl_path: str | Path,
    workflow_name: str,
    handler_name: str,
    issue_number: int,
    done_dir: str | Path,
    running_uuids: set[str] | None = None,
) -> tuple[int, str, list[_StepRecord]]:
    """Load current-generation step records and attach core status.

    Returns ``(generation, idempotency_key, records)`` for the current
    generation of ``workflow_name`` x ``handler_name`` x ``issue_number``.
    Each record has ``uuid``, ``step_name``, ``depends``, ``command``,
    ``result_path`` and ``status``, where ``status`` is a
    :func:`compute_step_status` value. A ``pending`` step whose in-graph
    dependency ended in a terminal non-success state becomes ``dep_failed``.

    Shared by ``issue_status`` and ``dag.recover.plan_recover``.
    """
    generation = exec_jsonl.get_generation(
        state_dir, workflow_name, handler_name, issue_number,
    )
    idempotency_key = exec_jsonl.build_idempotency_key(
        workflow_name, handler_name, issue_number, generation,
    )
    records = exec_jsonl.find_records_by_idempotency_key(
        Path(exec_jsonl_path), idempotency_key,
    )
    step_records = _step_records_from_rows(
        records, done_dir=done_dir, running_uuids=running_uuids,
    )
    return generation, idempotency_key, step_records


def _parse_started_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _elapsed_since(started_at: str, *, now: datetime | None = None) -> float | None:
    started = _parse_started_at(started_at)
    if started is None:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return max(0.0, (current - started).total_seconds())


def _read_running_payload(running_dir: Path, uuid: str) -> dict | None:
    path = running_dir / f"{uuid}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _timing_from_audit(
    audit_path: Path,
    uuid: str,
) -> tuple[str | None, float | None]:
    events = audit_query.read_task_exit_events(audit_path, uuid=uuid)
    if not events:
        return None, None
    latest = events[-1]
    elapsed = latest.get("elapsed_sec")
    elapsed_f: float | None
    if isinstance(elapsed, (int, float)):
        elapsed_f = float(elapsed)
    else:
        elapsed_f = None
    started_at: str | None = None
    # Prefer an explicit started_at if present; otherwise derive from timestamp - elapsed.
    raw_started = latest.get("started_at")
    if isinstance(raw_started, str):
        started_at = raw_started
    elif elapsed_f is not None:
        ts = latest.get("timestamp")
        if isinstance(ts, str):
            ended = _parse_started_at(ts)
            if ended is not None:
                if ended.tzinfo is None:
                    ended = ended.replace(tzinfo=timezone.utc)
                started_at = record_epoch(ended.timestamp() - elapsed_f)
    return started_at, elapsed_f


def _issue_status_from_records(
    generation: int,
    records: list[_StepRecord],
    *,
    done_dir: str | Path,
    running_uuids: set[str] | None,
    audit_path: str | Path | None,
    running_dir: str | Path | None,
) -> IssueStatus:
    """Turn step records into an IssueStatus (shared by issue_status and issue_statuses)."""
    done_path = Path(done_dir)
    running = running_uuids or set()
    run_dir = Path(running_dir) if running_dir is not None else None
    audit = Path(audit_path) if audit_path is not None else None

    steps: list[StepStatus] = []
    orphan_uuids: list[str] = []
    any_running = False

    for rec in records:
        status = _to_issue_status_value(rec.status)
        if status == "running":
            any_running = True

        started_at: str | None = None
        elapsed_sec: float | None = None

        if status == "running" and run_dir is not None:
            payload = _read_running_payload(run_dir, rec.uuid)
            if payload is not None:
                raw_started = payload.get("started_at")
                if isinstance(raw_started, str):
                    started_at = raw_started
                    elapsed_sec = _elapsed_since(raw_started)
        elif status != "pending" and audit is not None:
            started_at, elapsed_sec = _timing_from_audit(audit, rec.uuid)

        if (
            status == "pending"
            and rec.uuid not in running
            and read_done_content(done_path, rec.uuid) is None
            and all(dep_succeeded(done_path, dep) for dep in rec.depends)
        ):
            orphan_uuids.append(rec.uuid)

        done_raw = read_done_content(done_path, rec.uuid)
        done_value, failure_class, cause, retry_policy = _step_done_metadata(
            done_raw,
            status=status,
        )

        blocked_by: str | None = None
        if status == "pending" and rec.uuid not in running:
            gate = read_exclusive_gate(Path(done_dir).parent)
            if gate is not None:
                gate_uuid, _ = gate
                if rec.uuid != gate_uuid:
                    blocked_by = gate_uuid

        steps.append(
            StepStatus(
                uuid=rec.uuid,
                step_name=rec.step_name,
                depends=list(rec.depends),
                status=status,
                started_at=started_at,
                elapsed_sec=elapsed_sec,
                result_path=rec.result_path,
                done_value=done_value,
                failure_class=failure_class,
                cause=cause,
                retry_policy=retry_policy,
                blocked_by=blocked_by,
            )
        )

    return IssueStatus(
        generation=generation,
        steps=steps,
        running=any_running,
        orphan_uuids=orphan_uuids,
    )


def issue_status(
    issue_number: int,
    *,
    handler: str | None = None,
    workflow: str | None = None,
    exec_jsonl_path: str | Path,
    state_dir: str | Path,
    done_dir: str | Path,
    running_uuids: set[str] | None = None,
    audit_path: str | Path | None = None,
    running_dir: str | Path | None = None,
) -> IssueStatus:
    """Return the current Issue × handler DAG status.

    ``handler`` and ``workflow`` are required to resolve the idempotency key /
    generation (same convention as ``plan_recover``).
    """
    if not handler or not workflow:
        raise ConfigError(
            "handler and workflow are required for issue_status()",
            code="STATUS_INPUT_INVALID",
            hint="pass both handler= and workflow= to issue_status()",
        )

    generation, _key, records = read_step_records(
        state_dir=state_dir,
        exec_jsonl_path=exec_jsonl_path,
        workflow_name=workflow,
        handler_name=handler,
        issue_number=issue_number,
        done_dir=done_dir,
        running_uuids=running_uuids,
    )

    return _issue_status_from_records(
        generation,
        records,
        done_dir=done_dir,
        running_uuids=running_uuids,
        audit_path=audit_path,
        running_dir=running_dir,
    )


def issue_statuses(
    *,
    workflow: str,
    exec_jsonl_path: str | Path,
    state_dir: str | Path,
    done_dir: str | Path,
    running_uuids: set[str] | None = None,
    audit_path: str | Path | None = None,
    running_dir: str | Path | None = None,
) -> dict[tuple[str, int], IssueStatus]:
    """Return the current status of every Issue x handler in ``workflow``.

    The key is ``(handler, issue_number)``, sorted; each value equals
    ``issue_status`` for that pair. ``exec_jsonl_path`` is read once.
    """
    rows, _skipped = read_jsonl(exec_jsonl_path)
    pairs: set[tuple[str, int]] = set()
    for row in rows:
        raw_key = row.get("idempotency_key")
        if not isinstance(raw_key, str):
            continue
        parsed = parse_idempotency_key(raw_key)
        if parsed is None or parsed[0] != workflow:
            continue
        pairs.add((parsed[1], parsed[2]))

    result: dict[tuple[str, int], IssueStatus] = {}
    for handler, issue_number in sorted(pairs):
        generation = exec_jsonl.get_generation(
            state_dir, workflow, handler, issue_number,
        )
        key = exec_jsonl.build_idempotency_key(
            workflow, handler, issue_number, generation,
        )
        by_uuid: dict[str, dict] = {}
        for row in rows:
            if row.get("idempotency_key") != key:
                continue
            uuid = row.get("uuid")
            if not uuid:
                continue
            by_uuid[str(uuid)] = row
        records = _step_records_from_rows(
            list(by_uuid.values()),
            done_dir=done_dir,
            running_uuids=running_uuids,
        )
        result[(handler, issue_number)] = _issue_status_from_records(
            generation,
            records,
            done_dir=done_dir,
            running_uuids=running_uuids,
            audit_path=audit_path,
            running_dir=running_dir,
        )
    return result


def running_tasks(running_dir: str | Path) -> list[RunningTask]:
    """Return RunningTask list from ``running_dir/*.json`` markers."""
    directory = Path(running_dir)
    if not directory.is_dir():
        return []

    tasks: list[RunningTask] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.debug("skip unreadable running marker (repair or remove): %s", path)
            continue
        if not isinstance(data, dict):
            continue
        started_at = data.get("started_at")
        if not isinstance(started_at, str) or not started_at:
            continue
        elapsed = _elapsed_since(started_at)
        if elapsed is None:
            continue
        engine = data.get("engine")
        engine_s = engine if isinstance(engine, str) and engine else None
        pid_raw = data.get("pid")
        pid = pid_raw if isinstance(pid_raw, int) else None
        tasks.append(
            RunningTask(
                uuid=path.stem,
                started_at=started_at,
                elapsed_sec=elapsed,
                engine=engine_s,
                pid=pid,
            )
        )
    return tasks
