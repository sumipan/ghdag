"""TaskLauncher prelaunch quota probe — sumipan/ghdag#8362."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ghdag.core.exceptions import GhdagError
from ghdag.core.models.metrics import QuotaWindow
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.llm.quota_probe import QuotaProbeResult

UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)
_BEFORE_PAUSE_END = datetime(2098, 6, 1, tzinfo=timezone.utc)
_SPIN_LIMIT = 500_000
_AGY_MODEL = "gemini-4-hydrogen-medium"


def _make_launcher(
    tmp_path: Path,
    *,
    quota_probe_fn: Callable[..., QuotaProbeResult] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> TaskLauncher:
    jobs = tmp_path / "jobs"
    done = jobs / "done"
    done.mkdir(parents=True)
    config = DagConfig(
        exec_jsonl_path=jobs / "exec.jsonl",
        exec_done_dir=done,
        audit_path=jobs / "audit.jsonl",
        quota_state_path=jobs / "quota-gate.json",
    )
    hooks = MagicMock()
    hooks.check_rejected.return_value = False
    hooks.check_pipeline_status.return_value = None
    kwargs: dict = {}
    if quota_probe_fn is not None:
        kwargs["quota_probe_fn"] = quota_probe_fn
    if monotonic_fn is not None:
        kwargs["monotonic_fn"] = monotonic_fn
    return TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
        **kwargs,
    )


def _agy_task(tmp_path: Path, command: str | None = None) -> Task:
    cmd = command or f"sh -c 'echo ok > {tmp_path / 'out.txt'}'"
    return Task(
        uuid=UUID,
        command=cmd,
        engine="agy",
        model=_AGY_MODEL,
        depends=[],
    )


def _route_task(
    tmp_path: Path,
    *,
    commands: tuple[str, ...],
    engines: tuple[str, ...],
) -> Task:
    route = [
        {"engine": eng, "model": _AGY_MODEL if eng == "agy" else None, "command": cmd}
        for eng, cmd in zip(engines, commands, strict=True)
    ]
    return Task(
        uuid=UUID,
        command=commands[0],
        engine=engines[0],
        depends=[],
        annotations={"route": route},
    )


def _spin_until(path: Path, launcher: TaskLauncher) -> None:
    for _ in range(_SPIN_LIMIT):
        if path.exists():
            launcher.check_completions()
            if not launcher.is_running(UUID):
                return
        launcher.check_completions()
    raise AssertionError(f"timed out waiting for {path}")


def _probe_result(
    *,
    used_percent: float,
    returncode: int = 0,
    windows: tuple[QuotaWindow, ...] | None = None,
) -> QuotaProbeResult:
    if windows is None:
        windows = (QuotaWindow(10080, used_percent, _FAR_FUTURE),)
    return QuotaProbeResult(
        engine="agy",
        model=_AGY_MODEL,
        returncode=returncode,
        windows=windows,
        stderr="",
    )


def test_exhausted_pauses_before_launch(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC3."""
    calls: list[tuple[str, str | None, int]] = []

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        calls.append((engine, model, timeout))
        return _probe_result(used_percent=100.0)

    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = _agy_task(tmp_path)

    assert launcher.launch(UUID, task) is False

    snap = launcher.quota_gate.snapshot(now=_BEFORE_PAUSE_END)
    agy = snap.engines["agy"]
    assert agy.status == "paused"
    assert agy.resume_at == _FAR_FUTURE
    assert calls == [("agy", _AGY_MODEL, 30)]


def test_available_launches_and_observes(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC4."""
    window = QuotaWindow(10080, 40.0, _FAR_FUTURE)

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        return replace(_probe_result(used_percent=40.0), windows=(window,))

    marker = tmp_path / "ran.txt"
    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = _agy_task(tmp_path, f"sh -c 'echo 1 > {marker}'")

    assert launcher.launch(UUID, task) is True
    _spin_until(marker, launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)

    snap = launcher.quota_gate.snapshot(now=_BEFORE_PAUSE_END)
    usage = snap.usage["agy"]
    assert len(usage.windows) == 1
    assert usage.windows[0].used_percent == 40.0
    assert usage.windows[0].window_minutes == 10080


@pytest.mark.parametrize(
    "mode",
    ["nonzero_exit", "ghdag_error"],
)
def test_probe_failure_does_not_block(tmp_path: Path, mode: str) -> None:
    """Refs sumipan/ghdag#8362 AC5."""

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        if mode == "ghdag_error":
            raise GhdagError("probe refused")
        return _probe_result(used_percent=0.0, returncode=127, windows=())

    marker = tmp_path / "ok.txt"
    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = _agy_task(tmp_path, f"sh -c 'echo 1 > {marker}'")

    assert launcher.launch(UUID, task) is True
    _spin_until(marker, launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)

    snap = launcher.quota_gate.snapshot(now=_BEFORE_PAUSE_END)
    assert "agy" not in snap.engines or snap.engines["agy"].status == "available"


def test_probe_ttl(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC6."""
    clock = {"t": 0.0}
    probe_calls: list[bool] = []

    def monotonic() -> float:
        return clock["t"]

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        probe_calls.append(True)
        return _probe_result(used_percent=40.0)

    launcher = _make_launcher(tmp_path, quota_probe_fn=probe, monotonic_fn=monotonic)
    task = _agy_task(tmp_path, "sh -c true")

    assert launcher.launch(UUID, task) is True
    launcher.quota_gate.finish_run(task_uuid=UUID)

    clock["t"] = 299.0
    task2 = _agy_task(tmp_path, "sh -c true")
    assert launcher.launch(UUID, task2) is True
    launcher.quota_gate.finish_run(task_uuid=UUID)

    clock["t"] = 300.0
    task3 = _agy_task(tmp_path, "sh -c true")
    assert launcher.launch(UUID, task3) is True
    launcher.quota_gate.finish_run(task_uuid=UUID)

    assert len(probe_calls) == 2


def test_other_engines_not_probed(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC7."""
    calls: list[str] = []

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        calls.append(engine)
        return _probe_result(used_percent=40.0)

    marker = tmp_path / "claude.txt"
    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = Task(
        uuid=UUID,
        command=f"sh -c 'echo 1 > {marker}'",
        engine="claude",
        model=None,
        depends=[],
    )

    assert launcher.launch(UUID, task) is True
    _spin_until(marker, launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)
    assert calls == []


def test_exhausted_agy_switches_route(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC8."""
    calls: list[str] = []
    second_cmd = f"sh -c 'echo route > {tmp_path / 'second.txt'}'"
    task = _route_task(
        tmp_path,
        commands=("sh -c true", second_cmd),
        engines=("agy", "cursor"),
    )

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        calls.append(engine)
        if engine == "agy":
            return _probe_result(used_percent=100.0)
        return _probe_result(used_percent=40.0)

    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)

    assert launcher.launch(UUID, task) is True
    assert task.engine == "cursor"
    assert task.command == second_cmd
    assert calls == ["agy"]

    _spin_until(tmp_path / "second.txt", launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)
