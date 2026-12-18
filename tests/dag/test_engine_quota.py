from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from ghdag_dag_conftest_helpers import RUNNING_MONO_START, RUNNING_WALL_START, MemoryHooks

from ghdag.core.stall_guard import StallTracker
from ghdag.dag.engine import DagEngine
from ghdag.dag.models import DagConfig, Task, _RunningProcess

JST = timezone(timedelta(hours=9))


class _DummyProc:
    def __init__(self) -> None:
        self.stderr = io.BytesIO(b"")
        self.returncode = None

    def poll(self):
        return None

    def terminate(self):
        return None

    def kill(self):
        return None


def _write_exec(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def _audit_event_types(audit_path: Path) -> list[str]:
    if not audit_path.exists():
        return []
    return [
        json.loads(line)["event_type"]
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_draining_one_engine_still_launches_other_engine(tmp_path: Path, fake_clock) -> None:
    exec_path = tmp_path / "jobs" / "exec.jsonl"
    done_dir = tmp_path / "jobs" / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    _write_exec(
        exec_path,
        [
            {"uuid": "claude-task", "command": "claude -p hello", "depends": []},
            {"uuid": "codex-task", "command": "codex exec -p hello", "depends": []},
        ],
    )

    config = DagConfig(exec_jsonl_path=exec_path, exec_done_dir=done_dir, poll_interval=0.01)
    hooks = MagicMock()
    engine = DagEngine(config, hooks)
    engine._quota_gate.drain(engine="claude", now=datetime(2026, 9, 2, 12, 0, tzinfo=JST))

    proc = _DummyProc()

    def stop_after_first_sleep(seconds: float) -> None:
        fake_clock.sleep(seconds)
        engine._shutdown = True

    with patch("ghdag.dag._process_host.subprocess.Popen", return_value=proc), patch(
        "ghdag.dag.engine.time.sleep", side_effect=stop_after_first_sleep
    ):
        engine.run()

    assert "claude-task" not in engine._launcher._running
    assert "codex-task" in engine._launcher._running


def test_launch_popen_failure_rolls_back_running_reservation(tmp_path: Path) -> None:
    exec_path = tmp_path / "jobs" / "exec.jsonl"
    done_dir = tmp_path / "jobs" / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    _write_exec(exec_path, [])

    config = DagConfig(exec_jsonl_path=exec_path, exec_done_dir=done_dir)
    hooks = MagicMock()
    engine = DagEngine(config, hooks)
    task = Task(uuid="task-1", command="claude -p hello", depends=[])

    with patch("ghdag.dag._process_host.subprocess.Popen", side_effect=OSError("boom")):
        with pytest.raises(OSError):
            engine._launcher.launch(task.uuid, task)

    snapshot = engine._quota_gate.snapshot()
    assert "task-1" not in snapshot.running_tasks


def test_resume_fallback_relaunches_async_without_blocking(tmp_path: Path, fake_clock) -> None:
    """Resume fallback restarts asynchronously via Popen and does not block check_completions."""
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=tmp_path / "jobs" / "done",
    )
    hooks = MagicMock()
    engine = DagEngine(config, hooks)
    task = Task(
        uuid="task-1",
        command="claude -p hello --resume 'expired-session'",
        engine="claude",
        annotations={
            "resumed_session_id": "expired-session",
            "_command_without_resume": "claude -p hello",
        },
    )
    proc = MagicMock()
    proc.poll.return_value = 1
    proc.returncode = 1
    engine._launcher._running[task.uuid] = _RunningProcess(
        uuid=task.uuid,
        task=task,
        proc=proc,
        started_at=RUNNING_WALL_START,
        started_at_mono=RUNNING_MONO_START,
        stderr_buf=io.BytesIO(b"session not found"),
    )
    engine._quota_gate.begin_run(task_uuid=task.uuid, engine="claude")

    fallback_proc = MagicMock()
    fallback_proc.poll.return_value = None
    fallback_proc.stdout = io.BytesIO(b"")
    fallback_proc.stderr = io.BytesIO(b"")

    with patch("ghdag.dag._process_host.subprocess.Popen", return_value=fallback_proc):
        engine._launcher.check_completions()

    assert fake_clock.sleeps == []
    assert task.uuid in engine._launcher._running
    assert engine._launcher._running[task.uuid].proc is fallback_proc
    assert task.annotations.get("_resume_fallback_launched") == "true"
    assert task.command == "claude -p hello"
    assert task.uuid in engine._quota_gate.snapshot().running_tasks
    assert not engine._launcher._is_resume_fallback_target(task, "session not found")


def test_resume_fallback_attaches_stall_tracker_for_cursor(
    tmp_path: Path, monkeypatch
) -> None:
    """Refs #6874."""
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=tmp_path / "jobs" / "done",
    )
    hooks = MagicMock()
    engine = DagEngine(config, hooks)
    original_command = "agent -p --force < order.md"
    task = Task(
        uuid="task-cursor-resume",
        command="agent -p --force --resume 'sid' < order.md",
        engine="cursor",
        annotations={
            "resumed_session_id": "sid",
            "_command_without_resume": original_command,
        },
    )
    proc = MagicMock()
    proc.poll.return_value = 1
    proc.returncode = 1
    engine._launcher._running[task.uuid] = _RunningProcess(
        uuid=task.uuid,
        task=task,
        proc=proc,
        started_at=RUNNING_WALL_START,
        started_at_mono=RUNNING_MONO_START,
        stderr_buf=io.BytesIO(b"session not found"),
    )
    engine._quota_gate.begin_run(task_uuid=task.uuid, engine="cursor")

    fallback_proc = MagicMock()
    fallback_proc.poll.return_value = None
    fallback_proc.pid = 5151
    fallback_proc.stdout = io.BytesIO(b"")
    fallback_proc.stderr = io.BytesIO(b"")

    with patch("ghdag.dag._process_host.subprocess.Popen", return_value=fallback_proc):
        engine._launcher.check_completions()

    rt = engine._launcher._running[task.uuid]
    assert isinstance(rt.stall_tracker, StallTracker)
    assert rt.stall_tracker._root_pid == 5151


@pytest.mark.parametrize(
    ("engine_name", "resumed_cmd", "original_cmd"),
    [
        ("claude", "claude -p hello --resume 'sid'", "claude -p hello"),
        ("cursor", "agent -p --force --resume 'sid' < order.md", "agent -p --force < order.md"),
        ("codex", "codex exec resume 'sid' --json -", "codex exec --json -"),
    ],
)
def test_resume_fallback_command_forms_unchanged_across_engines(
    tmp_path: Path,
    engine_name: str,
    resumed_cmd: str,
    original_cmd: str,
) -> None:
    """Fallback launch command shapes for claude / cursor / codex stay as _command_without_resume."""
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=tmp_path / "jobs" / "done",
    )
    hooks = MagicMock()
    engine = DagEngine(config, hooks)
    task = Task(
        uuid=f"task-{engine_name}",
        command=resumed_cmd,
        engine=engine_name,
        annotations={
            "resumed_session_id": "sid",
            "_command_without_resume": original_cmd,
        },
    )
    proc = MagicMock()
    proc.poll.return_value = 1
    proc.returncode = 1
    engine._launcher._running[task.uuid] = _RunningProcess(
        uuid=task.uuid,
        task=task,
        proc=proc,
        started_at=RUNNING_WALL_START,
        started_at_mono=RUNNING_MONO_START,
        stderr_buf=io.BytesIO(b"session not found"),
    )
    engine._quota_gate.begin_run(task_uuid=task.uuid, engine=engine_name)

    fallback_proc = MagicMock()
    fallback_proc.poll.return_value = None
    fallback_proc.stdout = io.BytesIO(b"")
    fallback_proc.stderr = io.BytesIO(b"")

    popen_calls: list[tuple[tuple, dict]] = []

    def record_popen(*args, **kwargs):
        popen_calls.append((args, kwargs))
        return fallback_proc

    with patch("ghdag.dag._process_host.subprocess.Popen", side_effect=record_popen):
        engine._launcher.check_completions()

    assert len(popen_calls) == 1
    launched = popen_calls[0]
    assert launched[0][0] == ["bash", "-o", "pipefail", "-c", original_cmd]
    assert launched[1].get("start_new_session") is True


def test_enqueue_records_are_kept_without_task_ledger(tmp_path: Path) -> None:
    """Paused engines do not block append_task; admission fails only at launch (Refs #7888)."""
    exec_path = tmp_path / "jobs" / "exec.jsonl"
    done_dir = tmp_path / "jobs" / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    _write_exec(exec_path, [])

    config = DagConfig(exec_jsonl_path=exec_path, exec_done_dir=done_dir)
    hooks = MagicMock()
    engine = DagEngine(config, hooks)
    engine._quota_gate.report(
        engine="claude",
        status="paused",
        observed_at=datetime(2026, 9, 2, 12, 0, tzinfo=JST),
        resume_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
    )
    record = {"uuid": "task-1", "command": "claude -p hello", "engine": "claude", "depends": []}
    engine.append_task(json.dumps(record))

    text = exec_path.read_text(encoding="utf-8")
    assert '"uuid": "task-1"' in text
    assert engine._quota_gate.begin_run(task_uuid="task-1", engine="claude").allowed is False


def test_runtime_quota_error_pauses_engine_without_task_ledger(tmp_path: Path) -> None:
    """Engine JSON quota errors pause the engine with no done marker or task ledger (Refs #7888)."""
    done_dir = tmp_path / "jobs" / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    config = DagConfig(exec_jsonl_path=tmp_path / "exec.jsonl", exec_done_dir=done_dir)
    hooks = MemoryHooks()
    engine = DagEngine(config, hooks)

    result_file = tmp_path / "result.md"
    result_file.write_text("placeholder", encoding="utf-8")
    resume_at = datetime(2026, 11, 24, 12, 0, tzinfo=JST)
    stdout = (
        b'{"is_error":true,"error":{"message":"quota exhausted. Try again at '
        + resume_at.isoformat().encode("utf-8")
        + b'"}}'
    )
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.returncode = 0
    task = Task(uuid="runtime-1", command="claude -p hi", engine="claude", result_path=str(result_file))
    rt = _RunningProcess(
        uuid=task.uuid,
        task=task,
        proc=proc,
        started_at=RUNNING_WALL_START,
        started_at_mono=RUNNING_MONO_START,
        stderr_buf=io.BytesIO(b""),
        stdout_buf=io.BytesIO(stdout),
    )
    engine._launcher._running[task.uuid] = rt
    engine._quota_gate.begin_run(task_uuid=task.uuid, engine="claude")

    engine._launcher.check_completions()

    assert hooks.failures == []
    assert not result_file.exists()
    assert not (done_dir / task.uuid).exists()
    snapshot = engine._quota_gate.snapshot(now=resume_at - timedelta(hours=1))
    assert snapshot.engines["claude"].status == "paused"


def test_required_resume_runtime_failure_does_not_fallback(
    tmp_path: Path, fake_clock
) -> None:
    """Refs #10306 AC7 — required resume must not fresh-fallback on session loss."""
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=tmp_path / "jobs" / "done",
    )
    hooks = MagicMock()
    engine = DagEngine(config, hooks)
    task = Task(
        uuid="task-required-resume",
        command="claude -p hello --resume 'expired-session'",
        engine="claude",
        annotations={
            "resumed_session_id": "expired-session",
            "_command_without_resume": "claude -p hello",
            "resume_required": "true",
        },
    )
    proc = MagicMock()
    proc.poll.return_value = 1
    proc.returncode = 1
    engine._launcher._running[task.uuid] = _RunningProcess(
        uuid=task.uuid,
        task=task,
        proc=proc,
        started_at=RUNNING_WALL_START,
        started_at_mono=RUNNING_MONO_START,
        stderr_buf=io.BytesIO(b"session not found"),
    )
    engine._quota_gate.begin_run(task_uuid=task.uuid, engine="claude")

    with patch("ghdag.dag._process_host.subprocess.Popen") as popen:
        engine._launcher.check_completions()
        popen.assert_not_called()

    assert task.annotations.get("_resume_runtime_failed") == "true"
    assert task.uuid not in engine._launcher._running


