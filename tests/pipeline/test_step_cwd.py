"""Python API step cwd on enqueue — Refs #10097."""

from __future__ import annotations

import json

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.core.models.workflow import StepConfig
from ghdag.io.audit import AuditContext
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue

_TEST_AUDIT = AuditContext(source="test")


def test_enqueue_writes_cwd_only_when_set(tmp_path) -> None:
    """Refs #10097 AC1."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    exec_jsonl = tmp_path / "exec.jsonl"
    api = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=str(queue_dir),
    )
    abs_cwd = str(work_dir.resolve())
    steps = [
        StepConfig(template="echo", engine="shell", id="with_cwd", cwd=abs_cwd),
        StepConfig(template="echo", engine="shell", id="without_cwd"),
    ]
    lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    records = [json.loads(line) for line in lines]
    assert records[0]["cwd"] == abs_cwd
    assert "cwd" not in records[1]


@pytest.mark.parametrize(
    "relative_part",
    ["cwd", "queue_dir"],
    ids=["relative_cwd", "relative_queue_dir"],
)
def test_enqueue_rejects_relative_cwd_or_queue_dir(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    relative_part: str,
) -> None:
    """Refs #10097 AC2."""
    monkeypatch.chdir(tmp_path)
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    exec_jsonl = tmp_path / "exec.jsonl"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    if relative_part == "cwd":
        qdir = str(queue_dir.resolve())
        step_cwd = "relative/work"
    else:
        qdir = "queue"
        step_cwd = str(work_dir.resolve())
    api = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=qdir,
    )
    steps = [StepConfig(template="echo", engine="shell", id="s1", cwd=step_cwd)]
    with pytest.raises(ConfigError) as exc_info:
        api.enqueue(steps, {}, audit_context=_TEST_AUDIT)
    assert exc_info.value.code == "STEP_CWD_INVALID"
    assert not exec_jsonl.exists() or exec_jsonl.read_text(encoding="utf-8") == ""
    assert list(queue_dir.glob("*")) == []
