"""Tests for failure windows, token sums and status counts in ghdag.ui.dashboard."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from ghdag.ui.dashboard import (
    aggregate_cb_firing,
    aggregate_task_status,
    aggregate_token_usage,
)

MIN = 60.0
HOUR = 3600.0


def _iso(ago_sec: float, now: float) -> str:
    return datetime.fromtimestamp(now - ago_sec, tz=timezone.utc).isoformat()


def _write_lines(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _span(window: dict) -> float:
    start = datetime.fromisoformat(window["start"]).timestamp()
    end = datetime.fromisoformat(window["end"]).timestamp()
    return end - start


def _audit_rows(now: float) -> list[str]:
    def row(ago, **kw):
        return json.dumps({"timestamp": _iso(ago, now), **kw})

    return [
        row(10 * MIN, event_type="task_failed", failure_class="TIMEOUT"),
        row(11 * MIN, event_type="task_failed", failure_class="QUOTA"),
        row(90 * MIN, event_type="task_failed", failure_class="TIMEOUT"),
        row(12 * MIN, event_type="task_complete", status="ok"),
        row(25 * HOUR, event_type="task_failed", failure_class="TIMEOUT"),
        "{not json",
        "",
    ]


def test_cb_firing_buckets_failures_into_windows(tmp_path):
    now = time.time()
    audit = tmp_path / "audit.jsonl"
    _write_lines(audit, _audit_rows(now))

    result = aggregate_cb_firing(audit, since_sec=3 * HOUR, window_minutes=60)

    assert result["total_failures"] == 3
    windows = result["windows"]
    assert _span(windows[0]) == 60 * MIN
    # 10/11 minutes ago fall in the newest window that has data; 90 minutes ago
    # is in an earlier one.
    with_data = [w for w in windows if w["failure_count"]]
    assert [w["failure_classes"] for w in with_data] == [
        {"TIMEOUT": 1},
        {"TIMEOUT": 1, "QUOTA": 1},
    ]
    assert sum(w["failure_count"] for w in windows) == 3


def test_cb_firing_zero_window_returns_no_windows(tmp_path):
    now = time.time()
    audit = tmp_path / "audit.jsonl"
    _write_lines(audit, _audit_rows(now))

    result = aggregate_cb_firing(audit, since_sec=3 * HOUR, window_minutes=0)

    assert result["windows"] == []
    assert result["total_failures"] == 3


def test_task_status_counts_only_task_exit_types(tmp_path):
    now = time.time()
    audit = tmp_path / "audit.jsonl"
    rows = [
        {"timestamp": _iso(10 * MIN, now), "event_type": "task_failed",
         "status": "failed", "failure_class": "TIMEOUT"},
        {"timestamp": _iso(11 * MIN, now), "event_type": "task_complete", "status": "ok"},
        {"timestamp": _iso(12 * MIN, now), "event_type": "task_start", "status": "ok"},
        {"timestamp": _iso(13 * MIN, now), "event_type": "other", "status": "ok",
         "failure_class": "QUOTA"},
    ]
    _write_lines(audit, [json.dumps(r) for r in rows])

    result = aggregate_task_status(audit, since_sec=HOUR)

    assert result["total"] == 2
    assert result["by_status"] == {"failed": 1, "ok": 1}
    assert result["by_failure_class"] == {"TIMEOUT": 1}


def _metric(now, ago, **kw):
    return {"uuid": "u", "finished_at": now - ago, "correlation_id": "c1", **kw}


def test_token_usage_sums_per_correlation_sorted_by_cost(tmp_path):
    now = time.time()
    metrics = tmp_path / "metrics.jsonl"
    rows = [
        _metric(now, 10 * MIN, cost_usd=1.5, input_tokens=10, output_tokens=20,
                cache_read_tokens=3, cache_creation_tokens=4),
        _metric(now, 20 * MIN, cost_usd=0.5, input_tokens=1, output_tokens=2),
        _metric(now, 30 * MIN, correlation_id="c2", cost_usd=5.0, input_tokens=7),
        # rows that must be skipped
        _metric(now, 10 * HOUR, cost_usd=100),
        {**_metric(now, MIN, cost_usd=100), "uuid": 5},
        {**_metric(now, MIN, cost_usd=100), "finished_at": "soon"},
        {"uuid": "u", "finished_at": now - MIN, "cost_usd": 100},
        [1, 2],
    ]
    lines = [json.dumps(r) for r in rows] + ["{broken", ""]
    _write_lines(metrics, lines)

    result = aggregate_token_usage(metrics, since_sec=HOUR * 2)

    assert result["by_correlation"] == [
        {"correlation_id": "c2", "task_count": 1, "cost_usd": 5.0,
         "input_tokens": 7, "output_tokens": 0,
         "cache_read_tokens": 0, "cache_creation_tokens": 0},
        {"correlation_id": "c1", "task_count": 2, "cost_usd": 2.0,
         "input_tokens": 11, "output_tokens": 22,
         "cache_read_tokens": 3, "cache_creation_tokens": 4},
    ]


def test_token_usage_missing_file(tmp_path):
    assert aggregate_token_usage(tmp_path / "none.jsonl") == {"by_correlation": []}
