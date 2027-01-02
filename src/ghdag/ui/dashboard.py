"""audit.jsonl and metrics.jsonl aggregation logic for the ghdag Web UI dashboard."""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from ghdag.config.project import resolve_settings
from ghdag.core.timefmt import record_epoch_local
from ghdag.io.audit_query import read_task_exit_events
from ghdag.metrics.parsers import numeric_or_zero
from ghdag.metrics.recorder import _MetricsLines

__all__ = [
    "aggregate_task_status",
    "aggregate_token_usage",
    "aggregate_cb_firing",
    "resolve_audit_path",
]

_TASK_EXIT_EVENT_TYPES = frozenset({
    "task_complete",
    "task_failed",
    "task_rejected",
    "task_empty_result",
    "task_dep_failed",
    "task_cancelled",
    "task_skipped_by_upstream",
})

_DEFAULT_SINCE_SEC = 86400.0
_DEFAULT_WINDOW_MINUTES = 60

_TOKEN_COST_FIELDS = (
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
)


def resolve_audit_path(repo_root: Path) -> Path:
    """Return audit.jsonl from env, ``.ghdag/config.yml`` audit_path, or repo jobs/."""
    settings_audit = resolve_settings().audit_path
    if settings_audit:
        return Path(settings_audit)
    return repo_root / "jobs" / "audit.jsonl"


def _parse_timestamp_epoch(ts_str: str | None) -> float | None:
    if ts_str is None:
        return None
    try:
        return datetime.fromisoformat(ts_str).timestamp()
    except ValueError:
        return None


def aggregate_task_status(
    audit_path: Path,
    *,
    since_sec: float = _DEFAULT_SINCE_SEC,
) -> dict:
    """Count task exit events in the period by status and by failure_class."""
    now = time.time()
    since_epoch = now - since_sec
    events = read_task_exit_events(audit_path, since=since_epoch)

    by_status: dict[str, int] = defaultdict(int)
    by_failure_class: dict[str, int] = defaultdict(int)
    total = 0

    for event in events:
        if event.get("event_type") not in _TASK_EXIT_EVENT_TYPES:
            continue
        total += 1
        status = event.get("status")
        if status is not None:
            by_status[str(status)] += 1
        failure_class = event.get("failure_class")
        if failure_class is not None:
            by_failure_class[str(failure_class)] += 1

    return {
        "total": total,
        "by_status": dict(by_status),
        "by_failure_class": dict(by_failure_class),
        "period_start": record_epoch_local(since_epoch),
        "period_end": record_epoch_local(now),
    }


def _metrics_row_problem(row: dict, since_epoch: float) -> tuple[bool, str | None]:
    """Return ``(use_row, broken_reason)``; a row skipped silently is not broken."""
    if "uuid" not in row:
        return False, None
    if not isinstance(row["uuid"], str):
        return False, "uuid is not a string"
    if "finished_at" not in row:
        return False, None
    finished_at = row["finished_at"]
    if isinstance(finished_at, bool) or not isinstance(finished_at, (int, float)):
        return False, "finished_at is not a number"
    if finished_at < since_epoch:
        return False, None
    return bool(row.get("correlation_id")), None


def aggregate_token_usage(
    metrics_path: Path,
    *,
    since_sec: float = _DEFAULT_SINCE_SEC,
) -> dict:
    """Aggregate cost and token breakdown per correlation_id from metrics.jsonl."""
    if not metrics_path.is_file():
        return {"by_correlation": []}

    now = time.time()
    since_epoch = now - since_sec
    sums: dict[str, dict[str, float]] = defaultdict(
        lambda: {field: 0.0 for field in _TOKEN_COST_FIELDS},
    )
    task_counts: dict[str, int] = defaultdict(int)

    lines = _MetricsLines(metrics_path)
    for lineno, row in lines.rows():
        use_row, problem = _metrics_row_problem(row, since_epoch)
        if problem is not None:
            lines.reject(lineno, problem)
            continue
        if not use_row:
            continue
        cid = str(row["correlation_id"])
        bucket = sums[cid]
        for field in _TOKEN_COST_FIELDS:
            bucket[field] += numeric_or_zero(row.get(field))
        task_counts[cid] += 1
    lines.report()

    sorted_items = sorted(
        sums.items(),
        key=lambda item: (-item[1]["cost_usd"], item[0]),
    )
    by_correlation = [
        {
            "correlation_id": cid,
            "task_count": task_counts[cid],
            "cost_usd": bucket["cost_usd"],
            "input_tokens": int(bucket["input_tokens"]),
            "output_tokens": int(bucket["output_tokens"]),
            "cache_read_tokens": int(bucket["cache_read_tokens"]),
            "cache_creation_tokens": int(bucket["cache_creation_tokens"]),
        }
        for cid, bucket in sorted_items
    ]

    return {"by_correlation": by_correlation}


def aggregate_cb_firing(
    audit_path: Path,
    *,
    since_sec: float = _DEFAULT_SINCE_SEC,
    window_minutes: int = _DEFAULT_WINDOW_MINUTES,
) -> dict:
    """Count failures per failure_class in fixed time windows."""
    now = time.time()
    period_start = now - since_sec
    window_sec = window_minutes * 60
    events = read_task_exit_events(audit_path, since=period_start)

    failure_events = [
        event for event in events
        if event.get("failure_class") is not None
    ]

    windows: list[dict] = []
    if window_sec > 0:
        current = period_start
        while current < now:
            window_end = min(current + window_sec, now)
            windows.append({
                "start": record_epoch_local(current),
                "end": record_epoch_local(window_end),
                "failure_count": 0,
                "failure_classes": {},
            })
            current = window_end

    for event in failure_events:
        ts_epoch = _parse_timestamp_epoch(event.get("timestamp"))
        if ts_epoch is None:
            continue
        failure_class = str(event["failure_class"])
        for window in windows:
            w_start = datetime.fromisoformat(window["start"]).timestamp()
            w_end = datetime.fromisoformat(window["end"]).timestamp()
            if w_start <= ts_epoch < w_end:
                window["failure_count"] += 1
                classes = window["failure_classes"]
                classes[failure_class] = classes.get(failure_class, 0) + 1
                break

    return {
        "windows": windows,
        "total_failures": len(failure_events),
    }
