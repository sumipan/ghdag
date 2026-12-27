"""DAG writers routed through ghdag.io.atomic leave expected bytes and no *.tmp files."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ghdag.core.models.dag import DagConfig, Task
from ghdag.core.models.metrics import TaskMetrics
from ghdag.dag._node_groups import NodeGroups
from ghdag.dag.completion_apply import (
    _persist_failure_stderr,
    stderr_payload_bytes,
)
from ghdag.dag.engine import DagEngine
from ghdag.dag.fanout_manager import FanOutManager
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.launch_gates import QuotaWaitingGate
from ghdag.io.atomic import atomic_write_text
from ghdag.quota import QuotaGate
from ghdag.status import EXCLUSIVE_STATE_FILE


def _no_tmp(directory: Path) -> None:
    assert list(directory.glob("*.tmp")) == []


def test_node_groups_save_content_and_no_tmp(tmp_path: Path) -> None:
    path = tmp_path / "node-groups.json"
    fixed_now = 1_700_000_000.0
    groups = NodeGroups(path, now_fn=lambda: fixed_now)
    groups.acquire("g1", "node-a", "label-b")

    payload = {
        "version": 1,
        "groups": {
            "g1": {
                "node": "node-a",
                "label": "label-b",
                "holding": True,
                "last_used": fixed_now,
            }
        },
    }
    assert path.read_text(encoding="utf-8") == json.dumps(payload)
    _no_tmp(path.parent)


def test_fanout_pending_content_and_no_tmp(tmp_path: Path) -> None:
    exec_jsonl = tmp_path / "exec.jsonl"
    exec_jsonl.touch()
    config = DagConfig(
        exec_jsonl_path=exec_jsonl,
        quota_state_path=tmp_path / "quota-gate.json",
    )
    mgr = FanOutManager(
        config,
        DefaultHooks(),
        append_task_fn=lambda _uuid, _line: None,
        promote_fn=lambda _gate: None,
    )
    parent = "parent-uuid"
    metrics = TaskMetrics(
        uuid=parent,
        engine="claude",
        model="opus",
        wall_time_sec=2.5,
        token_count=100,
        status="success",
        started_at=10.0,
        finished_at=12.5,
    )
    mgr._pending[parent] = {"child-b", "child-a"}
    mgr._metrics[parent] = metrics
    mgr._write_fanout_pending(parent)

    path = mgr._fanout_pending_path(parent)
    expected = {
        "children": ["child-a", "child-b"],
        "metrics": FanOutManager._metrics_to_dict(metrics),
    }
    assert json.loads(path.read_text(encoding="utf-8")) == expected
    _no_tmp(path.parent)


def test_quota_waiting_file_content_and_no_tmp(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    gate = QuotaWaitingGate(state_dir, [QuotaGate(tmp_path / "quota-gate.json")])
    gate.enter("task-1", ("claude", "gemini"))
    path = gate._waiting_path("task-1")
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "engines": ["claude", "gemini"],
    }
    _no_tmp(path.parent)

    gate.enter("task-2", ("claude",), wait_kind="slot")
    path2 = gate._waiting_path("task-2")
    assert json.loads(path2.read_text(encoding="utf-8")) == {
        "engines": ["claude"],
        "wait_kind": "slot",
    }
    _no_tmp(path2.parent)


@dataclass
class _FakeProc:
    pid: int


def test_task_launcher_running_files_content_and_no_tmp(tmp_path: Path) -> None:
    exec_jsonl = tmp_path / "exec.jsonl"
    exec_jsonl.touch()
    eng = DagEngine(
        DagConfig(
            exec_jsonl_path=exec_jsonl,
            quota_state_path=tmp_path / "quota-gate.json",
        )
    )
    launcher = eng._launcher
    task = Task(uuid="u1", command="echo hi")
    launcher._write_pending_running_file("u1", task, "claude", node="n1")
    pending = json.loads(launcher._running_path("u1").read_text(encoding="utf-8"))
    assert "pid" not in pending and "pgid" not in pending
    assert pending["engine"] == "claude"
    assert pending["node"] == "n1"
    assert pending["has_resume"] is False
    assert "started_at" in pending
    _no_tmp(launcher._running_path("u1").parent)

    launcher._write_running_file("u1", _FakeProc(pid=9999), task, "claude", node="n1")

    path = launcher._running_path("u1")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["pid"] == 9999
    assert data["engine"] == "claude"
    assert data["node"] == "n1"
    assert data["has_resume"] is False
    assert "started_at" in data
    _no_tmp(path.parent)

    atomic_write_text(path, json.dumps({**data, "interrupted_at": "old"}))
    launcher._running = {"u1": None}  # type: ignore[assignment]
    recorded = launcher.mark_interrupted_all()
    assert recorded == ["u1"]
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["pid"] == 9999
    assert "interrupted_at" in updated
    assert updated["interrupted_at"] != "old"
    _no_tmp(path.parent)


def test_completion_apply_stderr_artifact_and_no_tmp(tmp_path: Path) -> None:
    exec_jsonl = tmp_path / "exec.jsonl"
    exec_jsonl.touch()
    config = DagConfig(
        exec_jsonl_path=exec_jsonl,
        quota_state_path=tmp_path / "quota-gate.json",
    )
    diagnostic = "engine failed: secret-token leaked"
    rel = _persist_failure_stderr(config, "uuid-1", 0, diagnostic)
    assert rel is not None
    queue_dir = exec_jsonl.parent
    artifact = queue_dir / rel
    assert artifact.read_bytes() == stderr_payload_bytes(diagnostic)
    _no_tmp(artifact.parent)


def test_engine_exclusive_state_content_and_no_tmp(tmp_path: Path) -> None:
    exec_jsonl = tmp_path / "exec.jsonl"
    exec_jsonl.touch()
    eng = DagEngine(
        DagConfig(
            exec_jsonl_path=exec_jsonl,
            quota_state_path=tmp_path / "quota-gate.json",
        )
    )
    eng._write_exclusive_state("gate-uuid")
    path = eng._state_dir() / EXCLUSIVE_STATE_FILE
    assert path.read_text(encoding="utf-8") == json.dumps(
        {"uuid": "gate-uuid", "state": "waiting"},
        separators=(",", ":"),
    )
    _no_tmp(path.parent)