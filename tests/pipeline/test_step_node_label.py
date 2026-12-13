"""Workflow step node_label on enqueue — sumipan/ghdag#9178."""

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


def test_step_node_label_is_written_to_annotations(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/ghdag#9178 AC1."""
    yaml_content = """\
name: wf
triggers:
  - label: "pipeline:ready"
    handler: h
handlers:
  h:
    steps:
      - id: labeled
        template: step1
        model: claude-sonnet-4-6
        node_label: gpu
      - id: plain
        template: step2
        model: claude-sonnet-4-6
"""
    wf_dir = _write_folder_workflow(tmp_path, "wf", yaml_content)
    for name in ("step1", "step2"):
        (wf_dir / f"{name}.md").write_text(f"# {name}\n", encoding="utf-8")
    steps = load_workflows(tmp_path)[0].handlers["h"].steps
    api = _make_queue(tmp_path, monkeypatch)
    lines = api.enqueue(steps, {"workflow_name": "wf"}, audit_context=_TEST_AUDIT)
    labeled = json.loads(lines[0])
    plain = json.loads(lines[1])
    assert labeled["annotations"]["node_label"] == "gpu"
    assert "node_label" not in plain["annotations"]


@pytest.mark.parametrize(
    ("base_context", "expect_key"),
    [
        ({"node": "gpu"}, "gpu"),
        ({"node": ""}, None),
    ],
    ids=["resolved_gpu", "empty_after_expand"],
)
def test_step_node_label_expands_context_variable(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    base_context: dict[str, str],
    expect_key: str | None,
) -> None:
    """Refs sumipan/ghdag#9178 AC2b."""
    api = _make_queue(tmp_path, monkeypatch)
    steps = [
        StepConfig(
            template="brushup",
            model="claude-sonnet-4-6",
            node_label="${node}",
        ),
    ]
    context = dict(base_context)
    context["workflow_name"] = "wf"
    record = json.loads(
        api.enqueue(steps, context, audit_context=_TEST_AUDIT)[0]
    )
    if expect_key is None:
        assert "node_label" not in record["annotations"]
    else:
        assert record["annotations"]["node_label"] == expect_key


def test_step_node_label_undefined_variable_raises(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/ghdag#9178 AC2c."""
    api = _make_queue(tmp_path, monkeypatch)
    steps = [
        StepConfig(
            template="brushup",
            model="claude-sonnet-4-6",
            node_label="${missing}",
        ),
    ]
    with pytest.raises(TemplateVariableError) as exc_info:
        api.enqueue(steps, {"workflow_name": "wf"}, audit_context=_TEST_AUDIT)
    assert exc_info.value.code == "TEMPLATE_UNDEFINED_VARIABLE"
    assert not (tmp_path / "exec.jsonl").exists()
