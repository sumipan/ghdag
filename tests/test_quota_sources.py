"""QuotaGate multi-source pause model (Issue #5692)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.quota import QuotaGate

JST = timezone(timedelta(hours=9))


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 10, 26, hour, minute, tzinfo=JST)


def test_clear_ttl_maps_to_manual_and_rejects_kind_combo(tmp_path: Path) -> None:
    gate = QuotaGate(tmp_path / "quota-gate.json")
    gate.clear(engine="claude", observed_at=_dt(12), ttl_seconds=600)
    raw = gate.read_state()["engines"]["claude"]["sources"]
    assert raw[0]["kind"] == "manual"
    assert raw[0]["available"] is True
    with pytest.raises(ValueError):
        gate.clear(engine="claude", observed_at=_dt(12, 1), kind="budget", ttl_seconds=10)


def test_manual_override_makes_source_backed_drain_temporarily_available(
    tmp_path: Path,
) -> None:
    gate = QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=None)
    gate.drain(engine="claude", reason="switch", now=_dt(12))
    gate.report(
        engine="claude",
        status="available",
        observed_at=_dt(12, 1),
        resume_at=_dt(13),
        kind="manual",
    )

    decision = gate.admit(
        task_uuid="task-1",
        engine="claude",
        phase="launch",
        now=_dt(12, 30),
    )
    assert decision.allowed is True
    assert "claude" in gate.snapshot(now=_dt(12, 30)).draining_engines
    after_expiry = gate.admit(
        task_uuid="task-2",
        engine="claude",
        phase="launch",
        now=_dt(13, 30),
    )
    assert after_expiry.allowed is False


def test_report_and_clear_drain_keep_compatibility_view_in_sync(tmp_path: Path) -> None:
    gate = QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=None)
    gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(12),
        kind="drain",
        reason="maintenance",
    )
    assert "claude" in gate.read_state()["draining_engines"]

    gate.clear(engine="claude", observed_at=_dt(12, 1), kind="drain")

    assert "claude" not in gate.read_state()["draining_engines"]


def test_engine_row_without_sources_has_no_pause_source(tmp_path: Path) -> None:
    """Issue sumipan/nexus#7416 — rows without ``sources`` are not treated as paused."""
    state_path = tmp_path / "quota-gate.json"
    observed = _dt(12).astimezone(timezone.utc).isoformat()
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "engines": {
                    "claude": {
                        "status": "paused",
                        "observed_at": observed,
                        "resume_at": None,
                        "reason": "legacy pause",
                    }
                },
                "deferred_tasks": {},
                "draining_engines": {},
                "running_tasks": {},
            }
        ),
        encoding="utf-8",
    )
    gate = QuotaGate(state_path, pause_ttl_seconds=None)
    snap = gate.snapshot(now=_dt(12, 1))
    assert snap.engines["claude"].status == "available"
    assert snap.engines["claude"].sources == ()


def test_failure_observed_after_manual_override_pauses_until_failure_expires(
    tmp_path: Path,
) -> None:
    """Issue #7929 — failure reported after manual override wins until failure expires."""
    gate = QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=None)
    t_budget = _dt(12)
    t_manual = _dt(13)
    t_failure_report = _dt(13, 30)
    t_failure_until = _dt(14)
    t_override_until = _dt(16)

    gate.report(
        engine="claude",
        status="paused",
        observed_at=t_budget,
        kind="budget",
        resume_at=None,
        reason="budget exhausted",
    )
    gate.report(
        engine="claude",
        status="available",
        observed_at=t_manual,
        kind="manual",
        resume_at=t_override_until,
        reason="override",
    )
    failure_result = gate.report(
        engine="claude",
        status="paused",
        observed_at=t_failure_report,
        kind="failure",
        resume_at=t_failure_until,
        reason="WAIT_QUOTA",
    )
    assert failure_result.applied is True

    snap = gate.snapshot(now=_dt(13, 45))
    assert snap.engines["claude"].status == "paused"
    assert snap.engines["claude"].resume_at == t_failure_until
    assert snap.engines["claude"].override_until is None

    launch = gate.admit(
        task_uuid="task-1",
        engine="claude",
        phase="launch",
        now=_dt(13, 45),
    )
    assert launch.allowed is False


def test_manual_override_resumes_after_post_override_failure_expires(tmp_path: Path) -> None:
    """Issue #7929 — manual override applies again after a newer failure's until passes."""
    gate = QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=None)
    t_failure_until = _dt(14)
    t_override_until = _dt(16)

    gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(12),
        kind="budget",
        resume_at=None,
    )
    gate.report(
        engine="claude",
        status="available",
        observed_at=_dt(13),
        kind="manual",
        resume_at=t_override_until,
    )
    gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(13, 30),
        kind="failure",
        resume_at=t_failure_until,
    )

    snap = gate.snapshot(now=_dt(15))
    assert snap.engines["claude"].status == "available"
    assert snap.engines["claude"].override_until == t_override_until

    launch = gate.admit(
        task_uuid="task-2",
        engine="claude",
        phase="launch",
        now=_dt(15),
    )
    assert launch.allowed is True


def test_failure_before_manual_override_stays_hidden_by_override(tmp_path: Path) -> None:
    """Issue #7929 — failure observed before manual override does not block admission."""
    gate = QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=None)

    gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(12),
        kind="failure",
        resume_at=_dt(14),
        reason="old failure",
    )
    gate.report(
        engine="claude",
        status="available",
        observed_at=_dt(13),
        kind="manual",
        resume_at=_dt(16),
    )

    snap = gate.snapshot(now=_dt(13, 30))
    assert snap.engines["claude"].status == "available"

    launch = gate.admit(
        task_uuid="task-3",
        engine="claude",
        phase="launch",
        now=_dt(13, 30),
    )
    assert launch.allowed is True
