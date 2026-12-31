"""TaskQueue.enqueue and step ids, on real files."""

from __future__ import annotations

import json

import pytest

from ghdag.config.env import resolve_runtime_paths
from ghdag.core.models.workflow import StepConfig
from ghdag.pipeline.llm_pipeline import DependencyError
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.io.audit import AuditContext


def _queue(tmp_path):
    exec_jsonl = tmp_path / "q" / "exec.jsonl"
    exec_jsonl.parent.mkdir(parents=True)
    paths = resolve_runtime_paths(exec_jsonl)
    queue = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=str(paths.queue_dir),
    )
    return queue, exec_jsonl


def _step(id=None):
    return StepConfig(template="t", model="m", id=id, engine="shell")


def test_duplicate_id_writes_nothing(tmp_path):
    queue, exec_jsonl = _queue(tmp_path)
    with pytest.raises(DependencyError) as ei:
        queue.enqueue([_step("a"), _step("a")], {}, audit_context=AuditContext())
    assert ei.value.code == "STEP_ID_DUPLICATE"
    assert [p for p in exec_jsonl.parent.iterdir() if p != exec_jsonl] == []
    assert not exec_jsonl.exists() or exec_jsonl.read_text().strip() == ""


def test_steps_without_id_still_enqueue(tmp_path):
    queue, exec_jsonl = _queue(tmp_path)
    uuids = queue.enqueue([_step(), _step()], {}, audit_context=AuditContext())
    assert len(uuids) == 2
    lines = [json.loads(x) for x in exec_jsonl.read_text().splitlines() if x.strip()]
    assert len(lines) == 2
