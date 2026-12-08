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


class TestCompatImports:
    """Canonical audit helpers resolve from ghdag.io.audit."""

    def test_pipeline_audit_context(self) -> None:
        from ghdag.io.audit import AuditContext

        ctx = AuditContext(source="host-runner", correlation_id="c1")
        assert ctx.source == "host-runner"
        assert ctx.correlation_id == "c1"
