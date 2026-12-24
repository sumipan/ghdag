"""Tests for public audit, metrics, and quota JSONL readers."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import ghdag.io
import ghdag.metrics
import ghdag.quota
import ghdag.status
from ghdag.core.models.metrics import QuotaWindow, TaskMetrics
from ghdag.io import _rotate
from ghdag.io.audit import write_rate_limit_audit
from ghdag.metrics.recorder import MetricsRecorder
from ghdag.quota import TaskQuotaViewGate, read_quota_reports


_GHP_TOKEN = "ghp_" + ("a" * 36)


def test_append_audit_record_redacts_and_rotates(tmp_path, monkeypatch):
    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_text("x" * 64)
    monkeypatch.setattr(_rotate, "_MAX_AUDIT_BYTES", 32)

    ghdag.io.append_audit_record(
        audit_path,
        {"event_type": "secret_probe", "value": _GHP_TOKEN},
    )

    rotated = list(tmp_path.glob("audit.*.jsonl"))
    assert len(rotated) == 1
    assert rotated[0].read_text(encoding="utf-8") == "x" * 64
    line = audit_path.read_text(encoding="utf-8").strip()
    rec = json.loads(line)
    assert "[REDACTED:" in rec["value"]
    assert _GHP_TOKEN not in line


def test_read_audit_records_order_filter_and_missing(tmp_path):
    assert ghdag.io.read_audit_records(tmp_path / "missing.jsonl") == []

    rotated = tmp_path / "audit.2020-01-01T00-00-00.jsonl"
    rotated.write_text(
        '{"event_type": "older", "n": 1}\nnot json\n[1,2]\n',
        encoding="utf-8",
    )
    current = tmp_path / "audit.jsonl"
    current.write_text('{"event_type": "newer", "n": 2}\n', encoding="utf-8")

    all_rows = ghdag.io.read_audit_records(current)
    assert [r["n"] for r in all_rows] == [1, 2]

    filtered = ghdag.io.read_audit_records(current, event_type="older")
    assert filtered == [{"event_type": "older", "n": 1}]


def test_read_latest_rate_limit(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    assert ghdag.io.read_latest_rate_limit(audit_path) is None

    write_rate_limit_audit(
        audit_path,
        remaining=10,
        limit=100,
        reset=1,
        used=90,
        correlation_id="c1",
        tz_name="UTC",
    )
    write_rate_limit_audit(
        audit_path,
        remaining=5,
        limit=100,
        reset=2,
        used=95,
        correlation_id="c2",
        tz_name="UTC",
    )

    snap = ghdag.io.read_latest_rate_limit(audit_path)
    assert snap is not None
    assert snap.remaining == 5
    assert snap.limit == 100
    assert snap.reset == 2
    assert snap.used == 95
    assert snap.correlation_id == "c2"
    assert snap.observed_at.tzinfo is not None


def test_read_metrics_records(tmp_path):
    metrics_path = tmp_path / "metrics.jsonl"
    rec = MetricsRecorder(metrics_path)
    metrics = TaskMetrics(
        uuid="u1",
        engine="claude",
        model="m",
        wall_time_sec=1.5,
        token_count=42,
        status="ok",
        started_at=10.0,
        finished_at=11.5,
        correlation_id="corr",
        additional_tags={"tag_a": "va"},
    )
    rec.record(metrics)
    rec.append_record({"a": 1})

    rows = ghdag.metrics.read_metrics_records(metrics_path)
    assert len(rows) == 1
    row = rows[0]
    assert row.uuid == "u1"
    assert row.engine == "claude"
    assert row.model == "m"
    assert row.status == "ok"
    assert row.wall_time_sec == 1.5
    assert row.started_at == 10.0
    assert row.finished_at == 11.5
    assert row.token_count == 42
    assert row.correlation_id == "corr"
    assert row.additional_tags == {"tag_a": "va"}


def test_read_quota_reports(tmp_path):
    view_path = tmp_path / "node.quota-view.json"
    view_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "engines": {},
                "draining_engines": {},
                "running_tasks": {},
                "auth_strikes": {},
            },
        ),
        encoding="utf-8",
    )
    gate = TaskQuotaViewGate(tmp_path / "quota-gate.json", view_path=view_path)
    reports_path = tmp_path / "node.quota-reports.jsonl"

    observed = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    gate.report(engine="claude", status="paused", observed_at=observed, reason="budget")
    gate.observe(
        engine="claude",
        windows=[
            QuotaWindow(
                window_minutes=60,
                used_percent=50.0,
                resets_at=observed,
            ),
        ],
        observed_at=observed,
    )
    reports_path.write_text(
        reports_path.read_text(encoding="utf-8") + "not valid json\n",
        encoding="utf-8",
    )

    lines = read_quota_reports(reports_path)
    assert len(lines) == 2
    assert lines[0].op == "report"
    assert lines[0].engine == "claude"
    assert lines[0].observed_at == observed
    assert lines[0].fields["status"] == "paused"
    assert lines[1].op == "observe"
    assert lines[1].engine == "claude"
    assert lines[1].observed_at == observed
    assert lines[1].fields["windows"][0]["window_minutes"] == 60


def test_read_quota_reports_unparsable_observed_at(tmp_path):
    reports_path = tmp_path / "reports.jsonl"
    reports_path.write_text(
        '{"op":"report","observed_at":"garbage","engine":"claude"}\n',
        encoding="utf-8",
    )
    lines = read_quota_reports(reports_path)
    assert len(lines) == 1
    assert lines[0].op == "report"
    assert lines[0].observed_at is None


def test_public_exports() -> None:
    for name in (
        "append_audit_record",
        "read_audit_records",
        "read_latest_rate_limit",
        "RateLimitSnapshot",
    ):
        assert name in ghdag.io.__all__
    assert "read_metrics_records" in ghdag.metrics.__all__
    assert "running_tasks" in ghdag.status.__all__
    for name in ("QuotaReportLine", "read_quota_reports"):
        assert name in ghdag.quota.__all__