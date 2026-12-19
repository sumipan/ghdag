"""Tests for ghdag.io.audit — audit I/O consolidation (host Issue #2673)."""

from __future__ import annotations

import json
from pathlib import Path


def test_write_exec_line_skipped_audit_record_keys(tmp_path: Path, monkeypatch) -> None:
    """Refs #9152 AC3."""
    from ghdag.io.audit import write_exec_line_skipped_audit

    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(
        "ghdag.io.audit.now_ts",
        lambda tz_name=None: "2026-01-01T00:00:00+00:00",
    )
    write_exec_line_skipped_audit(
        audit_path,
        file="/tmp/exec.jsonl",
        line=3,
        code="EXEC_LINE_MISSING_UUID",
        message="Skipping line missing 'uuid'",
        head='{"command": "echo"}',
    )
    record = json.loads(audit_path.read_text(encoding="utf-8").strip())
    assert record["event_type"] == "exec_line_skipped"
    assert record["schema_version"] == 1
    for key in ("timestamp", "file", "line", "code", "message", "head"):
        assert key in record


def test_write_task_redo_audit_records_check_attempt_max_range_reason(tmp_path: Path) -> None:
    """Refs #9994 — one task_redo line per redo."""
    from ghdag.io.audit import write_task_redo_audit

    audit_path = tmp_path / "audit.jsonl"
    write_task_redo_audit(
        audit_path,
        uuid="check-u",
        attempt=2,
        max_redo=3,
        range_uuids=["make-u", "check-u"],
        reason_path="/jobs/result.md.prev-20261214T000000Z",
    )
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event_type"] == "task_redo"
    assert record["uuid"] == "check-u"
    assert record["attempt"] == 2
    assert record["max"] == 3
    assert record["range"] == ["make-u", "check-u"]
    assert record["reason_path"] == "/jobs/result.md.prev-20261214T000000Z"


def test_write_task_exit_audit_includes_token_count_version(tmp_path: Path) -> None:
    """Refs #10348 AC4."""
    from ghdag.io.audit import write_task_exit_audit

    audit_path = tmp_path / "audit.jsonl"
    write_task_exit_audit(
        audit_path,
        event_type="task_complete",
        uuid="u-ver",
        status="success",
        token_count_version=2,
    )
    record = json.loads(audit_path.read_text(encoding="utf-8").strip())
    assert record["token_count_version"] == 2


def test_write_task_exit_audit_omits_token_count_version_by_default(tmp_path: Path) -> None:
    """Refs #10348 AC4."""
    from ghdag.io.audit import write_task_exit_audit

    audit_path = tmp_path / "audit.jsonl"
    write_task_exit_audit(
        audit_path,
        event_type="task_complete",
        uuid="u-plain",
        status="success",
    )
    record = json.loads(audit_path.read_text(encoding="utf-8").strip())
    assert "token_count_version" not in record


class TestCompatImports:
    """Canonical audit helpers resolve from ghdag.io.audit."""

    def test_pipeline_audit_context(self) -> None:
        from ghdag.io.audit import AuditContext

        ctx = AuditContext(source="host-runner", correlation_id="c1")
        assert ctx.source == "host-runner"
        assert ctx.correlation_id == "c1"
