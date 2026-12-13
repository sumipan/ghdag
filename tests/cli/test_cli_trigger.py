"""Tests for ghdag.cli — AC1 - AC11.

Test approach:
- Parse validation via main(argv=[...])
- Mock DagEngine / WorkflowDispatcher; assert correct args
- Error cases assert SystemExit code
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _write_folder_workflow(parent: Path, folder_name: str, yaml_content: str) -> Path:
    wf_dir = parent / folder_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "workflow.yml").write_text(yaml_content, encoding="utf-8")
    return wf_dir


class TestTriggerNormal:
    def _write_workflow_yaml(self, workflows_dir: Path) -> None:
        yaml_content = """\
name: test-pipeline
triggers:
  - label: "pipeline:draft-ready"
    handler: brushup
  - label: "pipeline:develop-ready"
    handler: impl
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-opus-4-6
  impl:
    steps:
      - id: p1
        template: p1-implement
        model: claude-sonnet-4-6
"""
        wf_dir = _write_folder_workflow(workflows_dir, "test", yaml_content)
        (wf_dir / "brushup.md").write_text("# brushup\n", encoding="utf-8")
        (wf_dir / "p1-implement.md").write_text("# p1-implement\n", encoding="utf-8")

    def test_trigger_with_workflow_option(self, tmp_path):
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        self._write_workflow_yaml(workflows_dir)
        exec_md = tmp_path / "exec.jsonl"
        exec_md.write_text("")

        mock_dispatch_result = MagicMock()
        mock_dispatch_result.status = "dispatched"
        mock_dispatch_result.reason = ""
        mock_dispatch_result.exec_lines = [
            '{"uuid": "33333333-3333-3333-3333-333333333333", "command": "cat"}',
        ]
        issue_data = {
            "number": 10, "title": "T", "body": "", "labels": [], "url": "",
        }
        mock_github_client = MagicMock()
        mock_github_client.issue_get.return_value = issue_data
        trigger_state: dict[str, object] = {"dispatched": False, "issue": None, "dispatch_count": 0}

        class FakeDispatcher:
            def __init__(self, *args, **kwargs):
                pass

            def dispatch(self, issue, *args, **kwargs):
                trigger_state["dispatched"] = True
                trigger_state["issue"] = issue
                trigger_state["dispatch_count"] = int(trigger_state["dispatch_count"]) + 1
                return mock_dispatch_result

        with patch("ghdag.workflow.dispatcher.WorkflowDispatcher", FakeDispatcher), \
             patch(
                "ghdag.github_client.create_github_clients",
                return_value=[mock_github_client],
            ), \
             patch("ghdag.pipeline.task_queue.TaskQueue"), \
             patch("ghdag.pipeline.order.TemplateOrderBuilder"):
            from ghdag.cli import main
            main([
                "trigger", "10",
                "--handler", "impl",
                "--workflow", "test-pipeline",
                "--workflows-dir", str(workflows_dir),
                "--exec-jsonl", str(exec_md),
            ])

        mock_github_client.issue_get.assert_called_once_with(10)
        assert trigger_state["dispatched"] is True
        assert trigger_state["dispatch_count"] == 1
        assert trigger_state["issue"] == issue_data


# ---------------------------------------------------------------------------
# AC10: ghdag trigger error cases
# ---------------------------------------------------------------------------


class TestTriggerError:
    def _write_workflow_yaml(self, workflows_dir: Path) -> None:
        yaml_content = """\
name: test-pipeline
triggers:
  - label: "pipeline:draft-ready"
    handler: brushup
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-opus-4-6
"""
        wf_dir = _write_folder_workflow(workflows_dir, "test", yaml_content)
        (wf_dir / "brushup.md").write_text("# brushup\n", encoding="utf-8")

    def test_trigger_nonexistent_dir_exits_2(self, capsys):
        from ghdag.cli import main
        with pytest.raises(SystemExit) as exc:
            main([
                "trigger", "42",
                "--handler", "brushup",
                "--workflows-dir", "nonexistent/",
            ])
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert err.splitlines()[0].startswith("error[WORKFLOWS_DIR_NOT_FOUND]:")

    def test_trigger_unknown_handler_exits_2(self, tmp_path, capsys):
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        self._write_workflow_yaml(workflows_dir)

        from ghdag.cli import main
        with pytest.raises(SystemExit) as exc:
            main([
                "trigger", "42",
                "--handler", "nonexistent",
                "--workflows-dir", str(workflows_dir),
            ])
        assert exc.value.code == 2
        err_lines = capsys.readouterr().err.splitlines()
        assert err_lines[0].startswith("error[HANDLER_NOT_FOUND]:")
        assert err_lines[1].startswith("  hint: available:")

    def test_trigger_unknown_workflow_exits_2(self, tmp_path, capsys):
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        self._write_workflow_yaml(workflows_dir)

        from ghdag.cli import main
        with pytest.raises(SystemExit) as exc:
            main([
                "trigger", "42",
                "--handler", "brushup",
                "--workflow", "wrong-name",
                "--workflows-dir", str(workflows_dir),
            ])
        assert exc.value.code == 2
        assert "error[WORKFLOW_NOT_FOUND]:" in capsys.readouterr().err

    def test_trigger_skipped_exits_1(self, tmp_path, capsys):
        """exit 1 when dispatch returns skipped"""
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        self._write_workflow_yaml(workflows_dir)
        exec_md = tmp_path / "exec.jsonl"
        exec_md.write_text("")

        mock_dispatch_result = MagicMock()
        mock_dispatch_result.status = "skipped"
        mock_dispatch_result.reason = "already dispatched"
        mock_dispatch_result.exec_lines = []
        mock_dispatcher_cls = MagicMock()
        mock_dispatcher_cls.return_value.dispatch.return_value = mock_dispatch_result
        mock_github_client = MagicMock()
        mock_github_client.issue_get.return_value = {
            "number": 42, "title": "T", "body": "", "labels": [], "url": "",
        }
        mock_create_github_clients = MagicMock(return_value=[mock_github_client])

        with patch("ghdag.workflow.dispatcher.WorkflowDispatcher", mock_dispatcher_cls), \
             patch(
                 "ghdag.github_client.create_github_clients",
                 mock_create_github_clients,
             ), \
             patch("ghdag.pipeline.task_queue.TaskQueue"), \
             patch("ghdag.pipeline.order.TemplateOrderBuilder"):
            from ghdag.cli import main
            with pytest.raises(SystemExit) as exc:
                main([
                    "trigger", "42",
                    "--handler", "brushup",
                    "--workflows-dir", str(workflows_dir),
                    "--exec-jsonl", str(exec_md),
                ])
            assert exc.value.code == 1


class TestTriggerStructuredErrors:
    def test_invalid_yaml_exits_3_without_traceback(self, tmp_path, capsys):
        workflows_dir = tmp_path / "workflows"
        workflows_dir.mkdir()
        _write_folder_workflow(workflows_dir, "bad", "name: [\n")
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc:
            main([
                "trigger", "1",
                "--handler", "impl",
                "--workflows-dir", str(workflows_dir),
            ])
        assert exc.value.code == 3
        err = capsys.readouterr().err
        assert err.splitlines()[0].startswith("error[WORKFLOW_")
        assert "Traceback" not in err


_MIXED_GOOD_YAML = """\
name: good
template_dir: templates
triggers:
  - label: "good:ready"
    handler: run
handlers:
  run:
    steps:
      - template: step
        model: claude-sonnet-4-6
"""

_MIXED_BAD_YAML = """\
name: bad
template_dir: templates
triggers:
  - label: "bad:ready"
    handler: run
handlers:
  run:
    steps:
      - template: step
        engine: agy
        model: sample-model
"""


def _write_mixed_workflows(workflows_dir: Path) -> None:
    workflows_dir.mkdir(exist_ok=True)
    good_dir = _write_folder_workflow(workflows_dir, "good", _MIXED_GOOD_YAML)
    bad_dir = _write_folder_workflow(workflows_dir, "bad", _MIXED_BAD_YAML)
    for wf in (good_dir, bad_dir):
        tdir = wf / "templates"
        tdir.mkdir(exist_ok=True)
        (tdir / "step.md").write_text("# step\n", encoding="utf-8")


class TestTriggerPartialLoad:
    def test_trigger_valid_workflow_runs_when_another_is_invalid(self, tmp_path):
        """Refs Issue #9062 AC3 — trigger targets a valid workflow beside an invalid one."""
        workflows_dir = tmp_path / "workflows"
        _write_mixed_workflows(workflows_dir)
        exec_md = tmp_path / "exec.jsonl"
        exec_md.write_text("")

        mock_dispatch_result = MagicMock()
        mock_dispatch_result.status = "dispatched"
        mock_dispatch_result.reason = ""
        mock_dispatch_result.exec_lines = ['{"uuid": "1", "command": "cat"}']
        issue_data = {
            "number": 10, "title": "T", "body": "", "labels": [], "url": "",
        }
        mock_github_client = MagicMock()
        mock_github_client.issue_get.return_value = issue_data
        trigger_state: dict[str, object] = {"dispatched": False}

        class FakeDispatcher:
            def __init__(self, *args, **kwargs):
                pass

            def dispatch(self, issue, *args, **kwargs):
                trigger_state["dispatched"] = True
                return mock_dispatch_result

        with patch("ghdag.workflow.dispatcher.WorkflowDispatcher", FakeDispatcher), \
             patch(
                "ghdag.github_client.create_github_clients",
                return_value=[mock_github_client],
            ), \
             patch("ghdag.pipeline.task_queue.TaskQueue"), \
             patch("ghdag.pipeline.order.TemplateOrderBuilder"):
            from ghdag.cli import main
            main([
                "trigger", "10",
                "--handler", "run",
                "--workflow", "good",
                "--workflows-dir", str(workflows_dir),
                "--exec-jsonl", str(exec_md),
            ])

        assert trigger_state["dispatched"] is True

    def test_trigger_invalid_workflow_exits_with_its_error(self, tmp_path, capsys):
        """Refs Issue #9062 AC3 — trigger on invalid workflow reports that workflow's error."""
        workflows_dir = tmp_path / "workflows"
        _write_mixed_workflows(workflows_dir)

        from ghdag.cli import main
        with pytest.raises(SystemExit) as exc:
            main([
                "trigger", "10",
                "--handler", "run",
                "--workflow", "bad",
                "--workflows-dir", str(workflows_dir),
            ])
        assert exc.value.code == 3
        err = capsys.readouterr().err
        assert err.splitlines()[0].startswith("error[STEP_ENGINE_UNKNOWN]:")
        assert any(line.startswith("  hint:") for line in err.splitlines())


def test_trigger_selects_folder_workflow(tmp_path):
    """Refs Issue #9064 AC8 — trigger --workflow selects a folder-based definition."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    self_yaml = """\
name: a
triggers:
  - label: "a:ready"
    handler: run
handlers:
  run:
    steps:
      - template: step
        engine: shell
"""
    a_dir = _write_folder_workflow(workflows_dir, "a", self_yaml)
    (a_dir / "step.md").write_text('echo "a"\n', encoding="utf-8")
    review = workflows_dir / "review"
    review.mkdir()
    review_yaml = """\
name: review
triggers:
  - label: "review:ready"
    handler: run
handlers:
  run:
    steps:
      - template: step
        engine: shell
"""
    (review / "workflow.yml").write_text(review_yaml, encoding="utf-8")
    (review / "step.md").write_text('echo "review"\n', encoding="utf-8")
    exec_md = tmp_path / "exec.jsonl"
    exec_md.write_text("")

    mock_dispatch_result = MagicMock()
    mock_dispatch_result.status = "dispatched"
    mock_dispatch_result.reason = ""
    mock_dispatch_result.exec_lines = ['{"uuid": "1", "command": "cat"}']
    issue_data = {
        "number": 10, "title": "T", "body": "", "labels": [], "url": "",
    }
    mock_github_client = MagicMock()
    mock_github_client.issue_get.return_value = issue_data
    trigger_state: dict[str, object] = {"workflow_name": None}

    class FakeDispatcher:
        def __init__(self, workflows, *args, **kwargs):
            trigger_state["workflow_name"] = workflows[0].name

        def dispatch(self, issue, *args, **kwargs):
            return mock_dispatch_result

    with patch("ghdag.workflow.dispatcher.WorkflowDispatcher", FakeDispatcher), \
         patch(
            "ghdag.github_client.create_github_clients",
            return_value=[mock_github_client],
        ), \
         patch("ghdag.pipeline.task_queue.TaskQueue"), \
         patch("ghdag.pipeline.order.TemplateOrderBuilder"):
        from ghdag.cli import main
        main([
            "trigger", "10",
            "--handler", "run",
            "--workflow", "review",
            "--workflows-dir", str(workflows_dir),
            "--exec-jsonl", str(exec_md),
        ])

    assert trigger_state["workflow_name"] == "review"


def test_trigger_runs_folder_workflow_when_flat_yaml_is_misplaced(tmp_path, monkeypatch):
    """Refs #9240 AC7 — trigger --workflow selects folder definition beside misplaced YAML."""
    import subprocess

    from ghdag.forge.local import LocalForge

    forge_root = tmp_path / "forge"
    forge_root.mkdir()
    for args in (
        ["init"],
        ["config", "user.email", "trigger-cli@test"],
        ["config", "user.name", "Trigger CLI Test"],
    ):
        subprocess.run(["git", *args], cwd=forge_root, check=True, capture_output=True)
    (forge_root / "README").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README"], cwd=forge_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=forge_root, check=True, capture_output=True,
    )

    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    review_yaml = """\
name: review
triggers:
  - label: "review:ready"
    handler: run
handlers:
  run:
    steps:
      - id: hello
        template: step
        engine: shell
"""
    (workflows_dir / "old.yml").write_text(
        review_yaml.replace("name: review", "name: old"), encoding="utf-8",
    )
    review = _write_folder_workflow(workflows_dir, "review", review_yaml)
    (review / "step.md").write_text('echo "ok"\n', encoding="utf-8")
    queue_dir = tmp_path / "jobs"
    queue_dir.mkdir()
    exec_jsonl = queue_dir / "exec.jsonl"
    exec_jsonl.write_text("", encoding="utf-8")

    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORIES"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(forge_root))
    number = LocalForge(forge_root).issue_create("title", "body", labels=["review:ready"])

    from ghdag.cli import main
    main([
        "trigger", str(number),
        "--handler", "run",
        "--workflow", "review",
        "--workflows-dir", str(workflows_dir),
        "--exec-jsonl", str(exec_jsonl),
    ])

    lines = [ln for ln in exec_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
