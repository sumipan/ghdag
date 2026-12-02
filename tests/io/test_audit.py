"""Tests for ghdag.io.audit — audit I/O consolidation (host Issue #2673)."""

from __future__ import annotations


class TestCompatImports:
    """Canonical audit helpers resolve from ghdag.io.audit."""

    def test_pipeline_audit_context(self) -> None:
        from ghdag.io.audit import AuditContext

        ctx = AuditContext(source="host-runner", correlation_id="c1")
        assert ctx.source == "host-runner"
        assert ctx.correlation_id == "c1"
