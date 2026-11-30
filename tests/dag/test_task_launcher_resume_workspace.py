"""Resume workspace binding for agy (sumipan/ghdag#8339)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.llm.compaction import CompactionResult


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


def _compaction_skipped(parent_id: str) -> CompactionResult:
    return CompactionResult(
        status="skipped",
        reason="below_threshold",
        session_id=parent_id,
        parent_session_id=parent_id,
        summary_tokens=None,
        tokens_before=0,
        tokens_after=0,
        compacted_key=None,
    )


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
    with patch(
        "ghdag.dag.task_launcher.compact_resume_session",
        return_value=_compaction_skipped("sess-parent"),
    ), patch(
        "ghdag.dag.task_launcher.write_compaction_audit"
    ):
        launcher._apply_resume_if_available(
            "child-uuid", task, cwd=str(ws)
        )

    assert task.annotations["resumed_session_id"] == "sess-parent"
    assert "--resume 'sess-parent'" in task.command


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
    with patch(
        "ghdag.dag.task_launcher.compact_resume_session",
    ) as mock_compact, patch(
        "ghdag.dag.task_launcher.write_compaction_audit",
    ) as mock_audit:
        launcher._apply_resume_if_available(
            "child-uuid", task, cwd=str(child_ws)
        )
        mock_compact.assert_not_called()

    assert task.command == original_command
    assert "resumed_session_id" not in task.annotations
    assert mock_audit.call_args.kwargs["reason"] == "cwd_mismatch"

    store = launcher._session_store
    store.record("legacy-parent", "agy", "sess-legacy")
    task2 = Task(
        uuid="child-2",
        command=original_command,
        engine="agy",
        annotations={"resume_from_uuid": "legacy-parent"},
    )
    with patch(
        "ghdag.dag.task_launcher.compact_resume_session",
    ) as mock_compact, patch(
        "ghdag.dag.task_launcher.write_compaction_audit",
    ) as mock_audit:
        launcher._apply_resume_if_available(
            "child-2", task2, cwd=str(child_ws)
        )
        mock_compact.assert_not_called()
    assert "resumed_session_id" not in task2.annotations
    assert mock_audit.call_args.kwargs["reason"] == "cwd_mismatch"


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
    with patch(
        "ghdag.dag.task_launcher.compact_resume_session",
        return_value=_compaction_skipped("sess-parent"),
    ), patch(
        "ghdag.dag.task_launcher.write_compaction_audit"
    ):
        launcher._apply_resume_if_available(
            "child-uuid", task, cwd=str(child_ws)
        )

    assert task.annotations["resumed_session_id"] == "sess-parent"
    assert "--resume 'sess-parent'" in task.command
