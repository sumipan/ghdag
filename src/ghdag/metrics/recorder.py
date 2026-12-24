"""MetricsRecorder: JSONL append with fcntl exclusive lock."""

from __future__ import annotations

import fcntl
import json
import logging
import traceback
from pathlib import Path

from ghdag.core.models.metrics import TaskMetrics
from ghdag.io.audit import epoch_ts

logger = logging.getLogger(__name__)


class MetricsRecorder:
    def __init__(self, output_path: str | Path, *, tz_name: str = "UTC") -> None:
        self._output_path = Path(output_path)
        self._tz_name = tz_name

    def _report_failure(self, message: str) -> None:
        logger.warning("%s", message)
        error_log = Path(str(self._output_path) + ".errors.log")
        try:
            with open(error_log, "a", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except OSError as exc:
            logger.error("MetricsRecorder: failed to write error log %s: %s", error_log, exc)

    def append_record(self, record: dict) -> None:
        """Append one pre-built JSON object as a line (same locking as :meth:`record`)."""
        try:
            line = json.dumps(record, ensure_ascii=False) + "\n"
            with open(self._output_path, "a", encoding="utf-8") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                try:
                    f.write(line)
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)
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
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(self._output_path, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(line)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
