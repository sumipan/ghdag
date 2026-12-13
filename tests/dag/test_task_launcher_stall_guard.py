"""TaskLauncher wiring for engine stall guard (issue #4931)."""

from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

from ghdag.core.stall_guard import StallEvent, StallTracker
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task, _RunningProcess
from ghdag.dag.task_launcher import TaskLauncher


class _FakeClock:
    def __init__(self, mono: float = 10_000.0, wall: float = 1_700_000_000.0) -> None:
        self._mono = mono
        self._wall = wall

    def monotonic(self) -> float:
        return self._mono

    def time(self) -> float:
        return self._wall

    def advance(self, sec: float) -> None:
        self._mono += sec
        self._wall += sec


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
def test_cursor_launch_creates_stall_tracker(mock_popen, tmp_path) -> None:
    proc = MagicMock()
    proc.pid = 4242
    proc.stderr = io.BytesIO(b"")
    mock_popen.return_value = proc
    launcher = _make_launcher(tmp_path)
    task = Task(uuid="u1", command="agent -p x", engine="cursor")
    assert launcher.launch("u1", task) is True
    rt = launcher._running["u1"]
    assert rt.stall_tracker is not None
    assert rt.stall_tracker._root_pid == 4242


def test_check_completions_invokes_tracker_and_writes_audit(
    tmp_path, caplog, monkeypatch,
) -> None:
    clock = _FakeClock(mono=10_000.0)
    monkeypatch.setattr("ghdag.dag.task_launcher.time", clock)
    launcher = _make_launcher(tmp_path)
    proc = MagicMock()
    proc.poll.return_value = None
    task = Task(uuid="stall-uuid", command="agent", engine="cursor")
    mock_tracker = MagicMock(spec=StallTracker)
    mock_tracker.check.return_value = [
        StallEvent(pid=99, stalled_sec=180.0, parent_args_head="zsh -c snap"),
    ]
    rt = _RunningProcess(
        uuid="stall-uuid",
        task=task,
        proc=proc,
        started_at=1_700_000_000.0,
        started_at_mono=10_000.0,
        stderr_buf=io.BytesIO(b""),
        stall_tracker=mock_tracker,
    )
    launcher._running["stall-uuid"] = rt

    with caplog.at_level("WARNING"):
        launcher.check_completions()

    mock_tracker.check.assert_called_once()
    assert any("[stall-guard]" in r.message for r in caplog.records)
    audit_path = tmp_path / "jobs" / "audit.jsonl"
    assert audit_path.exists()
    line = audit_path.read_text(encoding="utf-8").strip()
    record = json.loads(line)
    assert record["event_type"] == "stall_guard"
    assert record["uuid"] == "stall-uuid"
    assert "task_uuid" not in record
    assert record["pid"] == 99


