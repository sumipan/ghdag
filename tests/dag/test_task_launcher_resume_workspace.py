"""Resume workspace binding for agy (sumipan/ghdag#8339)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.launch_gates import apply_resume
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher


def _make_launcher(tmp_path: Path, *, cwd: Path | None = None) -> TaskLauncher:
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    done = jobs / "done"
    done.mkdir()
    config = DagConfig(
        exec_jsonl_path=jobs / "exec.jsonl",
        exec_done_dir=done,
        cwd=str(cwd) if cwd is not None else None,
    )
    return TaskLauncher(
        config,
        MagicMock(),
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )


def _agy_command() -> str:
    return render_exec_command(
        ENGINE_SPECS["agy"], order_path="order.md", model="m"
    )


def _resume(launcher: TaskLauncher, uuid: str, task: Task, *, cwd: str | None = None) -> None:
    apply_resume(uuid, task, session_store=launcher._session_store, effective_cwd=cwd)

def test_same_cwd_resumes(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8339 AC7."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    link = tmp_path / "workspace-link"
    link.symlink_to(ws)
    launcher = _make_launcher(tmp_path, cwd=ws)
    launcher._session_store.record(
        "parent-uuid",
        "agy",
        "sess-parent",
        cwd=str(link),
    )
    task = Task(
        uuid="child-uuid",
        command=_agy_command(),
        engine="agy",
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    _resume(launcher, "child-uuid", task, cwd=str(ws))

    assert task.annotations["resumed_session_id"] == "sess-parent"
    assert task.command.count("--resume 'sess-parent'") == 1

def test_missing_session_skips_resume(tmp_path: Path) -> None:
    """No stored session leaves the task unchanged."""
    launcher = _make_launcher(tmp_path)
    task = Task(
        uuid="child-uuid",
        command="claude -p 'continue'",
        engine="claude",
        annotations={"resume_from_uuid": "missing-parent"},
    )
    original_command = task.command
    _resume(launcher, "child-uuid", task)

    assert task.command == original_command
    assert "resumed_session_id" not in task.annotations

def test_engine_mismatch_skips_resume(tmp_path: Path) -> None:
    """A session from another engine is not resumed."""
    launcher = _make_launcher(tmp_path)
    launcher._session_store.record("parent-uuid", "codex", "sess-parent")
    task = Task(
        uuid="child-uuid",
        command="claude -p 'continue'",
        engine="claude",
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    original_command = task.command
    _resume(launcher, "child-uuid", task)

    assert task.command == original_command
    assert "resumed_session_id" not in task.annotations

def test_cwd_mismatch_skips_resume(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8339 AC8."""
    parent_ws = tmp_path / "parent"
    child_ws = tmp_path / "child"
    parent_ws.mkdir()
    child_ws.mkdir()
    launcher = _make_launcher(tmp_path, cwd=child_ws)
    launcher._session_store.record(
        "parent-uuid",
        "agy",
        "sess-parent",
        cwd=str(parent_ws),
    )
    task = Task(
        uuid="child-uuid",
        command=_agy_command(),
        engine="agy",
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    original_command = task.command
    _resume(launcher, "child-uuid", task, cwd=str(child_ws))

    assert task.command == original_command
    assert "resumed_session_id" not in task.annotations

    store = launcher._session_store
    store.record("legacy-parent", "agy", "sess-legacy")
    task2 = Task(
        uuid="child-2",
        command=original_command,
        engine="agy",
        annotations={"resume_from_uuid": "legacy-parent"},
    )
    _resume(launcher, "child-2", task2, cwd=str(child_ws))
    assert "resumed_session_id" not in task2.annotations

def test_claude_ignores_cwd(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8339 AC9."""
    parent_ws = tmp_path / "parent"
    child_ws = tmp_path / "child"
    parent_ws.mkdir()
    child_ws.mkdir()
    launcher = _make_launcher(tmp_path, cwd=child_ws)
    launcher._session_store.record(
        "parent-uuid",
        "claude",
        "sess-parent",
        cwd=str(parent_ws),
    )
    task = Task(
        uuid="child-uuid",
        command="claude -p 'continue'",
        engine="claude",
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    _resume(launcher, "child-uuid", task, cwd=str(child_ws))

    assert task.annotations["resumed_session_id"] == "sess-parent"
    assert task.command.count("--resume 'sess-parent'") == 1
