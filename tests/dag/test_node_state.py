"""NodeState drain and unreachable TTL."""

from __future__ import annotations

from pathlib import Path

from ghdag.dag._node_state import NODE_UNREACHABLE_SEC, NodeState


def test_unreachable_node_returns_after_60_seconds(tmp_path: Path) -> None:
    """Refs #9392 AC8."""
    t = 1000.0
    state = NodeState(tmp_path, now_fn=lambda: t, audit_path=tmp_path / "audit.jsonl")
    state.mark_unreachable("build-1", "ssh died", task_uuid="u1")
    t += NODE_UNREACHABLE_SEC - 1
    assert "build-1" in state.excluded()
    t += 1
    assert "build-1" not in state.excluded()
