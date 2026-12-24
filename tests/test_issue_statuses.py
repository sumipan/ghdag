"""Tests for ghdag.status.issue_statuses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import ghdag.status
from ghdag.io import read_jsonl as real_read_jsonl
from ghdag.status import issue_status, issue_statuses


def _row(key: str, uuid: str, depends: list[str] | None = None) -> dict:
    return {
        "idempotency_key": key,
        "uuid": uuid,
        "depends": depends or [],
        "command": "true",
        "annotations": {"step_name": uuid},
    }


@pytest.fixture
def env(tmp_path: Path) -> dict:
    state = tmp_path / "state"
    state.mkdir()
    queue = tmp_path / "queue"
    done = queue / "done"
    done.mkdir(parents=True)
    exec_path = tmp_path / "exec.jsonl"
    audit = tmp_path / "audit.jsonl"

    rows = [
        _row("wf:impl:1", "old-a"),
        _row("wf:impl:1", "old-b", ["old-a"]),
        _row("wf:impl:1:1", "a"),
        _row("wf:impl:1:1", "b", ["a"]),
        _row("wf:review:2", "s0"),
        _row("wf:review:2", "s1", ["s0"]),
        _row("not-a-key", "x1"),
        _row("other:impl:1", "x2"),
        {"uuid": "x3", "command": "true"},
    ]
    exec_path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8",
    )
    (state / "generations.json").write_text(
        json.dumps({"wf:impl:1": 1}), encoding="utf-8",
    )
    (done / "old-a").write_text("0\n", encoding="utf-8")
    (done / "a").write_text("1\n", encoding="utf-8")
    (done / "s0").write_text("0\n", encoding="utf-8")
    audit.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "event_type": "task_waiting",
                "uuid": "s1",
                "wait_kind": "slot",
                "engines": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (queue / "exclusive.json").write_text(
        json.dumps({"uuid": "gate", "state": "waiting"}), encoding="utf-8",
    )
    return {
        "exec_jsonl_path": exec_path,
        "state_dir": state,
        "done_dir": done,
        "audit_path": audit,
        "running_dir": tmp_path / "running",
    }


def test_exported() -> None:
    assert "issue_statuses" in ghdag.status.__all__


def test_keys_and_equality_with_issue_status(env: dict) -> None:
    result = issue_statuses(workflow="wf", **env)
    assert set(result) == {("impl", 1), ("review", 2)}
    assert list(result) == sorted(result)
    for (handler, issue), value in result.items():
        assert value == issue_status(issue, handler=handler, workflow="wf", **env)


def test_generation_and_statuses(env: dict) -> None:
    result = issue_statuses(workflow="wf", **env)
    impl = result[("impl", 1)]
    assert impl.generation == 1
    assert [s.uuid for s in impl.steps] == ["a", "b"]
    assert [s.status for s in impl.steps] == ["failed", "dep_failed"]
    s1 = result[("review", 2)].steps[1]
    assert s1.status == "pending"
    assert s1.blocked_by == "gate"


def test_empty_workflow_and_missing_file(env: dict, tmp_path: Path) -> None:
    assert issue_statuses(workflow="", **env) == {}
    env["exec_jsonl_path"] = tmp_path / "missing.jsonl"
    assert issue_statuses(workflow="wf", **env) == {}


def test_noncurrent_generation_key_is_empty(env: dict) -> None:
    Path(env["exec_jsonl_path"]).write_text(
        json.dumps(_row("wf:h:5:0", "z")) + "\n", encoding="utf-8",
    )
    result = issue_statuses(workflow="wf", **env)
    assert result[("h", 5)].steps == []
    assert result[("h", 5)] == issue_status(5, handler="h", workflow="wf", **env)


def test_reads_exec_jsonl_once(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    def counting(path):
        calls.append(path)
        return real_read_jsonl(path)

    monkeypatch.setattr(ghdag.status, "read_jsonl", counting)

    def boom(*_a, **_k):
        raise AssertionError("must not be called")

    monkeypatch.setattr(
        "ghdag.io.exec_jsonl.find_records_by_idempotency_key", boom,
    )
    result = issue_statuses(workflow="wf", **env)
    assert len(calls) == 1
    assert set(result) == {("impl", 1), ("review", 2)}
