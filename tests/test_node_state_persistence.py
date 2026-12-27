"""Persistence, expiry and audit behaviour of NodeState."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from ghdag.dag._node_state import (
    NODE_UNREACHABLE_SEC,
    NodeState,
    audit_node_drain_resumed,
    audit_node_drain_started,
    audit_nodes_reload_failed,
)

T0 = 1_700_000_000.0


def _state(tmp_path, now=T0):
    return NodeState(tmp_path, lambda: now, tmp_path / "audit.jsonl")


def _audit(tmp_path):
    text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_drain_and_resume_persist(tmp_path):
    s = _state(tmp_path)
    s.drain("a", "maint")
    s.drain("b", None)
    assert (tmp_path / "node-drain.json").is_file()
    assert _state(tmp_path).excluded() == {"a": "drained: maint", "b": "drained"}
    assert s.resume("a") is True
    assert s.resume("zzz") is False
    assert _state(tmp_path).excluded() == {"b": "drained"}


def test_mark_unreachable(tmp_path):
    s = _state(tmp_path)
    s.mark_unreachable("c", "ssh: timeout", task_uuid="u1")
    data = json.loads((tmp_path / "node-unreachable.json").read_text("utf-8"))
    entry = data["nodes"]["c"]
    assert entry["stderr_tail"] == "ssh: timeout"
    assert "task_uuid" not in entry
    until = datetime.fromisoformat(entry["until"]).timestamp()
    assert until == T0 + NODE_UNREACHABLE_SEC
    rec = _audit(tmp_path)[-1]
    assert rec["event_type"] == "node_unreachable"
    assert rec["node"] == "c"
    assert rec["task_uuid"] == "u1"
    assert rec["until"] == entry["until"]
    assert datetime.fromisoformat(rec["timestamp"]).utcoffset() == timedelta(0)
    reason = _state(tmp_path).excluded()["c"]
    assert "ssh: timeout" in reason


_BAD_ENTRIES = [
    {"nodes": {"x": "str"}},
    {"nodes": {"x": {"reason": "r", "stderr_tail": "t"}}},
    {"nodes": {"x": {"at": 5, "until": "2030-01-01T00:00:00+00:00"}}},
]
_BAD_UNTIL = {"nodes": {"x": {"at": "now", "until": "not-a-date"}}}


@pytest.mark.parametrize("fname", ["node-drain.json", "node-unreachable.json"])
@pytest.mark.parametrize(
    "content",
    ["{not json", "[1, 2]", '{"nodes": []}']
    + [json.dumps(c) for c in _BAD_ENTRIES],
)
def test_corrupt_files_read_as_empty(tmp_path, fname, content):
    _check_empty(tmp_path, fname, content)


def test_non_iso_until_is_ignored(tmp_path):
    _check_empty(tmp_path, "node-unreachable.json", json.dumps(_BAD_UNTIL))


def _check_empty(tmp_path, fname, content):
    (tmp_path / fname).write_text(content, encoding="utf-8")
    s = _state(tmp_path)
    assert s.excluded() == {}
    assert s.snapshot() == []


def test_snapshot_order_and_expiry(tmp_path):
    s = _state(tmp_path)
    s.mark_unreachable("u", "boom", task_uuid="t")
    s.drain("d", "why")
    items = s.snapshot()
    assert [i.name for i in items] == ["d", "u"]
    d, u = items
    assert (d.state, d.reason, d.until) == ("drained", "why", None)
    assert d.at == datetime.fromtimestamp(T0, tz=timezone.utc).isoformat()
    assert (u.state, u.reason) == ("unreachable", "boom")
    assert u.at == d.at
    assert datetime.fromisoformat(u.until).timestamp() == T0 + NODE_UNREACHABLE_SEC

    later = _state(tmp_path, T0 + NODE_UNREACHABLE_SEC)
    assert [i.name for i in later.snapshot()] == ["d"]
    assert list(later.excluded()) == ["d"]


def test_audit_helpers(tmp_path):
    path = tmp_path / "audit.jsonl"
    when = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    audit_node_drain_started(path, node="n", reason="r", observed_at=when)
    audit_node_drain_resumed(path, node="n", observed_at=when)
    audit_nodes_reload_failed(path, path="/x.yml", error="bad", observed_at=when)
    recs = _audit(tmp_path)
    assert [(r["event_type"], r["correlation_id"]) for r in recs] == [
        ("node_drain_started", "node:n"),
        ("node_drain_resumed", "node:n"),
        ("nodes_reload_failed", "nodes:reload"),
    ]
    for r in recs:
        assert r["observed_at"] == when.isoformat()
        ts = datetime.fromisoformat(r["timestamp"])
        assert ts.utcoffset() == timedelta(0)
        assert ts == when
    assert recs[0]["reason"] == "r"
    assert recs[2]["error"] == "bad"
