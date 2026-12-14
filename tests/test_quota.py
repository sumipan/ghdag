from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.quota import QuotaGate, build_task_view, task_quota

JST = timezone(timedelta(hours=9))


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 9, 2, hour, minute, tzinfo=JST)


def test_stale_available_report_is_ignored(tmp_path: Path) -> None:
    gate = QuotaGate(tmp_path / "quota-gate.json")
    gate.report(engine="claude", status="paused", observed_at=_dt(12, 0), resume_at=_dt(17, 0))
    gate.admit(task_uuid="task-1", engine="claude", phase="launch", now=_dt(12, 10))
    stale = gate.report(engine="claude", status="available", observed_at=_dt(11, 59))
    assert stale.stale_ignored is True

    snapshot = gate.snapshot(now=_dt(13, 0))
    assert snapshot.engines["claude"].status == "paused"


def test_invalid_pause_ttl_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=0)
    with pytest.raises(ValueError):
        QuotaGate(tmp_path / "quota-gate.json", pause_ttl_seconds=-1)


def test_validation_rejects_naive_timestamp_and_empty_engine(tmp_path: Path) -> None:
    gate = QuotaGate(tmp_path / "quota-gate.json")
    with pytest.raises(ValueError):
        gate.report(engine="", status="paused", observed_at=_dt(12))
    with pytest.raises(ValueError):
        gate.report(
            engine="claude",
            status="paused",
            observed_at=datetime(2026, 9, 2, 12, 0),
        )


def test_begin_run_and_drain_race_never_creates_dual_registry(tmp_path: Path) -> None:
    gate = QuotaGate(tmp_path / "quota-gate.json")
    for idx in range(25):
        task_uuid = f"task-{idx}"
        gate.resume(engine="claude", now=_dt(12, 0))
        done = threading.Event()

        def _begin() -> None:
            gate.begin_run(task_uuid=task_uuid, engine="claude", now=_dt(12, 1))
            done.set()

        worker = threading.Thread(target=_begin, daemon=True)
        worker.start()
        gate.drain(engine="claude", now=_dt(12, 1))
        worker.join()
        assert done.is_set()

        snapshot = gate.snapshot(now=_dt(12, 2))
        if task_uuid in snapshot.running_tasks:
            gate.finish_run(task_uuid=task_uuid)


def test_snapshot_rejects_unsupported_schema_version(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9153 AC2."""
    state_path = tmp_path / "quota-gate.json"
    state_path.write_text('{"schema_version": 2}', encoding="utf-8")
    gate = QuotaGate(state_path)
    with pytest.raises(ConfigError) as exc_info:
        gate.snapshot()
    assert exc_info.value.code == "QUOTA_INVALID_INPUT"
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.hint


def test_constructor_rejects_nonpositive_engine_limit(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9153 AC2."""
    with pytest.raises(ConfigError) as exc_info:
        QuotaGate(tmp_path / "quota-gate.json", limits={"claude": 0})
    assert exc_info.value.code == "QUOTA_INVALID_INPUT"
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.hint


def test_corrupted_state_is_fail_closed(tmp_path: Path) -> None:
    state_path = tmp_path / "quota-gate.json"
    state_path.write_text("{broken", encoding="utf-8")
    gate = QuotaGate(state_path, audit_path=tmp_path / "audit.jsonl")
    with pytest.raises(ValueError):
        gate.snapshot()
    with pytest.raises(ValueError):
        gate.admit(task_uuid="task-1", engine="claude", phase="launch", now=_dt(12))


def test_modify_exception_propagates_and_state_is_unchanged(tmp_path: Path) -> None:
    state_path = tmp_path / "quota-gate.json"
    gate = QuotaGate(state_path)
    gate.modify(lambda s: s.update({"resources": {"n": 1}}))
    before = state_path.read_bytes()

    def fn(state: dict) -> dict:
        state["resources"]["n"] = 2
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        gate.modify(fn)
    assert state_path.read_bytes() == before


@pytest.mark.parametrize(
    ("setup", "expected_cause"),
    [
        ("pause", "paused"),
        ("drain", "draining"),
        ("limit", "engine_limit"),
    ],
    ids=["paused", "draining", "engine_limit"],
)
def test_admission_decision_cause(
    tmp_path: Path, setup: str, expected_cause: str
) -> None:
    """Refs sumipan/ghdag#8361 AC8 — begin_run rejections expose admission cause."""
    gate = QuotaGate(tmp_path / "quota-gate.json", limits={"claude": 1})
    if setup == "pause":
        gate.report(
            engine="claude",
            status="paused",
            observed_at=_dt(12, 0),
            resume_at=_dt(17, 0),
        )
        decision = gate.begin_run(task_uuid="task-1", engine="claude", now=_dt(12, 5))
    elif setup == "drain":
        gate.drain(engine="claude", now=_dt(12, 0))
        decision = gate.begin_run(task_uuid="task-1", engine="claude", now=_dt(12, 5))
    else:
        gate.begin_run(task_uuid="other", engine="claude", now=_dt(12, 0))
        decision = gate.begin_run(task_uuid="task-1", engine="claude", now=_dt(12, 5))

    assert decision.allowed is False
    assert decision.cause == expected_cause


def test_task_quota_without_view_writes_controller_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9892 AC1."""
    monkeypatch.delenv("GHDAG_QUOTA_VIEW", raising=False)
    state_path = tmp_path / "quota-gate.json"
    gate = task_quota(state_path)
    gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(12, 0),
        kind="budget",
        reason="limit",
    )
    assert QuotaGate(state_path).snapshot(now=_dt(12, 1)).engines["claude"].status == "paused"


def test_task_quota_view_reports_without_touching_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9892 AC2."""
    import json

    controller_path = tmp_path / "never-created.json"
    view_path = tmp_path / "task.quota-view.json"
    reports_path = tmp_path / "task.quota-reports.jsonl"
    base = QuotaGate(tmp_path / "seed-quota.json")
    base.report(
        engine="claude",
        status="paused",
        observed_at=_dt(11, 0),
        kind="budget",
        reason="limit",
    )
    view_payload = build_task_view(
        base,
        node="build-1",
        unavailable_engines=(),
        now=_dt(11, 0),
    )
    view_path.write_text(json.dumps(view_payload), encoding="utf-8")
    monkeypatch.setenv("GHDAG_QUOTA_VIEW", str(view_path))
    node_gate = task_quota(controller_path)
    assert node_gate.snapshot(now=_dt(11, 1)).engines["claude"].status == "paused"
    node_gate.report(
        engine="cursor",
        status="paused",
        observed_at=_dt(11, 5),
        kind="budget",
        reason="limit",
    )
    assert node_gate.snapshot(now=_dt(11, 6)).engines["cursor"].status == "paused"
    assert reports_path.is_file()
    assert not controller_path.exists()
    assert node_gate.snapshot(now=_dt(11, 6)).engines["claude"].status == "paused"
    assert "cursor" in node_gate.snapshot(now=_dt(11, 6)).engines


def test_task_quota_view_rejects_controller_only_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9892 AC3."""
    import json

    controller_path = tmp_path / "quota-gate.json"
    view_path = tmp_path / "view.quota-view.json"
    view_path.write_text(
        json.dumps(
            build_task_view(
                QuotaGate(controller_path),
                node="n",
                unavailable_engines=(),
                now=_dt(12, 0),
            ),
        ),
        encoding="utf-8",
    )
    reports_path = tmp_path / "view.quota-reports.jsonl"
    monkeypatch.setenv("GHDAG_QUOTA_VIEW", str(view_path))
    node_gate = task_quota(controller_path)
    with pytest.raises(ConfigError) as exc_info:
        node_gate.clear(engine="claude", observed_at=_dt(12, 1))
    assert exc_info.value.code == "QUOTA_INVALID_INPUT"
    assert not reports_path.exists()




def test_task_quota_view_observe_round_trips_to_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Usage windows observed on a node serialize and apply on the controller."""
    import json

    from ghdag.core.models.metrics import QuotaWindow
    from ghdag.quota import apply_task_reports

    controller_path = tmp_path / "quota-gate.json"
    view_path = tmp_path / "view.quota-view.json"
    view_path.write_text(
        json.dumps(
            build_task_view(
                QuotaGate(controller_path),
                node="n",
                unavailable_engines=(),
                now=_dt(12, 0),
            ),
        ),
        encoding="utf-8",
    )
    reports_path = tmp_path / "view.quota-reports.jsonl"
    monkeypatch.setenv("GHDAG_QUOTA_VIEW", str(view_path))
    node_gate = task_quota(controller_path)
    window = QuotaWindow(window_minutes=300, used_percent=42.0, resets_at=_dt(17, 0))
    node_gate.observe(engine="claude", windows=[window], observed_at=_dt(12, 5))

    lines = reports_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    monkeypatch.delenv("GHDAG_QUOTA_VIEW")
    controller = QuotaGate(controller_path)
    apply_task_reports(controller, lines, task_uuid="t1")
    usage = controller.read_state()["usage"]["claude"]
    assert usage["windows"][0]["used_percent"] == 42.0
    assert usage["windows"][0]["window_minutes"] == 300
