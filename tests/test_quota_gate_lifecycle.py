"""Lifecycle tests for QuotaGate and the task quota view helpers."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.quota import (
    QuotaGate,
    apply_task_reports,
    build_task_view,
    read_quota_reports,
    task_quota,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


def mins(n: int) -> timedelta:
    return timedelta(minutes=n)


@pytest.fixture
def gate(tmp_path):
    return QuotaGate(tmp_path / "quota.json", audit_path=tmp_path / "gate-audit.jsonl")


def _strikes(gate, engine):
    return gate.read_state().get("auth_strikes", {}).get(engine, 0)


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def pause(gate, engine="claude", *, kind="failure", until=None, at=T0, reason="rate limited"):
    return gate.report(
        engine=engine,
        status="paused",
        observed_at=at,
        resume_at=until if until is not None else at + HOUR,
        reason=reason,
        kind=kind,
    )


# 1. Running tasks


def test_round_trip_quota_state(gate):
    assert gate.begin_run(task_uuid="a", engine="claude", now=T0).allowed
    assert gate.begin_run(task_uuid="b", engine="claude", now=T0).allowed
    running = gate.snapshot(now=T0).running_tasks
    assert set(running) == {"a", "b"}
    assert all(r.engine == "claude" for r in running.values())

    assert gate.finish_run(task_uuid="a") is True
    assert set(gate.snapshot(now=T0).running_tasks) == {"b"}
    assert gate.finish_run(task_uuid="unknown") is False


def test_engine_limit_blocks_second_run(tmp_path):
    gate = QuotaGate(tmp_path / "q.json", limits={"claude": 1})
    assert gate.begin_run(task_uuid="a", engine="claude", now=T0).allowed
    decision = gate.begin_run(task_uuid="b", engine="claude", now=T0)
    assert decision.allowed is False
    assert decision.cause == "engine_limit"
    assert gate.snapshot(now=T0).limits == {"claude": 1}


def test_begin_run_without_engine_records_nothing(gate):
    assert gate.begin_run(task_uuid="a", engine=None, now=T0).allowed
    assert gate.snapshot(now=T0).running_tasks == {}


# 2. Drain / resume


def test_drain_blocks_engine_and_resume_restores(gate, tmp_path):
    gate.drain(engine="claude", reason="maint", now=T0)

    begin = gate.begin_run(task_uuid="a", engine="claude", now=T0)
    assert (begin.allowed, begin.cause) == (False, "draining")
    admit = gate.admit(task_uuid="a", engine="claude", phase="launch", now=T0)
    assert (admit.allowed, admit.cause) == (False, "draining")
    assert gate.snapshot(now=T0).draining_engines["claude"].reason == "maint"
    assert gate.begin_run(task_uuid="c", engine="cursor", now=T0).allowed

    gate.resume(engine="claude", now=T0 + mins(5))
    assert gate.begin_run(task_uuid="a", engine="claude", now=T0 + mins(5)).allowed
    assert "claude" not in gate.snapshot(now=T0 + mins(5)).draining_engines

    events = [r["event_type"] for r in read_jsonl(tmp_path / "gate-audit.jsonl")]
    assert "engine_drain_started" in events
    assert "engine_drain_resumed" in events


# 3. report / clear


def test_report_pause_stale_and_clear(gate):
    result = pause(gate)
    assert result.applied is True

    state = gate.snapshot(now=T0 + mins(1)).engines["claude"]
    assert state.status == "paused"
    assert "rate limited" in state.reason
    decision = gate.admit(task_uuid="a", engine="claude", phase="launch", now=T0 + mins(1))
    assert (decision.allowed, decision.cause) == (False, "paused")

    stale = gate.report(
        engine="claude",
        status="paused",
        observed_at=T0 - mins(5),
        resume_at=T0 + HOUR,
        reason="old",
    )
    assert stale.stale_ignored is True

    gate.clear(engine="claude", observed_at=T0 + mins(2))
    assert "claude" not in gate.snapshot(now=T0 + mins(2)).engines
    assert gate.admit(task_uuid="a", engine="claude", phase="launch", now=T0 + mins(2)).allowed


# 4. refresh


def test_refresh_drops_expired_sources(gate):
    pause(gate, kind="budget", until=T0 + mins(10))
    pause(gate, kind="failure", until=T0 + mins(60))

    sources = gate.read_state()["engines"]["claude"]["sources"]
    assert {s["kind"] for s in sources} == {"budget", "failure"}

    gate.refresh(now=T0 + mins(20))
    sources = gate.read_state()["engines"]["claude"]["sources"]
    assert [s["kind"] for s in sources] == ["failure"]
    assert gate.snapshot(now=T0 + mins(20)).engines["claude"].status == "paused"

    gate.refresh(now=T0 + mins(90))
    assert gate.read_state()["engines"]["claude"]["sources"] == []
    assert gate.snapshot(now=T0 + mins(90)).engines["claude"].status == "available"


# 5. Auth strikes


def test_auth_strikes(gate):
    assert _strikes(gate, "claude") == 0
    assert gate.increment_auth_strike(engine="claude", observed_at=T0) == 1
    assert gate.increment_auth_strike(engine="claude", observed_at=T0) == 2
    assert _strikes(gate, "claude") == 2
    assert _strikes(gate, "cursor") == 0

    gate.reset_auth_strike(engine="claude")
    assert _strikes(gate, "claude") == 0


def test_reset_without_strikes_leaves_state_unchanged(gate):
    pause(gate)
    before = gate.read_state()
    gate.reset_auth_strike(engine="cursor")
    assert gate.read_state() == before


# 6. apply_task_reports


def _line(**kw):
    return json.dumps(kw)


def test_apply_task_reports_skips_broken_lines_and_applies_rest(gate, tmp_path):
    audit = tmp_path / "audit.jsonl"
    lines = [
        "{not json",
        "[1]",
        '{"op": "bogus"}',
        _line(op="report", status="paused", observed_at=T0.isoformat()),
        "",
        _line(
            op="report",
            engine="claude",
            status="paused",
            observed_at=T0.isoformat(),
            resume_at=(T0 + HOUR).isoformat(),
            reason="limit",
        ),
        _line(op="increment_auth_strike", engine="claude", observed_at=T0.isoformat()),
    ]
    apply_task_reports(gate, lines, task_uuid="u-1", audit_path=audit)

    assert gate.snapshot(now=T0 + mins(1)).engines["claude"].status == "paused"
    assert _strikes(gate, "claude") == 1

    records = read_jsonl(audit)
    assert [r["event_type"] for r in records] == ["quota_report_skipped"] * 4
    assert all(r["uuid"] == "u-1" for r in records)
    reasons = [r["reason"] for r in records]
    assert reasons[:3] == ["invalid_json", "not_object", "unknown_op:'bogus'"]
    assert reasons[3]


def test_apply_task_reports_observe_and_reset(gate):
    gate.increment_auth_strike(engine="claude", observed_at=T0)
    apply_task_reports(
        gate,
        [
            _line(
                op="observe",
                engine="claude",
                observed_at=T0.isoformat(),
                windows=[
                    {
                        "window_minutes": 300,
                        "used_percent": 42.0,
                        "resets_at": (T0 + HOUR).isoformat(),
                    }
                ],
            ),
            _line(op="reset_auth_strike", engine="claude"),
        ],
        task_uuid="u-2",
    )
    usage = gate.snapshot(now=T0).usage["claude"]
    assert usage.windows[0].used_percent == 42.0
    assert _strikes(gate, "claude") == 0


# 7. build_task_view / task_quota


@pytest.fixture
def view_path(gate, tmp_path):
    pause(gate)
    gate.increment_auth_strike(engine="claude", observed_at=T0)
    view = build_task_view(gate, node="n1", unavailable_engines=["cursor"], now=T0)
    path = tmp_path / "t.quota-view.json"
    path.write_text(json.dumps(view))
    return path


def test_build_task_view(gate):
    pause(gate)
    gate.increment_auth_strike(engine="claude", observed_at=T0)
    state = gate.read_state()
    view = build_task_view(gate, node="n1", unavailable_engines=["cursor"], now=T0)

    assert view["engines"]["cursor"]["status"] == "paused"
    assert view["draining_engines"]["cursor"]["reason"] == "unavailable on n1"
    assert view["engines"]["claude"] == state["engines"]["claude"]
    assert view["running_tasks"] == {}
    assert view["auth_strikes"] == state["auth_strikes"] == {"claude": 1}


def test_task_quota_with_view_is_node_local(gate, tmp_path, view_path, monkeypatch):
    monkeypatch.setenv("GHDAG_QUOTA_VIEW", str(view_path))
    node_gate = task_quota(tmp_path / "quota.json")
    assert node_gate.read_state() == json.loads(view_path.read_text())

    with pytest.raises(ConfigError) as exc:
        node_gate.drain(engine="claude", now=T0)
    assert exc.value.code == "QUOTA_INVALID_INPUT"

    node_gate.report(
        engine="claude", status="paused", observed_at=T0 + mins(1), resume_at=T0 + HOUR
    )
    reports = read_quota_reports(tmp_path / "t.quota-reports.jsonl")
    assert len(reports) == 1
    assert reports[0].op == "report"
    assert reports[0].engine == "claude"

    decision = node_gate.begin_run(task_uuid="a", engine="cursor", now=T0)
    assert decision.cause == "draining"


def test_task_quota_without_view_is_controller(tmp_path, monkeypatch):
    monkeypatch.delenv("GHDAG_QUOTA_VIEW", raising=False)
    state_path = tmp_path / "quota.json"
    controller = task_quota(state_path)
    controller.drain(engine="claude", reason="x", now=T0)
    assert "claude" in json.loads(state_path.read_text())["draining_engines"]


def test_task_quota_missing_view_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_QUOTA_VIEW", str(tmp_path / "missing.json"))
    with pytest.raises(ConfigError) as exc:
        task_quota(tmp_path / "quota.json")
    assert exc.value.code == "QUOTA_INVALID_INPUT"


def test_read_quota_reports_missing_path(tmp_path):
    assert read_quota_reports(tmp_path / "nope.jsonl") == []


def test_read_quota_reports_skips_malformed_lines(tmp_path):
    path = tmp_path / "r.jsonl"
    path.write_text(
        "garbage\n[1]\n"
        + json.dumps({"engine": "x"})
        + "\n\n"
        + json.dumps({"op": "reset_auth_strike", "engine": "claude"})
        + "\n"
    )
    reports = read_quota_reports(path)
    assert [r.op for r in reports] == ["reset_auth_strike"]


def test_report_redacts_reason_in_state_file(gate, tmp_path):
    token = "ghp_" + "A" * 36
    result = pause(gate, reason=f"failed with {token}")
    assert token not in (tmp_path / "quota.json").read_text()
    assert token not in (result.reason or "")


def test_skipped_report_line_cut_leaves_no_fragment(gate, tmp_path):
    audit = tmp_path / "audit.jsonl"
    token = "ghp_" + "A" * 36
    line = "{bad " + "x" * 185 + token
    assert line.index(token) == 190
    apply_task_reports(gate, [line], task_uuid="u-1", audit_path=audit)
    rec = read_jsonl(audit)[0]
    assert rec["event_type"] == "quota_report_skipped"
    assert "A" * 5 not in rec["line"]
