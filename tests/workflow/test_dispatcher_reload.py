"""Tests for WorkflowDispatcher hot-reload and dispatch-failed audit (AC-1, AC-2, AC-4, AC-5, AC-8) — Issue #3431."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock

from ghdag_workflow_conftest_helpers import _write_folder_workflow

from ghdag.core.models.workflow import WorkflowConfig
from ghdag.core.ports.forge import ForgePort
from ghdag.pipeline.llm_pipeline import build_order_builders
from ghdag.pipeline.order import TemplateOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.dispatcher import WorkflowDispatcher
from ghdag.workflow.loader import load_workflows


def _bump_mtime_ahead(path: Path) -> None:
    stat = path.stat()
    bumped = stat.st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(bumped, bumped))


def _make_github_mock():
    github_client = MagicMock(spec=ForgePort)
    github_client.list_all_issues.return_value = []
    github_client.get_last_rate_limit.return_value = None
    return github_client


def _make_pipeline_mock():
    return MagicMock(spec=TaskQueue)


_INITIAL_YAML = """\
name: test-workflow
triggers:
  - label: "test:ready"
    handler: brushup
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-opus-4-6
polling_interval: 0
"""

_UPDATED_YAML = """\
name: test-workflow
triggers:
  - label: "test:ready"
    handler: brushup
  - label: "test:develop-ready"
    handler: impl
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-opus-4-6
  impl:
    steps:
      - template: impl
        model: claude-sonnet-4-6
polling_interval: 0
"""


def _setup_workflow_dir(tmp_path: Path, yaml_content: str, templates: list[str]) -> Path:
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir(exist_ok=True)
    wf_dir = _write_folder_workflow(workflows_dir, "test", yaml_content)
    for name in templates:
        (wf_dir / f"{name}.md").write_text(f"# {name}\n", encoding="utf-8")
    return workflows_dir


class TestAC2InvalidYamlFallback:
    def test_invalid_yaml_run_does_not_crash(self, tmp_path):
        """AC-2: dispatcher.run() does not crash when yml becomes invalid mid-run."""
        workflows_dir = _setup_workflow_dir(tmp_path, _INITIAL_YAML, ["brushup"])
        initial_workflows = load_workflows(workflows_dir)

        dispatcher = WorkflowDispatcher(
            workflows=initial_workflows,
            workflows_dir=workflows_dir,
            github_client=_make_github_mock(),
            task_queue=_make_pipeline_mock(),
            queue_dir=str(tmp_path),
        )

        # Corrupt the yml before run
        _write_folder_workflow(workflows_dir, "test", "invalid: yaml: {broken")

        dispatcher.run(max_iterations=1)  # must not raise


def _make_real_pipeline(tmp_path: Path, workflows: list[WorkflowConfig]) -> TaskQueue:
    default_template_dir = next(
        (wf.template_dir for wf in workflows if wf.template_dir), "templates"
    )
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    return TaskQueue(
        state_dir=tmp_path / ".pipeline-state",
        exec_jsonl_path=queue_dir / "exec.jsonl",
        order_builder=TemplateOrderBuilder(default_template_dir),
        queue_dir=str(queue_dir),
        order_builders=build_order_builders(workflows),
    )


def _write_workflow_bundle(
    workflows_dir: Path,
    *,
    wf_yaml: str,
    wf2_yaml: str | None = None,
    tpl_a_step: str = "from tpl_a",
    tpl_b_step: str = "from tpl_b",
) -> None:
    workflows_dir.mkdir(parents=True, exist_ok=True)
    wf_dir = _write_folder_workflow(workflows_dir, "wf", wf_yaml)
    tpl_a = wf_dir / "tpl_a"
    tpl_a.mkdir(exist_ok=True)
    (tpl_a / "step.md").write_text(tpl_a_step, encoding="utf-8")
    tpl_b = wf_dir / "tpl_b"
    tpl_b.mkdir(exist_ok=True)
    (tpl_b / "step.md").write_text(tpl_b_step, encoding="utf-8")
    if wf2_yaml is not None:
        wf2_dir = _write_folder_workflow(workflows_dir, "wf2", wf2_yaml)
        tpl_b = wf2_dir / "tpl_b"
        tpl_b.mkdir(exist_ok=True)
        (tpl_b / "step.md").write_text(tpl_b_step, encoding="utf-8")


_WF_TPL_A = """\
name: wf
template_dir: tpl_a
triggers:
  - label: "wf:ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""

_WF2_TPL_B = """\
name: wf2
template_dir: tpl_b
triggers:
  - label: "wf2:ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""

_WF_TPL_B = """\
name: wf
template_dir: tpl_b
triggers:
  - label: "wf:ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""


class TestHotReloadOrderBuilders:
    """Issue Refs #6092 — yaml mtime and order builder refresh on reload."""

    def test_reload_switches_template_dir(self, tmp_path):
        """template_dir change on reload switches builder templates (AC 6092-3)."""
        workflows_dir = tmp_path / "workflows"
        _write_workflow_bundle(workflows_dir, wf_yaml=_WF_TPL_A)
        initial = load_workflows(workflows_dir)
        task_queue = _make_real_pipeline(tmp_path, initial)
        dispatcher = WorkflowDispatcher(
            workflows=initial,
            workflows_dir=workflows_dir,
            github_client=_make_github_mock(),
            task_queue=task_queue,
            queue_dir=str(tmp_path),
        )
        assert task_queue.order_builder_for("wf").build_order("step", {}) == "from tpl_a"

        _write_folder_workflow(workflows_dir, "wf", _WF_TPL_B)
        _bump_mtime_ahead(workflows_dir / "wf" / "workflow.yml")
        dispatcher._maybe_reload_workflows()

        assert task_queue.order_builder_for("wf").build_order("step", {}) == "from tpl_b"


_WF_A = """\
name: a
template_dir: tpl_a
triggers:
  - label: "a:ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""

_WF_B_INITIAL = """\
name: b
template_dir: tpl_b
triggers:
  - label: "b:ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""

_WF_B_UPDATED = """\
name: b
template_dir: tpl_b
triggers:
  - label: "b:ready"
    handler: h
  - label: "b:extra-ready"
    handler: extra
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
  extra:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""


def test_reload_keeps_previous_definition_of_broken_file_and_applies_others(
    tmp_path: Path,
) -> None:
    """Refs Issue #9062 AC4 — per-file reload keeps prior definition for broken files."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir(parents=True)
    a_dir = _write_folder_workflow(workflows_dir, "a", _WF_A)
    b_dir = _write_folder_workflow(workflows_dir, "b", _WF_B_INITIAL)
    tpl_a = a_dir / "tpl_a"
    tpl_a.mkdir(exist_ok=True)
    (tpl_a / "step.md").write_text("a step\n", encoding="utf-8")
    tpl_b = b_dir / "tpl_b"
    tpl_b.mkdir(exist_ok=True)
    (tpl_b / "step.md").write_text("b step\n", encoding="utf-8")

    initial = load_workflows(workflows_dir)
    task_queue = _make_real_pipeline(tmp_path, initial)
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    github = _make_github_mock()
    dispatcher = WorkflowDispatcher(
        workflows=initial,
        workflows_dir=workflows_dir,
        github_client=github,
        task_queue=task_queue,
        queue_dir=str(queue_dir),
    )
    assert len(dispatcher._workflows) == 2

    _write_folder_workflow(workflows_dir, "a", "invalid: yaml: {broken")
    _write_folder_workflow(workflows_dir, "b", _WF_B_UPDATED)
    _bump_mtime_ahead(workflows_dir / "a" / "workflow.yml")
    _bump_mtime_ahead(workflows_dir / "b" / "workflow.yml")
    dispatcher._maybe_reload_workflows()

    by_name = {wf.name: wf for wf in dispatcher._workflows}
    assert len(by_name["a"].triggers) == 1
    assert by_name["a"].triggers[0].label == "a:ready"
    assert len(by_name["b"].triggers) == 2
    assert any(t.label == "b:extra-ready" for t in by_name["b"].triggers)

    audit_path = queue_dir / "audit.jsonl"
    records = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    a_failures = [
        r for r in records
        if r.get("event_type") == "workflow_load_failed" and r.get("file") == "a/workflow.yml"
    ]
    assert len(a_failures) == 1


_REVIEW_INITIAL = """\
name: review
triggers:
  - label: "review:ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""

_REVIEW_UPDATED = """\
name: review
triggers:
  - label: "review:ready"
    handler: h
  - label: "review:extra-ready"
    handler: extra
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
  extra:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""


def test_reload_detects_folder_workflow_change(tmp_path: Path) -> None:
    """Refs Issue #9064 AC9 — reload picks up edits under */workflow.yml."""
    workflows_dir = tmp_path / "workflows"
    review = workflows_dir / "review"
    review.mkdir(parents=True)
    (review / "workflow.yml").write_text(_REVIEW_INITIAL, encoding="utf-8")
    (review / "step.md").write_text("step\n", encoding="utf-8")

    initial = load_workflows(workflows_dir)
    task_queue = _make_real_pipeline(tmp_path, initial)
    dispatcher = WorkflowDispatcher(
        workflows=initial,
        workflows_dir=workflows_dir,
        github_client=_make_github_mock(),
        task_queue=task_queue,
        queue_dir=str(tmp_path),
    )
    assert len(dispatcher._workflows[0].triggers) == 1

    (review / "workflow.yml").write_text(_REVIEW_UPDATED, encoding="utf-8")
    _bump_mtime_ahead(review / "workflow.yml")
    dispatcher._maybe_reload_workflows()

    assert len(dispatcher._workflows[0].triggers) == 2


_DUP_FLAT = """\
name: dup
triggers:
  - label: "dup:ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-opus-4-6
polling_interval: 0
"""

_DUP_FOLDER = """\
name: dup
triggers:
  - label: "dup:folder-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step
        model: claude-sonnet-4-6
polling_interval: 0
"""


def test_reload_duplicate_name_keeps_running_definition(tmp_path: Path) -> None:
    """Refs #9240 — duplicate folder workflow keeps the definition that was already running."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir(parents=True)
    dup_a = _write_folder_workflow(workflows_dir, "dup", _DUP_FLAT)
    (dup_a / "step.md").write_text("step\n", encoding="utf-8")
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)

    initial = load_workflows(workflows_dir)
    task_queue = _make_real_pipeline(tmp_path, initial)
    dispatcher = WorkflowDispatcher(
        workflows=initial,
        workflows_dir=workflows_dir,
        github_client=_make_github_mock(),
        task_queue=task_queue,
        queue_dir=str(queue_dir),
    )
    assert dispatcher._workflows[0].triggers[0].label == "dup:ready"

    dup_b = _write_folder_workflow(workflows_dir, "dup-alt", _DUP_FOLDER)
    (dup_b / "step.md").write_text("step\n", encoding="utf-8")
    _bump_mtime_ahead(dup_b / "workflow.yml")
    dispatcher._maybe_reload_workflows()

    by_name = {wf.name: wf for wf in dispatcher._workflows}
    assert len(dispatcher._workflows) == 1
    assert by_name["dup"].triggers[0].label == "dup:ready"

    audit_path = queue_dir / "audit.jsonl"
    records = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    dup_failures = [
        r for r in records
        if r.get("event_type") == "workflow_load_failed"
        and r.get("code") == "WORKFLOW_NAME_DUPLICATE"
    ]
    assert len(dup_failures) == 2


def test_reload_skips_when_workflows_dir_is_missing(tmp_path: Path) -> None:
    """Refs Issue #9064 — a removed workflows dir keeps the running definitions."""
    workflows_dir = tmp_path / "workflows"
    review = workflows_dir / "review"
    review.mkdir(parents=True)
    (review / "workflow.yml").write_text(_REVIEW_INITIAL, encoding="utf-8")
    (review / "step.md").write_text("step\n", encoding="utf-8")

    initial = load_workflows(workflows_dir)
    task_queue = _make_real_pipeline(tmp_path, initial)
    dispatcher = WorkflowDispatcher(
        workflows=initial,
        workflows_dir=workflows_dir,
        github_client=_make_github_mock(),
        task_queue=task_queue,
        queue_dir=str(tmp_path),
    )

    shutil.rmtree(workflows_dir)
    dispatcher._maybe_reload_workflows()

    assert [wf.name for wf in dispatcher._workflows] == ["review"]
