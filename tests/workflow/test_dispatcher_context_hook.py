"""Tests for ghdag.workflow — TC-1 to TC-11 (Issue #79 extended schema)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# TC-1: YAML parse (happy path)
# ---------------------------------------------------------------------------
from ghdag_workflow_conftest_helpers import (
    _make_dispatcher,
    _make_extended_workflow,
    _make_issue,
    _write_folder_workflow,
)

from ghdag.core.models.workflow import (
    HandlerConfig,
    StepConfig,
    TriggerConfig,
    WorkflowConfig,
)
from ghdag.core.ports.forge import ForgePort
from ghdag.pipeline.order import TemplateOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.dispatcher import ContextHookError, WorkflowDispatcher
from ghdag.workflow.loader import load_workflows


class TestTC9ContextHook:
    def test_context_hook_merges_into_template_context(self):
        """context_hook output is merged into template context"""
        workflow = WorkflowConfig(
            name="test",
            triggers=[TriggerConfig(label="pipeline:draft-ready", handler="brushup")],
            handlers={
                "brushup": HandlerConfig(
                    steps=[StepConfig(template="brushup", model="opus")],
                    context_hook="echo hook",
                ),
            },
        )
        dispatcher, _, pipeline_state, order_builder = _make_dispatcher(workflow)
        hook_calls: list[tuple[str, int]] = []

        def fake_hook(cmd, issue_number, *, workflow_dir=None):
            hook_calls.append((cmd, issue_number, workflow_dir))
            return {
                "pipeline_id": "test-123",
                "worktree_path": "/tmp/wt",
            }

        dispatcher._run_context_hook = fake_hook
        issue = _make_issue(10, ["pipeline:draft-ready"])
        handler = workflow.handlers["brushup"]
        trigger = workflow.triggers[0]
        dispatcher.dispatch(issue, workflow, handler, trigger=trigger, trigger_rank=0)

        assert hook_calls == [("echo hook", 10, None)]
        ctx = order_builder.contexts[-1]
        assert ctx["pipeline_id"] == "test-123"
        assert ctx["worktree_path"] == "/tmp/wt"
        # base context is still present
        assert ctx["issue_number"] == "10"

    def test_run_context_hook_parses_json(self):
        """_run_context_hook parses stdout JSON and returns a dict"""
        workflow = _make_extended_workflow()
        dispatcher, _, _, _ = _make_dispatcher(workflow)

        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = '{"key": "value", "num": 42}'
        with patch("ghdag.workflow.dispatcher.subprocess.run", return_value=mock_result):
            result = dispatcher._run_context_hook("echo test", 10)

        assert result == {"key": "value", "num": "42"}

    def test_run_context_hook_raises_on_invalid_json(self):
        """_run_context_hook raises ValueError on invalid JSON"""
        workflow = _make_extended_workflow()
        dispatcher, _, _, _ = _make_dispatcher(workflow)

        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "not json"
        with patch("ghdag.workflow.dispatcher.subprocess.run", return_value=mock_result):
            with pytest.raises(ContextHookError, match="JSON"):
                dispatcher._run_context_hook("echo test", 10)

    def test_run_context_hook_returns_empty_on_whitespace_stdout(self):
        """_run_context_hook returns empty dict when stdout is whitespace only"""
        workflow = _make_extended_workflow()
        dispatcher, _, _, _ = _make_dispatcher(workflow)

        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "   \n\t  "
        with patch("ghdag.workflow.dispatcher.subprocess.run", return_value=mock_result):
            result = dispatcher._run_context_hook("echo test", 10)

        assert result == {}

    def test_run_context_hook_propagates_timeout(self):
        """_run_context_hook propagates subprocess.TimeoutExpired"""
        import subprocess

        workflow = _make_extended_workflow()
        dispatcher, _, _, _ = _make_dispatcher(workflow)

        with patch(
            "ghdag.workflow.dispatcher.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="hook", timeout=30),
        ):
            with pytest.raises(subprocess.TimeoutExpired):
                dispatcher._run_context_hook("slow-cmd", 10)

    def test_dispatch_aborts_when_context_hook_fails(self):
        """dispatch does not enqueue or transition labels when context_hook fails"""
        workflow = WorkflowConfig(
            name="test",
            triggers=[TriggerConfig(label="pipeline:draft-ready", handler="brushup")],
            handlers={
                "brushup": HandlerConfig(
                    steps=[StepConfig(template="brushup", model="opus")],
                    context_hook="fail-hook",
                ),
            },
        )
        dispatcher, github_client, _, order_builder = _make_dispatcher(workflow)
        submit_calls: list = []
        dispatcher._submit_steps = lambda *args, **kwargs: submit_calls.append((args, kwargs))

        mock_result = MagicMock()
        mock_result.returncode = 7
        mock_result.stderr = "hook failed"
        with patch("ghdag.workflow.dispatcher.subprocess.run", return_value=mock_result):
            issue = _make_issue(10, ["pipeline:draft-ready"])
            handler = workflow.handlers["brushup"]
            trigger = workflow.triggers[0]
            with pytest.raises(ContextHookError):
                dispatcher.dispatch(
                    issue, workflow, handler, trigger=trigger, trigger_rank=0,
                )

        assert not submit_calls
        assert not github_client.updated_labels
        assert order_builder.build_calls == 0


def _write_hook_workflow(wf_dir: Path, *, hook_cmd: str, order_body: str) -> str:
    import json

    yaml_content = f"""\
name: wf-hook
template_dir: templates
triggers:
  - label: "wf:ready"
    handler: run
handlers:
  run:
    context_hook: {json.dumps(hook_cmd)}
    steps:
      - template: step
        model: bash
        engine: shell
"""
    wf_sub = _write_folder_workflow(wf_dir, "wf", yaml_content)
    tdir = wf_sub / "templates"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "step.md").write_text(order_body, encoding="utf-8")
    return str(tdir.resolve())


def _dispatch_hook_workflow(tmp_path: Path) -> str:
    workflow = load_workflows(tmp_path)[0]
    queue = tmp_path / "queue"
    queue.mkdir()
    template_root = Path(workflow.template_dir or tmp_path)
    task_queue = TaskQueue(
        state_dir=tmp_path / ".pipeline-state",
        exec_jsonl_path=queue / "exec.jsonl",
        order_builder=TemplateOrderBuilder(template_root),
        queue_dir=str(queue),
    )
    github = MagicMock(spec=ForgePort)
    dispatcher = WorkflowDispatcher(
        workflows=[workflow],
        github_client=github,
        task_queue=task_queue,
        queue_dir=str(queue),
    )
    issue = {
        "number": 11,
        "title": "t",
        "body": "",
        "labels": [{"name": "wf:ready"}],
        "url": "https://example/issues/11",
    }
    dispatcher.dispatch(
        issue,
        workflow,
        workflow.handlers["run"],
        trigger=workflow.triggers[0],
        trigger_rank=0,
    )
    order_files = list(queue.glob("*-shell-order-*.md"))
    assert len(order_files) == 1
    return order_files[0].read_text(encoding="utf-8")


def test_context_hook_sees_ghdag_workflow_dir(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9063 AC3."""
    expected_dir = _write_hook_workflow(
        tmp_path,
        hook_cmd=(
            "python3 -c "
            "'import json, os; print(json.dumps({\"seen\": os.environ[\"GHDAG_WORKFLOW_DIR\"]}))'"
        ),
        order_body="SEEN=${seen}\n",
    )
    order_text = _dispatch_hook_workflow(tmp_path)
    assert order_text == f"SEEN={expected_dir}\n"


def test_context_hook_output_does_not_override_workflow_dir(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9063 AC4."""
    expected_dir = _write_hook_workflow(
        tmp_path,
        hook_cmd='python3 -c "import json; print(json.dumps({\'workflow_dir\': \'/elsewhere\'}))"',
        order_body="WF_DIR=${workflow_dir}\n",
    )
    order_text = _dispatch_hook_workflow(tmp_path)
    assert order_text == f"WF_DIR={expected_dir}\n"
