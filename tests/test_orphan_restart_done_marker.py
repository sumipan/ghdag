"""Restart closes tasks that have a done marker but no terminal record."""

from __future__ import annotations

import json
import os
import uuid as uuid_mod
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ghdag.core.models.dag import DagConfig, Task
from ghdag.core.models.metrics import FailureClass
from ghdag.core.vocabulary import DONE_CANCELLED
from ghdag.dag import DagEngine
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.orphans import OrphanAdopter
from ghdag.io.done import mark_done
from ghdag.io.task_counts import read_counts
from ghdag.quota import QuotaGate

UUID = "22222222-2222-2222-2222-222222222222"
PGID = 424242


class FakeHost:
    def __init__(self, alive: set[int] | None = None) -> None:
        self.alive = alive or set()
        self.terminated: list[int] = []
        self.killed: list[int] = []

    def group_exists(self, pgid: int) -> bool:
        return pgid in self.alive

    def terminate_group(self, pgid: int) -> None:
        self.terminated.append(pgid)
        self.alive.discard(pgid)

    def kill_group(self, pgid: int) -> None:
        self.killed.append(pgid)
        self.alive.discard(pgid)


class Env:
    def __init__(self, root: Path, host: FakeHost) -> None:
        self.q = root / "q"
        (self.q / "running").mkdir(parents=True)
        self.calls: list[tuple] = []
        self.adopted: dict = {}
        self.cleaned: list[str] = []
        self.cfg = DagConfig(
            exec_jsonl_path=self.q / "exec.jsonl",
            exec_done_dir=self.q / "done",
            quota_state_path=self.q / "quota-gate.json",
            kill_grace=0.0,
        )
        self.adopter = OrphanAdopter(
            config=self.cfg,
            process_host=host,  # type: ignore[arg-type]
            node_hosts={},
            adopted=self.adopted,
            quota_gate_holder=[QuotaGate(self.q / "quota-gate.json")],
            report_failure=lambda *a: self.calls.append(("failure", *a)),
            cleanup_control_files=self._cleanup,
            report_success=lambda *a: self.calls.append(("success", *a)),
            report_cancelled=lambda *a: self.calls.append(("cancelled", *a)),
        )
        self.task = Task(uuid=UUID, command="true")

    def _cleanup(self, uuid: str) -> None:
        self.cleaned.append(uuid)
        self.running_path.unlink(missing_ok=True)

    @property
    def running_path(self) -> Path:
        return self.q / "running" / f"{UUID}.json"

    def write_running(self) -> None:
        self.running_path.write_text(
            json.dumps(
                {"pgid": PGID, "started_at": datetime.now(timezone.utc).isoformat()}
            ),
            encoding="utf-8",
        )

    def adopt(self) -> list[str]:
        return self.adopter.adopt({UUID: self.task})

    def marker(self) -> str:
        return (self.q / "done" / UUID).read_text(encoding="utf-8").strip()


def _env(tmp_path: Path, marker: str | None, alive: bool = False) -> tuple[Env, FakeHost]:
    host = FakeHost({PGID} if alive else set())
    env = Env(tmp_path, host)
    env.write_running()
    if marker is not None:
        mark_done(env.cfg.exec_done_dir, UUID, marker)
    return env, host


def _assert_closed(env: Env, marker: str) -> None:
    assert env.marker() == marker
    assert not env.running_path.exists()
    assert read_counts(env.q, UUID).rerun_pending is False
    assert UUID not in env.adopted


def test_marker_success_writes_success_record(tmp_path: Path) -> None:
    env, _ = _env(tmp_path, "0")
    assert env.adopt() == []
    assert [c[0] for c in env.calls] == ["success"]
    _, uuid, _task, metrics = env.calls[0]
    assert uuid == UUID
    assert metrics.status == "success"
    assert metrics.token_count is None
    assert metrics.cost_usd is None
    assert metrics.wall_time_sec >= 0
    _assert_closed(env, "0")


def test_marker_failure_writes_failure_record(tmp_path: Path) -> None:
    env, _ = _env(tmp_path, "1")
    env.adopt()
    assert [c[0] for c in env.calls] == ["failure"]
    _, uuid, _task, rc, diagnostic, metrics = env.calls[0]
    assert uuid == UUID
    assert rc == -1
    assert "done marker 1" in diagnostic
    assert metrics.status == "failure"
    assert metrics.failure_class == FailureClass.PROCESS_ERROR
    _assert_closed(env, "1")


def test_marker_cancelled_writes_cancelled_record(tmp_path: Path) -> None:
    env, _ = _env(tmp_path, DONE_CANCELLED)
    env.adopt()
    assert [c[0] for c in env.calls] == ["cancelled"]
    _assert_closed(env, DONE_CANCELLED)


def test_second_restart_writes_nothing(tmp_path: Path) -> None:
    env, _ = _env(tmp_path, "0")
    env.adopt()
    env.adopt()
    assert len(env.calls) == 1


def test_live_group_with_marker_is_terminated_not_adopted(tmp_path: Path) -> None:
    env, host = _env(tmp_path, "0", alive=True)
    assert env.adopt() == []
    assert host.terminated == [PGID]
    assert [c[0] for c in env.calls] == ["success"]
    _assert_closed(env, "0")


def test_pending_file_with_marker_is_closed_from_marker(tmp_path: Path) -> None:
    env, host = _env(tmp_path, "0")
    env.running_path.write_text(
        json.dumps({"started_at": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8",
    )
    assert env.adopt() == []
    assert host.terminated == []
    assert [c[0] for c in env.calls] == ["success"]
    _assert_closed(env, "0")


def test_no_marker_still_queues_rerun(tmp_path: Path) -> None:
    env, _ = _env(tmp_path, None)
    env.adopt()
    assert env.calls == []
    counts = read_counts(env.q, UUID)
    assert counts.interrupted_reruns == 1
    assert counts.rerun_pending is True
    assert not env.running_path.exists()


class _Died(BaseException):
    """Stands in for the runner dying after the done marker is written."""


class _DyingHooks(DefaultHooks):
    def on_task_success(self, uuid, task, metrics) -> None:
        raise _Died()


class _RecordingHooks(DefaultHooks):
    def __init__(self) -> None:
        super().__init__()
        self.successes: list[tuple] = []

    def on_task_success(self, uuid, task, metrics) -> None:
        self.successes.append((uuid, metrics))


def _launcher(tmp_path: Path, hooks):
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        quota_state_path=tmp_path / "quota-gate.json",
        launch_stagger=0.0,
    )
    (tmp_path / "exec.jsonl").touch()
    return DagEngine(config, hooks)._launcher, config


def _run_to_exit(launcher, uuid: str) -> None:
    launcher._running[uuid].proc.wait()
    launcher.check_completions()


def _crash_before_marker(tmp_path: Path, task: Task):
    launcher, config = _launcher(tmp_path, _DyingHooks())
    assert launcher.launch(task.uuid, task) is True
    running = tmp_path / "running" / f"{task.uuid}.json"
    assert running.is_file()
    with pytest.raises(_Died):
        _run_to_exit(launcher, task.uuid)
    # The terminal hook runs before the marker, so a crash there leaves no marker.
    assert not (Path(config.exec_done_dir) / task.uuid).exists()
    assert running.is_file()
    return config


def test_crash_before_marker_closes_task_from_recorded_exit_code(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    task = Task(uuid=uuid, command="true")
    config = _crash_before_marker(tmp_path, task)
    assert (tmp_path / "running" / f"{uuid}.exit").read_text() == "0\n"

    hooks = _RecordingHooks()
    launcher2, _ = _launcher(tmp_path, hooks)
    launcher2.adopt_orphans({uuid: task})
    assert [u for u, _ in hooks.successes] == [uuid]
    assert (Path(config.exec_done_dir) / uuid).exists()
    assert read_counts(tmp_path, uuid).rerun_pending is False
    assert list((tmp_path / "running").iterdir()) == []


def test_leftover_temp_file_is_removed_and_task_closed_once(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    task = Task(uuid=uuid, command="true")
    config = _crash_before_marker(tmp_path, task)
    (tmp_path / "running" / f".{uuid}.json.abcd1234.tmp").write_bytes(b"")

    hooks = _RecordingHooks()
    launcher2, _ = _launcher(tmp_path, hooks)
    launcher2.adopt_orphans({uuid: task})
    assert [u for u, _ in hooks.successes] == [uuid]
    assert (Path(config.exec_done_dir) / uuid).exists()
    assert list((tmp_path / "running").iterdir()) == []


def test_crash_before_marker_without_exit_file_reruns(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    task = Task(uuid=uuid, command="true")
    config = _crash_before_marker(tmp_path, task)
    (tmp_path / "running" / f"{uuid}.exit").unlink()

    hooks = _RecordingHooks()
    launcher2, _ = _launcher(tmp_path, hooks)
    launcher2.adopt_orphans({uuid: task})
    assert hooks.successes == []
    assert not (Path(config.exec_done_dir) / uuid).exists()
    assert read_counts(tmp_path, uuid).rerun_pending is True


def test_engine_task_with_exit_code_is_relaunched(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    task = Task(uuid=uuid, command="true", engine="claude")
    launcher, config = _launcher(tmp_path, _DyingHooks())
    assert launcher.launch(uuid, task) is True
    launcher._running[uuid].proc.wait()
    (tmp_path / "running" / f"{uuid}.exit").write_text("0\n")
    launcher._running.clear()

    hooks = _RecordingHooks()
    launcher2, _ = _launcher(tmp_path, hooks)
    launcher2.adopt_orphans({uuid: task})
    assert hooks.successes == []
    assert not (Path(config.exec_done_dir) / uuid).exists()
    assert read_counts(tmp_path, uuid).rerun_pending is True


def test_shell_task_with_empty_result_file_is_relaunched(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    result = tmp_path / "result.txt"
    task = Task(uuid=uuid, command="true", result_path=str(result))
    launcher, config = _launcher(tmp_path, _DyingHooks())
    assert launcher.launch(uuid, task) is True
    launcher._running[uuid].proc.wait()
    result.write_text("")
    (tmp_path / "running" / f"{uuid}.exit").write_text("0\n")
    launcher._running.clear()

    hooks = _RecordingHooks()
    launcher2, _ = _launcher(tmp_path, hooks)
    launcher2.adopt_orphans({uuid: task})
    assert hooks.successes == []
    assert not (Path(config.exec_done_dir) / uuid).exists()
    assert read_counts(tmp_path, uuid).rerun_pending is True


def test_explicit_shell_engine_task_is_closed_from_exit_code_zero(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    result = tmp_path / "result.txt"
    task = Task(uuid=uuid, command="true", engine="shell", result_path=str(result))
    launcher, config = _launcher(tmp_path, _DyingHooks())
    assert launcher.launch(uuid, task) is True
    launcher._running[uuid].proc.wait()
    result.write_text("output\n")
    (tmp_path / "running" / f"{uuid}.exit").write_text("0\n")
    launcher._running.clear()

    hooks = _RecordingHooks()
    launcher2, _ = _launcher(tmp_path, hooks)
    launcher2.adopt_orphans({uuid: task})
    assert [u for u, _ in hooks.successes] == [uuid]
    assert (Path(config.exec_done_dir) / uuid).exists()
    assert read_counts(tmp_path, uuid).rerun_pending is False


def test_explicit_shell_engine_task_is_closed_from_nonzero_exit_code(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    result = tmp_path / "result.txt"
    task = Task(uuid=uuid, command="true", engine="shell", result_path=str(result))
    launcher, config = _launcher(tmp_path, _DyingHooks())
    assert launcher.launch(uuid, task) is True
    launcher._running[uuid].proc.wait()
    (tmp_path / "running" / f"{uuid}.exit").write_text("3\n")
    launcher._running.clear()

    hooks = _RecordingHooks()
    launcher2, _ = _launcher(tmp_path, hooks)
    launcher2.adopt_orphans({uuid: task})
    assert hooks.successes == []
    assert (Path(config.exec_done_dir) / uuid).exists()
    assert read_counts(tmp_path, uuid).rerun_pending is False
    assert "EXIT_CODE: 3" in result.read_text()


def test_leftover_exit_file_is_removed_before_launch(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    task = Task(uuid=uuid, command="sleep 30")
    launcher, _ = _launcher(tmp_path, _RecordingHooks())
    running = tmp_path / "running"
    running.mkdir(parents=True, exist_ok=True)
    (running / f"{uuid}.exit").write_text("0\n")
    (running / f"{uuid}.exit.tmp").write_text("0\n")
    assert launcher.launch(uuid, task) is True
    try:
        assert not (running / f"{uuid}.exit").exists()
        assert not (running / f"{uuid}.exit.tmp").exists()
    finally:
        launcher._process_host.kill_tree(launcher._running[uuid].proc)
        launcher._running[uuid].proc.wait()


def test_normal_completion_removes_running_file_and_records_once(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    task = Task(uuid=uuid, command="true")
    hooks = _RecordingHooks()
    launcher, _ = _launcher(tmp_path, hooks)
    assert launcher.launch(uuid, task) is True
    _run_to_exit(launcher, uuid)
    assert not (tmp_path / "running" / f"{uuid}.json").exists()
    assert not (tmp_path / "running" / f"{uuid}.exit").exists()
    assert not (tmp_path / "running" / f"{uuid}.exit.tmp").exists()
    assert [u for u, _ in hooks.successes] == [uuid]
