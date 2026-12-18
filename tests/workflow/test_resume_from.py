from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from ghdag.core.capabilities import TEXT_ONLY
from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.workflow import StepConfig
from ghdag.io.audit import AuditContext
from ghdag.pipeline.llm_pipeline import DependencyError
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.loader import ValidationError, load_workflows

_TEST_AUDIT_CTX = AuditContext(source="test")


def _make_api() -> TaskQueue:
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp())
    queue = tmp / "queue"
    queue.mkdir(parents=True, exist_ok=True)
    order_builder = MagicMock()
    order_builder.build_order.return_value = "order content"
    return TaskQueue(
        state_dir=tmp / "state",
        exec_jsonl_path=tmp / "exec.jsonl",
        order_builder=order_builder,
        queue_dir=str(queue),
    )


def test_validate_depends_rejects_resume_from_non_ancestor():
    api = _make_api()
    steps = [
        StepConfig(id="a", template="t", model="m"),
        StepConfig(id="b", template="t", model="m"),
        StepConfig(id="c", template="t", model="m", depends=["b"], resume_from="a"),
    ]
    with pytest.raises(DependencyError, match="ancestor"):
        api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)


def test_validate_depends_allows_transitive_ancestor_resume_from():
    api = _make_api()
    steps = [
        StepConfig(id="a", template="t", model="m"),
        StepConfig(id="b", template="t", model="m", depends=["a"]),
        StepConfig(id="c", template="t", model="m", depends=["b"], resume_from="a"),
    ]
    lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
    assert len(lines) == 3


def test_loader_rejects_engine_mismatch_resume_from(tmp_path):
    wf_dir = tmp_path / "w"
    wf_dir.mkdir()
    (wf_dir / "a.md").write_text("a", encoding="utf-8")
    (wf_dir / "b.md").write_text("b", encoding="utf-8")
    (wf_dir / "workflow.yml").write_text(
        """
name: test
triggers:
  - label: "pipeline:x"
    handler: h
handlers:
  h:
    steps:
      - id: a
        template: a
        model: claude-sonnet-4-6
        engine: claude
      - id: b
        template: b
        model: auto
        engine: cursor
        depends: [a]
        resume_from: a
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="same engine"):
        load_workflows(tmp_path)


def test_loader_rejects_non_string_resume_from(tmp_path):
    wf_dir = tmp_path / "w"
    wf_dir.mkdir()
    (wf_dir / "a.md").write_text("a", encoding="utf-8")
    (wf_dir / "b.md").write_text("b", encoding="utf-8")
    (wf_dir / "workflow.yml").write_text(
        """
name: test
triggers:
  - label: "pipeline:x"
    handler: h
handlers:
  h:
    steps:
      - id: a
        template: a
        model: claude-sonnet-4-6
      - id: b
        template: b
        model: claude-sonnet-4-6
        depends: [a]
        resume_from: [a, b]
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="resume_from"):
        load_workflows(tmp_path)


def test_external_resume_fields_load(tmp_path):
    """Refs #10306 AC1 — YAML loads resume_from_task and resume_required."""
    wf_dir = tmp_path / "w"
    wf_dir.mkdir()
    (wf_dir / "a.md").write_text("a", encoding="utf-8")
    parent_uuid = "11111111-1111-1111-1111-111111111111"
    (wf_dir / "workflow.yml").write_text(
        f"""
name: test
triggers:
  - label: "pipeline:x"
    handler: h
handlers:
  h:
    steps:
      - id: a
        template: a
        model: claude-sonnet-4-6
        resume_from_task: {parent_uuid}
        resume_required: true
""",
        encoding="utf-8",
    )
    configs = load_workflows(tmp_path)
    step = configs[0].handlers["h"].steps[0]
    assert step.resume_from_task == parent_uuid
    assert step.resume_required is True


def test_resume_sources_are_mutually_exclusive(tmp_path):
    """Refs #10306 AC3 — resume_from and resume_from_task cannot both be set."""
    wf_dir = tmp_path / "w"
    wf_dir.mkdir()
    (wf_dir / "a.md").write_text("a", encoding="utf-8")
    (wf_dir / "b.md").write_text("b", encoding="utf-8")
    (wf_dir / "workflow.yml").write_text(
        """
name: test
triggers:
  - label: "pipeline:x"
    handler: h
handlers:
  h:
    steps:
      - id: a
        template: a
        model: claude-sonnet-4-6
      - id: b
        template: b
        model: claude-sonnet-4-6
        depends: [a]
        resume_from: a
        resume_from_task: 22222222-2222-2222-2222-222222222222
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="resume_from") as exc_info:
        load_workflows(tmp_path)
    assert exc_info.value.code == "STEP_RESUME_FROM_INVALID"


def test_existing_same_dispatch_resume_still_works():
    """Refs #10306 AC9 — same-dispatch resume_from still resolves to step uuid."""
    api = _make_api()
    steps = [
        StepConfig(id="a", template="t", model="m"),
        StepConfig(id="b", template="t", model="m", depends=["a"], resume_from="a"),
    ]
    lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
    records = [json.loads(line) for line in lines]
    parent_uuid = records[0]["uuid"]
    assert records[1]["annotations"]["resume_from_uuid"] == parent_uuid


def test_render_exec_command_degrades_without_resume_for_unsupported_engines():
    command = render_exec_command(
        ENGINE_SPECS["shell"],
        order_path="queue/order.md",
        prompt="p",
        model="m",
        permission=TEXT_ONLY,
        resume_session_id="sess_1",
    )
    assert "--resume" not in command
    assert "resume " not in command
