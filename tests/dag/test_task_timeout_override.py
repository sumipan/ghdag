"""Per-task timeout_sec annotation override tests (issue #2895)."""

from __future__ import annotations

import io
from dataclasses import dataclass, field

import pytest

from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task, _RunningProcess
from ghdag.dag.task_launcher import TaskLauncher


@dataclass
class _RecordingProc:
    """Leader-only fake (pid=None): no real killpg; records signals it receives."""

    pid: None = None
    signals: list[str] = field(default_factory=list)

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.signals.append("TERM")

    def kill(self) -> None:
        self.signals.append("KILL")


class _FakeClock:
    def __init__(self, mono: float = 20_000.0, wall: float = 1_700_000_000.0) -> None:
        self._mono = mono
        self._wall = wall

    def monotonic(self) -> float:
        return self._mono

    def time(self) -> float:
        return self._wall

    def advance(self, sec: float) -> None:
        self._mono += sec
        self._wall += sec


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    clock = _FakeClock()
    monkeypatch.setattr("ghdag.dag.task_launcher.time", clock)
    return clock


def _make_launcher(tmp_path, *, task_timeout: float | None = 600.0, kill_grace: float = 10.0) -> TaskLauncher:
    done = tmp_path / "jobs" / "done"
    done.mkdir(parents=True, exist_ok=True)
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=done,
        task_timeout=task_timeout,
        kill_grace=kill_grace,
    )
    from unittest.mock import MagicMock

    return TaskLauncher(
        config,
        hooks=MagicMock(),
        circuit_breaker=CircuitBreakerPolicy(float("inf"), 2**31),
        fanout_manager=MagicMock(),
        promote_fn=MagicMock(),
    )


def _make_running_task(
    clock: _FakeClock,
    *,
    elapsed_sec: float,
    annotations: dict[str, str] | None = None,
    term_sent_at: float | None = None,
) -> _RunningProcess:
    proc = _RecordingProc()
    task = Task(
        uuid="test-uuid",
        command="sleep 60",
        annotations=annotations or {},
    )
    return _RunningProcess(
        uuid="test-uuid",
        task=task,
        proc=proc,
        started_at=clock.time() - elapsed_sec,
        started_at_mono=clock.monotonic() - elapsed_sec,
        stderr_buf=io.BytesIO(b""),
        retry_depth=0,
        term_sent_at=term_sent_at,
    )




class TestCheckCompletionsTimeoutOverride:




    def test_annotation_300_overrides_larger_global(self, tmp_path, fake_clock) -> None:
        launcher = _make_launcher(tmp_path, task_timeout=600.0)
        rt = _make_running_task(fake_clock, elapsed_sec=400.0, annotations={"timeout_sec": "300"})
        launcher._running[rt.uuid] = rt

        launcher.check_completions()

        assert rt.proc.signals == ["TERM"]

    def test_invalid_annotation_falls_back_to_global(self, tmp_path, fake_clock) -> None:
        launcher = _make_launcher(tmp_path, task_timeout=600.0)
        rt = _make_running_task(fake_clock, elapsed_sec=700.0, annotations={"timeout_sec": "abc"})
        launcher._running[rt.uuid] = rt

        launcher.check_completions()

        assert rt.proc.signals == ["TERM"]

    def test_zero_annotation_falls_back_to_global(self, tmp_path, fake_clock) -> None:
        launcher = _make_launcher(tmp_path, task_timeout=600.0)
        rt = _make_running_task(fake_clock, elapsed_sec=700.0, annotations={"timeout_sec": "0"})
        launcher._running[rt.uuid] = rt

        launcher.check_completions()

        assert rt.proc.signals == ["TERM"]


    def test_sigkill_after_kill_grace_when_term_ignored(self, tmp_path, fake_clock) -> None:
        launcher = _make_launcher(tmp_path, task_timeout=600.0, kill_grace=5.0)
        rt = _make_running_task(
            fake_clock,
            elapsed_sec=700.0,
            annotations={"timeout_sec": "300"},
            term_sent_at=fake_clock.monotonic() - 6.0,
        )
        launcher._running[rt.uuid] = rt

        launcher.check_completions()

        assert rt.proc.signals == ["KILL"]
