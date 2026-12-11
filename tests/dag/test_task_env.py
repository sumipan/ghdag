"""Launched tasks receive their identity via GHDAG_TASK_UUID / GHDAG_RESULT_PATH (Refs #3515)."""
from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

import pytest
import yaml

from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher, _task_env


def test_task_env_deny_from_project_config(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9623 AC2."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHDAG_TASK_ENV_DENY", raising=False)
    monkeypatch.delenv("GHDAG_TASK_ENV_ALLOW", raising=False)
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir(parents=True)
    (project_dir / "config.yml").write_text(
        yaml.safe_dump({"task_env_deny": ["SECRET_*"]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("SECRET_X", "hidden")
    monkeypatch.setenv("PUBLIC_X", "visible")
    task = Task(
        uuid="u-deny",
        command="true",
        engine="shell",
        model="bash",
        result_path="/tmp/out.md",
    )
    env = _task_env("u-deny", task)
    assert "SECRET_X" not in env
    assert env.get("PUBLIC_X") == "visible"


def test_task_env_without_result_path_is_empty_string():
    task = Task(uuid="u-2", command="true", engine="shell", model="bash", result_path=None)
    assert _task_env("u-2", task)["GHDAG_RESULT_PATH"] == ""


def _make_launcher(tmp_path) -> TaskLauncher:
    done = tmp_path / "jobs" / "done"
    done.mkdir(parents=True, exist_ok=True)
    (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=done,
        task_timeout=3600.0,
        kill_grace=10.0,
    )
    return TaskLauncher(
        config,
        hooks=MagicMock(),
        circuit_breaker=CircuitBreakerPolicy(float("inf"), 2**31),
        fanout_manager=MagicMock(),
        promote_fn=MagicMock(),
    )


@patch("ghdag.dag._process_host.subprocess.Popen")
def test_launch_passes_task_env_to_child(mock_popen, tmp_path, monkeypatch) -> None:
    """TaskLauncher.launch passes _task_env(...) as env= to subprocess.Popen."""
    monkeypatch.setenv("PARENT_MARKER", "kept")
    proc = MagicMock()
    proc.pid = 99
    proc.stderr = io.BytesIO(b"")
    mock_popen.return_value = proc
    launcher = _make_launcher(tmp_path)
    task = Task(
        uuid="u-launch",
        command="echo hi",
        engine="shell",
        result_path="/tmp/out.md",
    )
    assert launcher.launch("u-launch", task) is True
    assert mock_popen.called
    env = mock_popen.call_args.kwargs["env"]
    assert env["GHDAG_TASK_UUID"] == "u-launch"
    assert env["GHDAG_RESULT_PATH"] == "/tmp/out.md"
    assert env["PARENT_MARKER"] == "kept"


@pytest.mark.parametrize(
    "policy",
    [
        {"allow": "PATH"},
        {"deny": "GHDAG_*"},
    ],
    ids=["allow_path", "deny_ghdag_prefix"],
)
def test_task_env_sets_workflow_dir_under_env_policy(monkeypatch, policy) -> None:
    """Refs sumipan/ghdag#9063 AC6."""
    monkeypatch.delenv("GHDAG_TASK_ENV_ALLOW", raising=False)
    monkeypatch.delenv("GHDAG_TASK_ENV_DENY", raising=False)
    if "allow" in policy:
        monkeypatch.setenv("GHDAG_TASK_ENV_ALLOW", policy["allow"])
    if "deny" in policy:
        monkeypatch.setenv("GHDAG_TASK_ENV_DENY", policy["deny"])
    monkeypatch.setenv("PATH", "/bin")
    wf_dir = "/abs/workflow/templates"
    task = Task(
        uuid="u-wf",
        command="true",
        engine="shell",
        model="bash",
        result_path="/tmp/out.md",
        annotations={"workflow_dir": wf_dir},
    )
    env = _task_env("u-wf", task)
    assert env["GHDAG_WORKFLOW_DIR"] == wf_dir


def test_task_env_drops_inherited_workflow_dir_without_annotation(monkeypatch) -> None:
    """Refs sumipan/ghdag#9063 AC7."""
    monkeypatch.setenv("GHDAG_WORKFLOW_DIR", "/inherited/workflow")
    task = Task(
        uuid="u-direct",
        command="true",
        engine="shell",
        model="bash",
        result_path="/tmp/out.md",
    )
    env = _task_env("u-direct", task)
    assert "GHDAG_WORKFLOW_DIR" not in env
