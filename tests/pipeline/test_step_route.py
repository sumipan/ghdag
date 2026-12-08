"""Workflow step route annotations on enqueue — sumipan/ghdag#8361."""

from __future__ import annotations

import json

import pytest

from ghdag.core.capabilities import PERMISSIONS
from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.workflow import StepConfig
from ghdag.io.audit import AuditContext
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue

_TEST_AUDIT = AuditContext(source="test")


def _make_queue(tmp_path, monkeypatch: pytest.MonkeyPatch) -> TaskQueue:
    monkeypatch.setattr(
        "ghdag.pipeline.task_queue.file_ts",
        lambda *_a, **_k: "20260101120000",
    )
    fixed_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    class _FixedUUID:
        def __str__(self) -> str:
            return fixed_uuid

    monkeypatch.setattr(
        "ghdag.pipeline.task_queue.uuid.uuid4",
        lambda: _FixedUUID(),
    )
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    return TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=tmp_path / "exec.jsonl",
        order_builder=InlineOrderBuilder(),
        queue_dir=str(queue_dir),
    )


def test_exec_record_has_route_commands(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/ghdag#8361 AC6."""
    api = _make_queue(tmp_path, monkeypatch)
    steps = [
        StepConfig(
            id="search",
            template="search",
            permission="web_research",
            engine="claude",
            model="claude-sonnet-4-6",
            route=[
                ("claude", "claude-sonnet-4-6"),
                ("cursor", "gemini-3.8-flash-high"),
            ],
        ),
    ]
    lines = api.enqueue(steps, {"workflow_name": "wf"}, audit_context=_TEST_AUDIT)
    record = json.loads(lines[0])
    route = record["annotations"]["route"]
    assert len(route) == 2
    assert record["engine"] == route[0]["engine"]
    assert record["command"] == route[0]["command"]
    assert "claude-result" in record["result_path"]

    order_name = "20260101120000-claude-order-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.md"
    order_path = f"{tmp_path / 'queue'}/{order_name}"
    perm = PERMISSIONS["web_research"]
    for entry, (eng, model) in zip(route, steps[0].route or [], strict=True):
        spec = ENGINE_SPECS[eng]
        expected = render_exec_command(
            spec,
            order_path=order_path,
            model=model,
            permission=perm,
            isolation=False,
        )
        assert entry["command"] == expected
        assert entry["engine"] == spec.name


def test_route_step_keeps_node_label(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/ghdag#9178 AC3."""
    api = _make_queue(tmp_path, monkeypatch)
    steps = [
        StepConfig(
            id="search",
            template="search",
            permission="web_research",
            node_label="gpu",
            route=[
                ("claude", "claude-sonnet-4-6"),
                ("cursor", "gemini-3.8-flash-high"),
            ],
        ),
    ]
    record = json.loads(api.enqueue(steps, {}, audit_context=_TEST_AUDIT)[0])
    annotations = record["annotations"]
    assert len(annotations["route"]) == 2
    assert annotations["node_label"] == "gpu"


def test_single_engine_record_has_no_route(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/ghdag#8361 AC7."""
    api = _make_queue(tmp_path, monkeypatch)
    steps = [
        StepConfig(
            template="brushup",
            model="claude-sonnet-4-6",
            engine="claude",
        ),
    ]
    record = json.loads(api.enqueue(steps, {}, audit_context=_TEST_AUDIT)[0])
    assert "route" not in record["annotations"]
