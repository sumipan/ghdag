"""The bundled audit-record schema accepts what the real writers append."""

from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from ghdag.core.models.metrics import FailureClass, TaskMetrics
from ghdag.dag._node_state import (
    audit_node_drain_resumed,
    audit_node_drain_started,
    audit_node_unreachable,
    audit_nodes_reload_failed,
)
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.models import Task
from ghdag.files import promote, writer
from ghdag.io.audit import (
    AuditContext,
    AuditRecordError,
    append_audit_record,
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
from ghdag.quota import QuotaGate, apply_task_reports
from ghdag.io.audit_query import read_audit_records
from ghdag.schemas import load_schema
from ghdag.vcs import LocalGitSink, NullSink
from ghdag.workflow.dispatcher import WorkflowDispatcher

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

EXPECTED_EVENT_TYPES = {
    "task_enqueued", "llm.inference", "llm_call", "github_rate_limit", "task_retry",
    "task_redo", "engine_quarantine", "exec_line_skipped", "task_skipped_by_upstream",
    "workflow_load_failed", "llm.repair_turn", "task_started", "task_complete",
    "task_failed", "task_rejected", "task_dep_failed", "task_empty_result",
    "task_cancelled", "vcs_skipped", "vcs_commit", "md_write", "md_promote",
    "quota_state_changed", "engine_drain_started", "engine_drain_resumed",
    "task_running_started", "task_running_finished", "quota_state_error",
    "quota_report_skipped", "node_drain_started", "node_drain_resumed",
    "node_unreachable", "nodes_reload_failed", "dispatcher_dispatch_failed",
    "redispatch", "dispatcher_pause", "dispatcher_resume",
}

HEX64 = re.compile(r"^[0-9a-f]{64}$")
HASHED_EVENT_TYPES = {
    "task_complete", "task_failed", "task_rejected", "task_dep_failed",
    "task_empty_result", "task_cancelled", "task_skipped_by_upstream",
}

VALID = {
    "event_type": "task_started",
    "schema_version": 3,
    "timestamp": "2026-01-01T00:00:00+00:00",
}


@pytest.fixture(scope="module")
def validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(load_schema("audit-record"))


@pytest.mark.parametrize("missing", ["event_type", "schema_version", "timestamp"])
def test_missing_required_key_is_refused(validator, missing):
    record = {k: v for k, v in VALID.items() if k != missing}
    assert not validator.is_valid(record)


def test_non_utc_timestamp_is_refused(validator):
    assert not validator.is_valid({**VALID, "timestamp": "2026-01-01T09:00:00+09:00"})


def test_unknown_key_accepted_and_unknown_event_type_refused(validator):
    assert validator.is_valid({**VALID, "host_extra": 1})
    assert not validator.is_valid({**VALID, "event_type": "host.custom_event"})


_BAD_RECORDS = [
    {"event_type": "host.custom_event", "schema_version": 1},
    {"event_type": 5, "schema_version": 1},
    {"event_type": "md_write"},
    {"event_type": "md_write", "schema_version": 0},
    {"event_type": "md_write", "schema_version": True},
    {"event_type": "md_write", "schema_version": "1"},
]


@pytest.mark.parametrize("record", _BAD_RECORDS)
def test_append_refuses_bad_record_without_touching_disk(tmp_path, record):
    audit = tmp_path / "audit.jsonl"
    with pytest.raises(AuditRecordError) as ei:
        append_audit_record(audit, record)
    assert not isinstance(ei.value, OSError)
    assert not audit.exists()
    assert not (tmp_path / "audit.jsonl.lock").exists()

    audit.write_bytes(b'{"old": 1}\n')
    before = audit.read_bytes()
    with pytest.raises(AuditRecordError):
        append_audit_record(audit, record)
    assert audit.read_bytes() == before
    assert not (tmp_path / "audit.jsonl.lock").exists()


def test_known_type_with_extra_key_is_written(tmp_path, validator):
    audit = tmp_path / "audit.jsonl"
    append_audit_record(audit, {"event_type": "md_write", "schema_version": 1, "extra_key": 7})
    (rec,) = _lines(audit)
    assert rec["extra_key"] == 7
    validator.validate(rec)


def test_reader_still_returns_unknown_event_type(tmp_path):
    audit = tmp_path / "audit.jsonl"
    audit.write_text(
        json.dumps({"event_type": "host.custom_event", "schema_version": 1,
                    "timestamp": "2026-01-01T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    assert [r["event_type"] for r in read_audit_records(audit)] == ["host.custom_event"]


def _written_event_types() -> set[str]:
    found: set[str] = set()
    src = Path(__file__).resolve().parent.parent / "src" / "ghdag"

    def add(node) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)

    for path in src.rglob("*.py"):
        if path.name == "github_client.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if isinstance(k, ast.Constant) and k.value == "event_type":
                        add(v)
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg in ("event_type", "event"):
                        add(kw.value)
                if isinstance(node.func, ast.Attribute) and node.func.attr == "_audit" and node.args:
                    add(node.args[0])
    return found


def test_every_written_event_type_is_listed():
    enum = set(load_schema("audit-record")["properties"]["event_type"]["enum"])
    written = _written_event_types()
    assert "task_node_assigned" in written
    assert written <= enum, sorted(written - enum)
    assert len(enum) == 47


def _lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _metrics() -> TaskMetrics:
    return TaskMetrics(
        uuid="u", engine="e", model="m", wall_time_sec=1.0, token_count=1,
        status="success", started_at=1.0, finished_at=2.0,
    )


def _io_audit_writers(p: Path) -> None:
    write_audit_log(p, task_uuids=["u"], exec_lines_count=1, context=AuditContext(source="t"))
    write_llm_inference_audit(p, prompt_hash="h", latency_ms=1.0, engine="e", model="m")
    write_llm_audit_log(p, engine="e", model="m", exit_code=0)
    write_task_exit_audit(p, event_type="task_started", uuid="u", status="running")
    write_rate_limit_audit(p, remaining=1, limit=2, reset=3)
    write_task_retry_audit(p, uuid="u", attempt=1, failure_class=FailureClass.REJECTED)
    write_task_redo_audit(
        p, uuid="u", attempt=1, max_redo=2, range_uuids=["a"], reason_path=None
    )
    write_quarantine_audit(p, engine="e", action="add")
    write_exec_line_skipped_audit(p, file="f", line=1, code="c", message="m", head="h")
    write_task_skipped_by_upstream_audit(p, uuid="u", source_uuid="s", reason="r")
    write_workflow_load_failed_audit(
        p, file="f", workflow=None, code="c", message="m", hint=None
    )
    write_repair_turn_audit(p, uuid="u", engine="e", turn=1, code="c", message="m")


def _hook_writers(p: Path) -> None:
    (p.parent / "order.md").write_text("order\n", encoding="utf-8")
    (p.parent / "result.md").write_text("result\n", encoding="utf-8")
    hooks = AuditHooks(audit_path=p, cwd=p.parent)
    task = Task(uuid="u", command="claude < order.md | tee result.md")
    m = _metrics()
    hooks.on_task_start("u", task)
    hooks.on_task_success("u", task, m)
    hooks.on_task_failure("u", task, 1, "err", m)
    hooks.on_task_rejected("u", task, 0, True, m)
    hooks.on_task_dep_failed("u", task, "d")
    hooks.on_task_empty_result("u", task, "err", m)
    hooks.on_task_cancelled("u", task)
    hooks.on_task_skipped_by_upstream("u", task, "s", "r")


def _vcs_and_files_writers(root: Path, p: Path, monkeypatch) -> None:
    NullSink("n", reason="r", audit_path=p).commit(["a"], "m")
    sink = LocalGitSink.create(root, owner="t", allow_prefixes=["notes/"], audit_path=p)
    note = sink.repo_root / "notes" / "a.md"
    note.parent.mkdir()
    note.write_text("a\n", encoding="utf-8")
    sink.commit(["notes/a.md"], "t(x): a")

    settings = SimpleNamespace(audit_path=None)
    monkeypatch.setattr(writer, "resolve_settings", lambda *a, **k: settings)
    monkeypatch.setattr(promote, "resolve_settings", lambda *a, **k: settings)
    files_root = root.parent / "files"
    files_root.mkdir()
    writer.md_write("src.md", "# t\n", repo_root=files_root)
    (files_root / "dst.md").write_text("# d\n", encoding="utf-8")
    promote.md_promote("src.md", "dst.md", repo_root=files_root)


def _quota_writers(root: Path, p: Path) -> None:
    gate = QuotaGate(root / "quota.json", audit_path=p)
    gate.drain(engine="claude", reason="maint", now=T0)
    gate.resume(engine="claude", now=T0)
    gate.report(engine="codex", status="paused", observed_at=T0, reason="limit")
    gate._audit_task_running_started(task_uuid="u", engine="claude", observed_at=T0)
    gate._audit_task_running_finished(task_uuid="u", engine="claude", observed_at=T0)
    gate._audit_state_error("boom")
    apply_task_reports(gate, ["{not json"], task_uuid="u", audit_path=p)


def _node_writers(p: Path) -> None:
    audit_node_drain_started(p, node="n", reason="r", observed_at=T0)
    audit_node_drain_resumed(p, node="n", observed_at=T0)
    audit_node_unreachable(p, node="n", task_uuid="u", stderr_tail="x", until="2026-01-01T00:00:00+00:00")
    audit_nodes_reload_failed(p, path="nodes.yml", error="bad", observed_at=T0)


def _dispatcher_writers(queue_dir: Path) -> None:
    fake = SimpleNamespace(_queue_dir=queue_dir, _consecutive_failures={})
    WorkflowDispatcher._append_dispatch_failed_audit(fake, 1, "h", RuntimeError("x"))
    WorkflowDispatcher._append_redispatch_audit(
        fake, workflow_name="w", handler_name="h", issue_number=1, generation=2, reason="r"
    )
    WorkflowDispatcher._append_dispatcher_audit_event(fake, event="dispatcher_pause", reason="r")
    WorkflowDispatcher._append_dispatcher_audit_event(fake, event="dispatcher_resume", reason="r")


def test_real_writer_records_validate(tmp_path, monkeypatch, validator):
    audit = tmp_path / "audit.jsonl"
    _io_audit_writers(audit)
    _hook_writers(audit)
    vcs_root = tmp_path / "vcs"
    vcs_root.mkdir()
    _vcs_and_files_writers(vcs_root, audit, monkeypatch)
    _quota_writers(tmp_path, audit)
    _node_writers(audit)
    _dispatcher_writers(tmp_path)

    records = _lines(audit) + _lines(tmp_path / "files" / "audit.jsonl")
    for rec in records:
        validator.validate(rec)
    assert {r["event_type"] for r in records} == EXPECTED_EVENT_TYPES
    terminal = [r for r in records if r["event_type"] in HASHED_EVENT_TYPES and "order_sha256" in r]
    assert {r["event_type"] for r in terminal} == HASHED_EVENT_TYPES
    for rec in terminal:
        assert HEX64.match(rec["order_sha256"])
        if rec["event_type"] in {"task_dep_failed", "task_skipped_by_upstream"}:
            assert rec["result_sha256"] == "unknown"
        else:
            assert HEX64.match(rec["result_sha256"])


def test_old_terminal_line_without_digests_validates(validator):
    old = {
        "schema_version": 3, "event_type": "task_complete",
        "timestamp": "2026-01-01T00:00:30+00:00", "uuid": "u", "status": "success",
    }
    assert validator.is_valid(old)


@pytest.mark.parametrize("key", ["order_sha256", "result_sha256"])
def test_digest_values(validator, key):
    assert validator.is_valid({**VALID, key: "a" * 64})
    assert validator.is_valid({**VALID, key: "unknown"})
    assert not validator.is_valid({**VALID, key: "abc"})
    assert not validator.is_valid({**VALID, key: "A" * 64})


def test_requested_by_is_optional_property(validator):
    schema = load_schema("audit-record")
    assert "requested_by" in schema["properties"]
    assert "requested_by" not in schema["required"]
    example = next(e for e in schema["examples"] if e["event_type"] == "task_enqueued")
    assert validator.is_valid(example)
    old = {k: v for k, v in example.items() if k != "requested_by"}
    assert validator.is_valid(old)
    assert validator.is_valid({**old, "requested_by": "alice"})


def test_result_event_count_from_real_writers_validates(tmp_path, validator):
    p = tmp_path / "audit.jsonl"
    write_task_exit_audit(
        p, event_type="task_complete", uuid="u", status="success",
        result_event_count=2,
    )
    write_llm_audit_log(p, engine="claude", model="m", exit_code=0, result_event_count=2)
    lines = _lines(p)
    assert [r["result_event_count"] for r in lines] == [2, 2]
    for rec in lines:
        validator.validate(rec)


@pytest.mark.parametrize("bad", [-1, "2"])
def test_result_event_count_bad_value_is_refused(tmp_path, validator, bad):
    p = tmp_path / "audit.jsonl"
    write_task_exit_audit(
        p, event_type="task_complete", uuid="u", status="success",
        result_event_count=2,
    )
    rec = {**_lines(p)[0], "result_event_count": bad}
    assert list(validator.iter_errors(rec))


def test_default_permission_audit_properties_are_optional(validator):
    schema = load_schema("audit-record")
    for key in ("default_permission_uuids", "full_access_default_uuids"):
        assert key in schema["properties"]
        assert key not in schema["required"]
    example = next(e for e in schema["examples"] if e["event_type"] == "task_enqueued")
    assert validator.is_valid({**example, "full_access_default_uuids": ["u1"]})
    assert validator.is_valid({**example, "default_permission_uuids": ["u1"]})


def test_exec_record_schema_describes_full_access_default_applied():
    props = load_schema("exec-record")["properties"]["annotations"]["properties"]
    assert props["full_access_default_applied"]["type"] == "boolean"
