"""Every audit record gets a UTC ``timestamp``."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.core.models.metrics import FailureClass, TaskMetrics
from ghdag.dag._node_state import NodeState
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.models import Task
from ghdag.io.audit import (
    AuditContext,
    append_audit_record,
    file_ts,
    write_audit_log,
    write_exec_line_skipped_audit,
    write_llm_audit_log,
    write_llm_inference_audit,
    write_quarantine_audit,
    write_rate_limit_audit,
    write_repair_turn_audit,
    write_task_exit_audit,
    write_task_redo_audit,
    write_task_retry_audit,
    write_task_skipped_by_upstream_audit,
    write_workflow_load_failed_audit,
)
from ghdag.io.audit_query import read_task_exit_events
from ghdag.metrics.recorder import MetricsRecorder

ORIGIN = ["host", "os_user", "ghdag_version"]
TZ_NAMES = ["UTC", "Europe/Paris", None]


def _lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


def _is_utc(value: str) -> bool:
    dt = datetime.fromisoformat(value)
    return dt.utcoffset() == timedelta(0)


def test_no_timestamp_gets_utc_now(tmp_path):
    p = tmp_path / "audit.jsonl"
    append_audit_record(p, {"event_type": "md_write", "schema_version": 1})
    rec = _lines(p)[0]
    assert _is_utc(rec["timestamp"])
    assert list(rec) == ["event_type", "schema_version", "timestamp", *ORIGIN]


def test_offset_timestamp_converted_and_instant_kept(tmp_path):
    p = tmp_path / "audit.jsonl"
    record = {"timestamp": "2024-01-02T12:00:00+09:00", "event_type": "md_write", "schema_version": 1}
    append_audit_record(p, record)
    rec = _lines(p)[0]
    assert _is_utc(rec["timestamp"])
    assert datetime.fromisoformat(rec["timestamp"]) == datetime.fromisoformat(
        "2024-01-02T12:00:00+09:00"
    )
    assert list(rec) == ["timestamp", "event_type", "schema_version", *ORIGIN]
    assert record["timestamp"] == "2024-01-02T12:00:00+09:00"


def test_observed_at_only(tmp_path):
    p = tmp_path / "audit.jsonl"
    record = {"event_type": "md_write", "schema_version": 1, "observed_at": "2024-01-02T12:00:00+09:00"}
    append_audit_record(p, record)
    rec = _lines(p)[0]
    assert rec["observed_at"] == "2024-01-02T12:00:00+09:00"
    assert _is_utc(rec["timestamp"])
    assert rec["timestamp"] == "2024-01-02T03:00:00+00:00"
    assert "timestamp" not in record


@pytest.mark.parametrize("bad", ["not a date", "2024-01-02T12:00:00", 5, None])
def test_unusable_timestamp_falls_back(tmp_path, bad):
    p = tmp_path / "audit.jsonl"
    append_audit_record(
        p, {"event_type": "md_write", "schema_version": 1, "timestamp": bad, "observed_at": "2024-01-02T03:00:00+00:00"}
    )
    assert _lines(p)[0]["timestamp"] == "2024-01-02T03:00:00+00:00"


def _writers(p: Path, tz):
    write_audit_log(
        p, task_uuids=["u"], exec_lines_count=1, context=AuditContext(), tz_name=tz
    )
    write_llm_inference_audit(
        p, prompt_hash="h", latency_ms=1.0, engine="e", model="m", tz_name=tz
    )
    write_llm_audit_log(p, engine="e", model="m", exit_code=0, tz_name=tz)
    write_task_exit_audit(p, event_type="task_started", uuid="u", status="running", tz_name=tz)
    write_rate_limit_audit(p, remaining=1, limit=2, reset=3, tz_name=tz)
    write_task_retry_audit(
        p, uuid="u", attempt=1, failure_class=FailureClass.REJECTED, tz_name=tz
    )
    write_task_redo_audit(
        p, uuid="u", attempt=1, max_redo=2, range_uuids=["a"], reason_path=None, tz_name=tz
    )
    write_quarantine_audit(p, engine="e", action="add", tz_name=tz)
    write_exec_line_skipped_audit(
        p, file="f", line=1, code="c", message="m", head="h", tz_name=tz
    )
    write_task_skipped_by_upstream_audit(
        p, uuid="u", source_uuid="s", reason="r", tz_name=tz
    )
    write_workflow_load_failed_audit(
        p, file="f", workflow=None, code="c", message="m", hint=None, tz_name=tz
    )
    write_repair_turn_audit(
        p, uuid="u", engine="e", turn=1, code="c", message="m", tz_name=tz
    )


@pytest.mark.parametrize("tz", TZ_NAMES)
def test_public_writers_write_utc(tmp_path, tz):
    p = tmp_path / "audit.jsonl"
    _writers(p, tz)
    recs = _lines(p)
    assert len(recs) == 12
    assert all(_is_utc(r["timestamp"]) for r in recs)


def _metrics() -> TaskMetrics:
    return TaskMetrics(
        uuid="u", engine="e", model="m", wall_time_sec=1.0, token_count=1,
        status="success", started_at=1.0, finished_at=2.0,
    )


@pytest.mark.parametrize("tz", TZ_NAMES)
def test_audit_hooks_write_utc(tmp_path, tz):
    p = tmp_path / "audit.jsonl"
    hooks = AuditHooks(audit_path=p, tz_name=tz)
    task = Task(uuid="u", command="echo")
    m = _metrics()
    hooks.on_task_start("u", task)
    hooks.on_task_success("u", task, m)
    hooks.on_task_failure("u", task, 1, "err", m)
    hooks.on_task_rejected("u", task, 0, True, m)
    hooks.on_task_dep_failed("u", task, "d")
    hooks.on_task_empty_result("u", task, "err", m)
    hooks.on_task_cancelled("u", task)
    hooks.on_task_skipped_by_upstream("u", task, "s", "r")
    recs = _lines(p)
    assert len(recs) == 8
    assert all(_is_utc(r["timestamp"]) for r in recs)


def test_node_unreachable_has_utc_timestamp(tmp_path):
    state = NodeState(tmp_path, lambda: 1_700_000_000.0, tmp_path / "audit.jsonl")
    state.mark_unreachable("c", "boom", task_uuid="u1")
    rec = _lines(tmp_path / "audit.jsonl")[-1]
    assert rec["event_type"] == "node_unreachable"
    assert _is_utc(rec["timestamp"])


def test_file_ts_and_metrics_keep_configured_zone(tmp_path):
    now = datetime(2024, 1, 2, 0, 30, 0, tzinfo=timezone.utc)
    assert file_ts("Asia/Tokyo", now) == "20240102093000"
    out = tmp_path / "metrics.jsonl"
    MetricsRecorder(out, tz_name="Asia/Tokyo").record(_metrics())
    assert _lines(out)[0]["timestamp"].endswith("+09:00")


def test_read_task_exit_events_since(tmp_path):
    p = tmp_path / "audit.jsonl"
    now = datetime.now(timezone.utc)
    append_audit_record(
        p,
        {
            "event_type": "task_waiting",
            "schema_version": 1,
            "uuid": "new",
            "observed_at": now.isoformat(),
        },
    )
    inside = (now - timedelta(minutes=1)).astimezone(timezone(timedelta(hours=9)))
    outside = (now - timedelta(hours=3)).astimezone(timezone(timedelta(hours=9)))
    with open(p, "a", encoding="utf-8") as f:
        for uuid, ts in (("in", inside), ("out", outside)):
            f.write(
                json.dumps(
                    {"event_type": "task_waiting", "uuid": uuid, "timestamp": ts.isoformat()}
                )
                + "\n"
            )
    since = (now - timedelta(hours=1)).timestamp()
    got = read_task_exit_events(p, event_type="task_waiting", since=since)
    assert [r["uuid"] for r in got] == ["new", "in"]
