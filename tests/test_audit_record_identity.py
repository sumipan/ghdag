"""Every audit.jsonl record names its kind (event_type) and its shape (schema_version)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghdag.files import promote, writer
from ghdag.io.audit import AuditContext, write_audit_log, write_rate_limit_audit
from ghdag.io.audit_query import read_audit_records, read_task_exit_events
from ghdag.quota import QuotaGate, apply_task_reports
from ghdag.vcs import LocalGitSink, NullSink

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _assert_identity(records: list[dict]) -> None:
    assert records
    for rec in records:
        assert isinstance(rec.get("event_type"), str) and rec["event_type"], rec
        sv = rec.get("schema_version")
        assert isinstance(sv, int) and not isinstance(sv, bool), rec


@pytest.fixture
def audit(tmp_path: Path) -> Path:
    return tmp_path / "audit.jsonl"


def _enqueue(audit: Path) -> None:
    write_audit_log(
        audit,
        task_uuids=["u1"],
        exec_lines_count=1,
        context=AuditContext(source="test"),
    )


def test_enqueue_record(audit):
    _enqueue(audit)
    (rec,) = _lines(audit)
    _assert_identity([rec])
    assert rec["event_type"] == "task_enqueued"
    assert rec["schema_version"] == 3
    expected = {
        "task_uuids": ["u1"],
        "source": "test",
        "correlation_id": None,
        "request_id": None,
        "parent_correlation_id": None,
        "orchestration_id": None,
        "requested_by": "unknown",
        "exec_lines_count": 1,
        "idempotency_key": None,
    }
    for key, value in expected.items():
        assert rec[key] == value
    assert "timestamp" in rec and "caller_stack" in rec


def test_rate_limit_record(audit):
    write_rate_limit_audit(audit, remaining=10, limit=100, reset=5, used=90, correlation_id="c1")
    (rec,) = _lines(audit)
    _assert_identity([rec])
    assert rec["event_type"] == "github_rate_limit"
    assert rec["schema_version"] == 1
    assert (rec["remaining"], rec["limit"], rec["reset"], rec["used"]) == (10, 100, 5, 90)
    assert rec["correlation_id"] == "c1"


def test_skipped_commit_record(audit):
    NullSink("n", reason="r", audit_path=audit).commit(["a"], "m")
    (rec,) = _lines(audit)
    _assert_identity([rec])
    assert rec["event_type"] == "vcs_skipped"
    assert rec["schema_version"] == 1


def test_commit_record(tmp_path):
    audit = tmp_path / "audit.jsonl"
    sink = LocalGitSink.create(tmp_path, owner="t", allow_prefixes=["notes/"], audit_path=audit)
    note = sink.repo_root / "notes" / "a.md"
    note.parent.mkdir()
    note.write_text("a\n", encoding="utf-8")
    sink.commit(["notes/a.md"], "t(x): a")
    records = _lines(audit)
    _assert_identity(records)
    assert "vcs_commit" in [r["event_type"] for r in records]
    assert all(r["schema_version"] == 1 for r in records)


def test_md_write_and_promote_records(tmp_path, monkeypatch):
    settings = SimpleNamespace(audit_path=None)
    monkeypatch.setattr(writer, "resolve_settings", lambda *a, **k: settings)
    monkeypatch.setattr(promote, "resolve_settings", lambda *a, **k: settings)
    writer.md_write("src.md", "# t\n", repo_root=tmp_path)
    (tmp_path / "dst.md").write_text("# d\n", encoding="utf-8")
    promote.md_promote("src.md", "dst.md", repo_root=tmp_path)
    records = _lines(tmp_path / "audit.jsonl")
    _assert_identity(records)
    by_type = {r["event_type"]: r for r in records}
    assert by_type["md_write"]["schema_version"] == 1
    assert by_type["md_promote"]["schema_version"] == 1


def test_quota_records(tmp_path):
    audit = tmp_path / "audit.jsonl"
    gate = QuotaGate(tmp_path / "quota.json", audit_path=tmp_path / "gate-audit.jsonl")
    gate.drain(engine="claude", reason="maint", now=T0)
    _assert_identity(_lines(tmp_path / "gate-audit.jsonl"))
    apply_task_reports(gate, ["{not json"], task_uuid="u-1", audit_path=audit)
    records = _lines(audit)
    _assert_identity(records)
    assert records[0]["event_type"] == "quota_report_skipped"


def test_enqueue_filter_returns_only_enqueue_records(audit):
    _enqueue(audit)
    write_rate_limit_audit(audit, remaining=1, limit=2, reset=3)
    NullSink("n", reason="r", audit_path=audit).commit(["a"], "m")
    found = read_audit_records(audit, event_type="task_enqueued")
    assert len(found) == 1
    assert found[0]["event_type"] == "task_enqueued"
    assert len(read_audit_records(audit)) == 3


def test_readers_still_return_old_enqueue_line(audit):
    old = {
        "schema_version": 3,
        "timestamp": "2026-01-01T00:00:00+00:00",
        "task_uuids": ["u1"],
        "source": "test",
        "exec_lines_count": 1,
    }
    audit.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert read_audit_records(audit) == [old]
    assert read_task_exit_events(audit) == [old]


def test_task_node_assigned_record(tmp_path):
    from ghdag.core.models.dag import Task
    from ghdag.dag import DagConfig, DagEngine

    (tmp_path / "exec.jsonl").write_text("", encoding="utf-8")
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        quota_state_path=tmp_path / "quota-gate.json",
        launch_stagger=0.0,
    )
    launcher = DagEngine(config)._launcher
    rt = SimpleNamespace(node=None)
    launcher._audit_node_assigned("u1", Task(uuid="u1", command="true"), rt)
    records = _lines(launcher._audit_path)
    _assert_identity(records)
    assert records[0]["event_type"] == "task_node_assigned"
    assert records[0]["schema_version"] == 1


_ORIGIN = ("host", "os_user", "ghdag_version")


def _assert_origin(rec: dict) -> None:
    for key in _ORIGIN:
        assert isinstance(rec.get(key), str) and rec[key], rec


def test_origin_on_rate_limit_null_sink_and_quota(audit, tmp_path):
    write_rate_limit_audit(audit, remaining=1, limit=2, reset=3)
    NullSink("n", reason="r", audit_path=audit).commit(["a"], "m")
    gate = QuotaGate(tmp_path / "quota.json", audit_path=tmp_path / "gate-audit.jsonl")
    apply_task_reports(gate, ["{not json"], task_uuid="u-1", audit_path=audit)
    records = _lines(audit)
    assert len(records) == 3
    for rec in records:
        _assert_origin(rec)


def test_origin_unknown_fallback(audit, monkeypatch):
    from ghdag.io import audit as audit_mod

    monkeypatch.setattr(audit_mod.socket, "gethostname", lambda: "")

    def boom():
        raise OSError("no user")

    monkeypatch.setattr(audit_mod.getpass, "getuser", boom)
    audit_mod._origin_fields.cache_clear()
    try:
        audit_mod.append_audit_record(audit, {"event_type": "md_write", "schema_version": 1})
        (rec,) = _lines(audit)
        assert rec["host"] == "unknown" and rec["os_user"] == "unknown"
        monkeypatch.setattr(audit_mod.getpass, "getuser", lambda: (_ for _ in ()).throw(KeyError("u")))
        audit_mod._origin_fields.cache_clear()
        audit_mod.append_audit_record(audit, {"event_type": "md_write", "schema_version": 1})
        assert _lines(audit)[-1]["os_user"] == "unknown"
    finally:
        audit_mod._origin_fields.cache_clear()


def test_caller_host_kept_and_dict_unmodified(audit):
    from ghdag.io.audit import append_audit_record

    record = {"event_type": "md_write", "schema_version": 1, "host": "mine"}
    append_audit_record(audit, record)
    assert record == {"event_type": "md_write", "schema_version": 1, "host": "mine"}
    (rec,) = _lines(audit)
    assert rec["host"] == "mine"
    assert rec["os_user"] and rec["ghdag_version"]


def test_audit_query_modes_on_mixed_old_new_log(audit, capsys):
    from ghdag.cli.main import main
    from ghdag.io.audit import append_audit_record

    now = datetime.now(timezone.utc).isoformat()
    old = {"event_type": "task_started", "uuid": "u-old", "timestamp": now, "correlation_id": "X"}
    audit.write_text(json.dumps(old) + "\n", encoding="utf-8")
    append_audit_record(
        audit,
        {"event_type": "task_complete", "schema_version": 3, "uuid": "u-old", "correlation_id": "X"},
    )
    append_audit_record(
        audit,
        {
            "event_type": "task_started",
            "schema_version": 3,
            "uuid": "u-new",
            "correlation_id": "X",
            "timestamp": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        },
    )
    main(["audit-query", "--correlation-id", "X", "--audit-path", str(audit)])
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 3
    main(["audit-query", "--burst-detect", "--audit-path", str(audit)])
    assert json.loads(capsys.readouterr().out) == []
    with pytest.raises(SystemExit) as ei:
        main(["audit-query", "--check-gaps", "--audit-path", str(audit), "--state-dir", str(audit.parent / "s")])
    assert ei.value.code == 1
    assert [g["uuid"] for g in json.loads(capsys.readouterr().out)] == ["u-new"]


def test_bad_caller_origin_values_replaced(audit):
    from ghdag.io.audit import _origin_fields, append_audit_record

    append_audit_record(
        audit, {"event_type": "md_write", "schema_version": 1, "host": None, "os_user": "", "ghdag_version": 3}
    )
    (rec,) = _lines(audit)
    for key, value in _origin_fields().items():
        assert rec[key] == value


def test_enqueue_record_requested_by(audit):
    write_audit_log(
        audit,
        task_uuids=["u1"],
        exec_lines_count=1,
        context=AuditContext(source="test", requested_by="bob"),
    )
    (rec,) = _lines(audit)
    assert rec["requested_by"] == "bob"
