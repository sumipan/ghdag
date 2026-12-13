"""Tests for --state-dir option on ghdag trigger and watch commands (AC-1 to AC-4)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _write_folder_workflow(parent: Path, folder_name: str, yaml_content: str) -> Path:
    wf_dir = parent / folder_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "workflow.yml").write_text(yaml_content, encoding="utf-8")
    return wf_dir

_WORKFLOW_YAML = """
name: host
template_dir: templates
polling_interval: 30
triggers:
  - label: develop-ready
    handler: impl
handlers:
  impl:
    steps:
      - id: p1
        template: p1
        model: claude-opus-4-6
""".strip()


def _setup_workflow_dir(root: Path) -> Path:
    workflows_dir = root / "workflows"
    workflows_dir.mkdir(exist_ok=True)
    host_dir = _write_folder_workflow(workflows_dir, "host", _WORKFLOW_YAML)
    templates = host_dir / "templates"
    templates.mkdir(exist_ok=True)
    (templates / "p1.md").write_text("order ${issue_number}", encoding="utf-8")
    return workflows_dir


def _trigger_args(exec_jsonl: str, workflows_dir: str, state_dir=None) -> MagicMock:
    args = MagicMock()
    args.exec_jsonl = exec_jsonl
    args.state_dir = state_dir
    args.workflows_dir = workflows_dir
    args.issue_number = 1
    args.handler = "impl"
    args.workflow = None
    args.redispatch = False
    args.reason = None
    return args


def _watch_args(exec_jsonl: str, workflows_dir: str, state_dir=None) -> MagicMock:
    args = MagicMock()
    args.exec_jsonl = exec_jsonl
    args.state_dir = state_dir
    args.workflows_dir = workflows_dir
    args.interval = 30.0
    args.once = True
    args.pause_file = None
    return args


class _CaptureStateDir(Exception):
    """Raised by the TaskQueue mock to capture state_dir and stop execution."""
    def __init__(self, state_dir):
        self.state_dir = str(state_dir)


def _make_pipeline_state_mock(captured: dict):
    """Returns a TaskQueue side_effect that records state_dir and aborts."""
    def _mock(state_dir, exec_jsonl_path, **kwargs):
        captured["state_dir"] = str(state_dir)
        raise _CaptureStateDir(state_dir)
    return _mock


class TestTriggerStateDirDerivation:
    """AC-1 to AC-3: ghdag trigger uses correct state_dir."""

    @pytest.fixture(autouse=True)
    def _local_forge_env(self, tmp_path, monkeypatch):
        """Run without GitHub credentials by selecting the local forge."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.setenv("GHDAG_FORGE", "local")
        monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path / "forge"))

    def test_trigger_absolute_exec_jsonl_derives_state_dir_from_repo_root(self, tmp_path, monkeypatch):
        """State dir is exec_jsonl.parent.parent/.pipeline-state, not cwd."""
        from ghdag.cli.commands.trigger import cmd_trigger

        worktree = tmp_path / "worktree"
        worktree.mkdir()
        monkeypatch.chdir(worktree)

        repo_root = tmp_path / "repo"
        exec_jsonl = repo_root / "jobs" / "exec.jsonl"
        exec_jsonl.parent.mkdir(parents=True)
        exec_jsonl.write_text("", encoding="utf-8")

        workflows_dir = _setup_workflow_dir(repo_root)
        captured = {}

        with patch("ghdag.pipeline.task_queue.TaskQueue", side_effect=_make_pipeline_state_mock(captured)):
            try:
                args = _trigger_args(str(exec_jsonl), str(workflows_dir), state_dir=None)
                cmd_trigger(args)
            except _CaptureStateDir:
                pass

        expected = str(repo_root / ".pipeline-state")
        assert captured.get("state_dir") == expected, (
            f"Expected state_dir={expected!r}, got {captured.get('state_dir')!r}. "
            "State dir must be derived from exec_jsonl's parent's parent, not cwd."
        )

    def test_trigger_explicit_state_dir_overrides_derived_path(self, tmp_path, monkeypatch):
        """Explicit --state-dir takes priority over derivation from --exec-jsonl."""
        from ghdag.cli.commands.trigger import cmd_trigger

        monkeypatch.chdir(tmp_path)

        exec_jsonl = tmp_path / "jobs" / "exec.jsonl"
        exec_jsonl.parent.mkdir(parents=True)
        exec_jsonl.write_text("", encoding="utf-8")
        workflows_dir = _setup_workflow_dir(tmp_path)

        custom_state_dir = str(tmp_path / "custom-state")
        captured = {}

        with patch("ghdag.pipeline.task_queue.TaskQueue", side_effect=_make_pipeline_state_mock(captured)):
            try:
                args = _trigger_args(str(exec_jsonl), str(workflows_dir), state_dir=custom_state_dir)
                cmd_trigger(args)
            except _CaptureStateDir:
                pass

        assert captured.get("state_dir") == custom_state_dir, (
            f"Expected state_dir={custom_state_dir!r}, got {captured.get('state_dir')!r}."
        )

    def test_trigger_relative_exec_jsonl_uses_cwd_pipeline_state(self, tmp_path, monkeypatch):
        """cwd=repo-root, relative --exec-jsonl jobs/exec.jsonl → cwd/.pipeline-state."""
        from ghdag.cli.commands.trigger import cmd_trigger

        monkeypatch.chdir(tmp_path)

        exec_jsonl = tmp_path / "jobs" / "exec.jsonl"
        exec_jsonl.parent.mkdir(parents=True)
        exec_jsonl.write_text("", encoding="utf-8")
        workflows_dir = _setup_workflow_dir(tmp_path)

        captured = {}

        with patch("ghdag.pipeline.task_queue.TaskQueue", side_effect=_make_pipeline_state_mock(captured)):
            try:
                args = _trigger_args("jobs/exec.jsonl", str(workflows_dir), state_dir=None)
                cmd_trigger(args)
            except _CaptureStateDir:
                pass

        expected = str(tmp_path / ".pipeline-state")
        assert captured.get("state_dir") == expected, (
            f"Expected state_dir={expected!r} (same as legacy cwd-relative), "
            f"got {captured.get('state_dir')!r}."
        )


class TestWatchStateDirDerivation:
    """AC-4: ghdag watch has the same --state-dir behavior as trigger."""

    def test_watch_explicit_state_dir_overrides_derived_path(self, tmp_path, monkeypatch):
        """watch: explicit --state-dir overrides derivation."""
        from ghdag.cli.commands.watch import cmd_watch

        monkeypatch.chdir(tmp_path)

        exec_jsonl = tmp_path / "jobs" / "exec.jsonl"
        exec_jsonl.parent.mkdir(parents=True)
        exec_jsonl.write_text("", encoding="utf-8")
        workflows_dir = _setup_workflow_dir(tmp_path)

        custom_state_dir = str(tmp_path / "custom-state")
        captured = {}
        mock_github_clients = MagicMock()

        with patch("ghdag.pipeline.task_queue.TaskQueue", side_effect=_make_pipeline_state_mock(captured)):
            with patch("ghdag.github_client.create_github_clients", return_value=mock_github_clients):
                try:
                    args = _watch_args(str(exec_jsonl), str(workflows_dir), state_dir=custom_state_dir)
                    cmd_watch(args)
                except (_CaptureStateDir, SystemExit, Exception):
                    pass

        assert captured.get("state_dir") == custom_state_dir, (
            f"watch: Expected state_dir={custom_state_dir!r}, got {captured.get('state_dir')!r}."
        )
