"""MetricsRecorder: JSONL append with fcntl exclusive lock."""

from __future__ import annotations

import logging
import traceback
from dataclasses import fields
from numbers import Real
from pathlib import Path
from typing import Any, Iterator

from ghdag.core.models.metrics import FailureClass, TaskMetrics
from ghdag.io import audit_query as _audit_query
from ghdag.io.atomic import append_jsonl
from ghdag.io.audit import epoch_ts

logger = logging.getLogger(__name__)

_TASK_METRICS_FIELD_NAMES = frozenset(f.name for f in fields(TaskMetrics))
_RECORD_SKIP_KEYS = frozenset({"timestamp"})


def _is_number(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool)


class _MetricsLines:
    """The one reader of ``metrics.jsonl`` lines: decoding, counting, reporting."""

    def __init__(self, path: Path) -> None:
        self._tally = _audit_query._UnreadableLines(path)
        self._line = ""

    def rows(self) -> Iterator[tuple[int, dict[str, Any]]]:
        for lineno, line, row in _audit_query._iter_json_objects(
            self._tally.path, self._tally,
        ):
            self._line = line
            yield lineno, row

    def reject(self, lineno: int, reason: str) -> None:
        self._tally.skip(lineno, reason, self._line)

    def report(self) -> None:
        _audit_query._report_unreadable(self._tally, logger)


def read_metrics_records(path: str | Path) -> list[TaskMetrics]:
    """Read task metric rows from a metrics JSONL file."""
    metrics_path = Path(path)
    if not metrics_path.is_file():
        return []

    results: list[TaskMetrics] = []
    lines = _MetricsLines(metrics_path)
    for lineno, data in lines.rows():
        uuid = data.get("uuid")
        status = data.get("status")
        if not isinstance(uuid, str) or not isinstance(status, str):
            lines.reject(lineno, "uuid or status is not a string")
            continue
        wall_time_sec = data.get("wall_time_sec")
        started_at = data.get("started_at")
        finished_at = data.get("finished_at")
        if not all(_is_number(v) for v in (wall_time_sec, started_at, finished_at)):
            lines.reject(
                lineno, "wall_time_sec, started_at or finished_at is not a number",
            )
            continue

        field_values: dict[str, object] = {}
        for name in _TASK_METRICS_FIELD_NAMES:
            if name == "additional_tags":
                continue
            if name in data:
                field_values[name] = data[name]

        fc_raw = field_values.get("failure_class")
        failure_class = None
        if fc_raw is not None:
            if isinstance(fc_raw, str):
                try:
                    failure_class = FailureClass[fc_raw]
                except KeyError:
                    failure_class = None
            else:
                failure_class = None
            field_values["failure_class"] = failure_class

        extra: dict[str, str] = {}
        for key, value in data.items():
            if key in _TASK_METRICS_FIELD_NAMES or key in _RECORD_SKIP_KEYS:
                continue
            if isinstance(value, str):
                extra[key] = value

        try:
            results.append(
                TaskMetrics(
                    uuid=uuid,
                    engine=field_values.get("engine"),  # type: ignore[arg-type]
                    model=field_values.get("model"),  # type: ignore[arg-type]
                    wall_time_sec=float(wall_time_sec),  # type: ignore[arg-type]
                    token_count=field_values.get("token_count"),  # type: ignore[arg-type]
                    status=status,
                    started_at=float(started_at),  # type: ignore[arg-type]
                    finished_at=float(finished_at),  # type: ignore[arg-type]
                    correlation_id=field_values.get("correlation_id"),  # type: ignore[arg-type]
                    failure_class=failure_class,
                    failure_class_reason=field_values.get("failure_class_reason"),  # type: ignore[arg-type]
                    request_id=field_values.get("request_id"),  # type: ignore[arg-type]
                    cost_usd=field_values.get("cost_usd"),  # type: ignore[arg-type]
                    cache_read_tokens=field_values.get("cache_read_tokens"),  # type: ignore[arg-type]
                    cache_creation_tokens=field_values.get("cache_creation_tokens"),  # type: ignore[arg-type]
                    additional_tags=extra or None,
                    stderr_path=field_values.get("stderr_path"),  # type: ignore[arg-type]
                    input_tokens=field_values.get("input_tokens"),  # type: ignore[arg-type]
                    output_tokens=field_values.get("output_tokens"),  # type: ignore[arg-type]
                    num_turns=field_values.get("num_turns"),  # type: ignore[arg-type]
                    session_id=field_values.get("session_id"),  # type: ignore[arg-type]
                    token_count_version=field_values.get("token_count_version"),  # type: ignore[arg-type]
                ),
            )
        except (TypeError, ValueError) as exc:
            lines.reject(lineno, f"TaskMetrics rejected the row: {exc}")
            continue
    lines.report()
    return results


class MetricsRecorder:
    def __init__(self, output_path: str | Path, *, tz_name: str = "UTC") -> None:
        self._output_path = Path(output_path)
        self._tz_name = tz_name

    def _report_failure(self, message: str) -> None:
        logger.warning("%s; check the metrics file path and permissions", message)
        error_log = Path(str(self._output_path) + ".errors.log")
        try:
            with open(error_log, "a", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except OSError as exc:
            logger.error("MetricsRecorder: failed to write error log %s: %s", error_log, exc)

    def append_record(self, record: dict) -> None:
        """Append one pre-built JSON object as a line (same locking as :meth:`record`)."""
        try:
            append_jsonl(self._output_path, record)
        except Exception as exc:
            self._report_failure(
                f"MetricsRecorder: failed to append record to {self._output_path}: {exc}",
            )

    def record(self, metrics: TaskMetrics) -> None:
        """Append one JSONL line (exclusive lock via fcntl.LOCK_EX). Exceptions are caught internally."""
        try:
            self._write(metrics)
        except Exception as exc:
            self._report_failure(
                f"MetricsRecorder: failed to record metrics for {metrics.uuid} to {self._output_path}: {exc}",
            )

    def _write(self, metrics: TaskMetrics) -> None:
        timestamp = epoch_ts(metrics.finished_at, self._tz_name)
        record = {
            "uuid": metrics.uuid,
            "engine": metrics.engine,
            "model": metrics.model,
            "wall_time_sec": metrics.wall_time_sec,
            "token_count": metrics.token_count,
            "status": metrics.status,
            "started_at": metrics.started_at,
            "finished_at": metrics.finished_at,
            "timestamp": timestamp,
            "cost_usd": metrics.cost_usd,
            "cache_read_tokens": metrics.cache_read_tokens,
            "cache_creation_tokens": metrics.cache_creation_tokens,
            "input_tokens": metrics.input_tokens,
            "output_tokens": metrics.output_tokens,
            "num_turns": metrics.num_turns,
            "session_id": metrics.session_id,
        }
        if metrics.token_count_version is not None:
            record["token_count_version"] = metrics.token_count_version
        if metrics.correlation_id is not None:
            record["correlation_id"] = metrics.correlation_id
        if metrics.additional_tags is not None:
            record.update(metrics.additional_tags)
        append_jsonl(self._output_path, record)
