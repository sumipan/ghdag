"""Workflow step node_group on enqueue — #9404."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ghdag.core.models.workflow import StepConfig
from ghdag.io.audit import AuditContext
from ghdag.pipeline.order import InlineOrderBuilder, TemplateVariableError
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.loader import load_workflows


def _write_folder_workflow(parent: Path, folder_name: str, yaml_content: str) -> Path:
    wf_dir = parent / folder_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "workflow.yml").write_text(yaml_content, encoding="utf-8")
    return wf_dir

_TEST_AUDIT = AuditContext(source="test")


def _make_templates(base_dir: Path, *names: str) -> None:
    tdir = base_dir / "templates"
    tdir.mkdir(exist_ok=True)
    for name in names:
        (tdir / f"{name}.md").write_text(f"# {name}\n", encoding="utf-8")


def _make_queue(tmp_path, monkeypatch: pytest.MonkeyPatch) -> TaskQueue:
    monkeypatch.setattr(
        "ghdag.pipeline.task_queue.file_ts",
        lambda *_a, **_k: "20260101120000",
    )
    serial = iter(range(1, 100))

    class _SeqUUID:
        def __str__(self) -> str:
            n = next(serial)
            return f"{n:08x}-0000-4000-8000-{n:012x}"

    monkeypatch.setattr(
        "ghdag.pipeline.task_queue.uuid.uuid4",
        lambda: _SeqUUID(),
    )
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    return TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=tmp_path / "exec.jsonl",
        order_builder=InlineOrderBuilder(),
        queue_dir=str(queue_dir),
    )


def test_step_node_group_expands_into_annotations(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9404 AC1."""
    yaml_content = """\
name: wf
triggers:
  - label: "pipeline:ready"
    handler: h
handlers:
  h:
    steps:
      - id: impl
        template: step1
        model: claude-sonnet-4-6
        node_label: "${node}"
        node_group: "${pipeline_id}"
"""
    wf_dir = _write_folder_workflow(tmp_path, "wf", yaml_content)
    (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
    steps = load_workflows(tmp_path)[0].handlers["h"].steps
    api = _make_queue(tmp_path, monkeypatch)
    context = {"workflow_name": "wf", "node": "impl", "pipeline_id": "p-1"}
    record = json.loads(api.enqueue(steps, context, audit_context=_TEST_AUDIT)[0])
    assert record["annotations"]["node_label"] == "impl"
    assert record["annotations"]["node_group"] == "p-1"


def test_empty_node_group_is_omitted(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9404 AC2."""
    api = _make_queue(tmp_path, monkeypatch)
    steps = [
        StepConfig(
            template="impl",
            model="claude-sonnet-4-6",
            node_group="${pipeline_id}",
        ),
    ]
    context = {"workflow_name": "wf", "pipeline_id": "  "}
    record = json.loads(api.enqueue(steps, context, audit_context=_TEST_AUDIT)[0])
    assert "node_group" not in record["annotations"]


def test_missing_variable_in_node_group_is_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9404 AC3."""
    api = _make_queue(tmp_path, monkeypatch)
    steps = [
        StepConfig(
            template="impl",
            model="claude-sonnet-4-6",
            node_group="${missing}",
        ),
    ]
    with pytest.raises(TemplateVariableError) as exc_info:
        api.enqueue(steps, {"workflow_name": "wf"}, audit_context=_TEST_AUDIT)
    assert exc_info.value.code == "TEMPLATE_UNDEFINED_VARIABLE"
    assert not (tmp_path / "exec.jsonl").exists()
