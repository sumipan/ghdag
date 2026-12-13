"""TaskLauncher workflow step route — sumipan/ghdag#8361."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher

JST = timezone(timedelta(hours=9))
UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)
_SPIN_LIMIT = 500_000


def _make_launcher(tmp_path: Path) -> TaskLauncher:
    jobs = tmp_path / "jobs"
    done = jobs / "done"
    done.mkdir(parents=True)
    config = DagConfig(
        exec_jsonl_path=jobs / "exec.jsonl",
        exec_done_dir=done,
        audit_path=jobs / "audit.jsonl",
    )
    hooks = MagicMock()
    return TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )


def _route_task(
    tmp_path: Path,
    *,
    commands: tuple[str, ...],
    engines: tuple[str, ...] | None = None,
) -> Task:
    if engines is None:
        engines = tuple(f"eng-{i}" for i in range(len(commands)))
    route = [
        {"engine": eng, "model": None, "command": cmd}
        for eng, cmd in zip(engines, commands, strict=True)
    ]
    head_engine = engines[0]
    return Task(
        uuid=UUID,
        command=commands[0],
        engine=head_engine,
        depends=[],
        annotations={"route": route},
    )


def _dt(hour: int) -> datetime:
    return datetime(2026, 9, 2, hour, tzinfo=JST)


def _spin_until(path: Path, launcher: TaskLauncher | None = None) -> None:
    for _ in range(_SPIN_LIMIT):
        if path.exists() and path.stat().st_size > 0:
            return
        if launcher is not None:
            launcher.check_completions()
    raise AssertionError(f"timed out waiting for {path}")


def _spin_while_running(launcher: TaskLauncher) -> None:
    for _ in range(_SPIN_LIMIT):
        if not launcher.is_running(UUID):
            return
        launcher.check_completions()
    raise AssertionError("task did not finish")


def test_spin_until_waits_for_content(tmp_path: Path) -> None:
    """AC-1: an empty file does not end the wait; its content does."""
    marker = tmp_path / "late.txt"
    marker.touch()
    writer = SimpleNamespace(
        check_completions=lambda: marker.write_text("late\n", encoding="utf-8"),
    )
    _spin_until(marker, writer)
    assert marker.read_text(encoding="utf-8") == "late\n"


def test_switches_when_first_paused(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8361 AC9."""
    marker = tmp_path / "second.txt"
    task = _route_task(
        tmp_path,
        commands=(
            f"sh -c 'echo first > {tmp_path / 'first.txt'}'",
            f"sh -c 'echo second > {marker}'",
        ),
        engines=("claude", "codex"),
    )
    launcher = _make_launcher(tmp_path)
    launcher.quota_gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(12),
        resume_at=_FAR_FUTURE,
    )

    assert launcher.launch(UUID, task) is True
    _spin_until(marker, launcher)
    assert marker.read_text(encoding="utf-8").strip() == "second"
    launcher._quota_gate.finish_run(task_uuid=UUID)

    audit_lines = (tmp_path / "jobs" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    switched = [
        json.loads(line)
        for line in audit_lines
        if json.loads(line).get("event_type") == "route_switched"
    ]
    assert len(switched) == 1
    assert switched[0]["from_engine"] == "claude"
    assert switched[0]["to_engine"] == "codex"


def test_engine_limit_does_not_switch(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8361 AC10."""
    cmd_head = "sh -c 'echo head'"
    cmd_tail = "sh -c 'echo tail'"
    task = _route_task(
        tmp_path, commands=(cmd_head, cmd_tail), engines=("claude", "codex"),
    )
    launcher = _make_launcher(tmp_path)
    launcher._quota_gate = launcher.quota_gate.__class__(
        tmp_path / "jobs" / "quota-gate.json",
        limits={"claude": 1},
    )
    launcher._quota_gate.begin_run(task_uuid="other-task", engine="claude", now=_dt(12))

    assert launcher.launch(UUID, task) is False
    assert task.command == cmd_head
    assert task.engine == "claude"


def test_all_paused_waits(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8361 AC11."""
    task = _route_task(
        tmp_path,
        commands=("sh -c 'echo one'", "sh -c 'echo two'"),
        engines=("claude", "codex"),
    )
    launcher = _make_launcher(tmp_path)
    for eng in ("claude", "codex"):
        launcher.quota_gate.report(
            engine=eng, status="paused", observed_at=_dt(12), resume_at=_FAR_FUTURE,
        )

    assert launcher.launch(UUID, task) is False
    assert UUID not in launcher._running


def test_returns_to_first_after_recovery(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8361 AC12."""
    first_marker = tmp_path / "first.txt"
    second_marker = tmp_path / "second.txt"
    task = _route_task(
        tmp_path,
        commands=(
            f"sh -c 'echo first > {first_marker}'",
            f"sh -c 'echo second > {second_marker}'",
        ),
        engines=("claude", "codex"),
    )
    launcher = _make_launcher(tmp_path)
    launcher.quota_gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(12),
        resume_at=_FAR_FUTURE,
    )

    assert launcher.launch(UUID, task) is True
    _spin_until(second_marker, launcher)
    _spin_while_running(launcher)

    launcher.quota_gate.report(
        engine="claude",
        status="available",
        observed_at=_dt(13),
    )
    task.command = task.annotations["route"][0]["command"]
    task.engine = "claude"

    assert launcher.launch(UUID, task) is True
    _spin_until(first_marker, launcher)
    launcher._quota_gate.finish_run(task_uuid=UUID)


def test_quota_exhausted_then_switches(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8361 AC13."""
    from ghdag.dag.task_launcher import _RunningProcess

    second_marker = tmp_path / "after_quota.txt"
    task = _route_task(
        tmp_path,
        commands=(
            "claude -p hi",
            f"sh -c 'echo switched > {second_marker}'",
        ),
        engines=("claude", "codex"),
    )
    launcher = _make_launcher(tmp_path)
    result_file = tmp_path / "result.md"
    result_file.write_text("placeholder", encoding="utf-8")
    task.result_path = str(result_file)

    resume_at = _FAR_FUTURE
    stdout = (
        b'{"is_error":true,"error":{"message":"quota exhausted. Try again at '
        + resume_at.isoformat().encode("utf-8")
        + b'"}}'
    )
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.returncode = 0
    rt = _RunningProcess(
        uuid=UUID,
        task=task,
        proc=proc,
        started_at=0.0,
        started_at_mono=0.0,
        stderr_buf=io.BytesIO(b""),
        stdout_buf=io.BytesIO(stdout),
    )
    launcher._quota_gate.begin_run(task_uuid=UUID, engine="claude")
    launcher._running[UUID] = rt
    launcher.check_completions()

    assert not result_file.exists()
    assert launcher.quota_gate.snapshot().engines["claude"].status == "paused"

    assert launcher.launch(UUID, task) is True
    _spin_until(second_marker, launcher)


def test_skips_quarantined_candidate(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8361 AC14."""
    third_marker = tmp_path / "third.txt"
    task = _route_task(
        tmp_path,
        commands=(
            "sh -c 'echo one'",
            "sh -c 'echo two'",
            f"sh -c 'echo three > {third_marker}'",
        ),
        engines=("claude", "codex", "cursor"),
    )
    launcher = _make_launcher(tmp_path)
    launcher.quota_gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(12),
        resume_at=_FAR_FUTURE,
    )
    launcher._engine_quarantine.enter("codex", cooldown=3600)

    assert launcher.launch(UUID, task) is True
    _spin_until(third_marker, launcher)
    assert task.engine == "cursor"
    launcher._quota_gate.finish_run(task_uuid=UUID)


def test_head_quarantine_checked_after_switch(tmp_path: Path) -> None:
    """After a switch, the head quarantine check still targets route[0]."""
    head_marker = tmp_path / "head.txt"
    task = _route_task(
        tmp_path,
        commands=(
            f"sh -c 'echo head > {head_marker}'",
            "sh -c 'echo tail'",
        ),
        engines=("claude", "codex"),
    )
    # Simulate a previous launch that switched to the second candidate.
    task.engine = "codex"
    task.command = task.annotations["route"][1]["command"]
    launcher = _make_launcher(tmp_path)

    launcher._engine_quarantine.enter("claude", cooldown=3600)
    assert launcher.launch(UUID, task) is False
    assert UUID not in launcher._running

    launcher2 = _make_launcher(tmp_path / "second")
    launcher2._engine_quarantine.enter("codex", cooldown=3600)
    assert launcher2.launch(UUID, task) is True
    _spin_until(head_marker, launcher2)
    assert task.engine == "claude"
    launcher2._quota_gate.finish_run(task_uuid=UUID)
