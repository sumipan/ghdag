"""Tests for ghdag.dag.engine — §5.4 acceptance criteria."""

import json
import os
import stat
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from ghdag_dag_conftest_helpers import (
    FakeClock,
    MemoryHooks,
    _make_config,
    _make_jsonl_config,
    _read_done_status,
    _run_engine_with_timeout,
)

from ghdag.core.models.metrics import TaskMetrics
from ghdag.core.vocabulary import DONE_DEP_FAILED, DONE_REJECTED_FINAL
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.engine import DagEngine
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.models import DagConfig, Task
from ghdag.io.done import is_done, load_succeeded_from_dir
from ghdag.pipeline.task_result import read_result


class TestDependencyResolution:
    """§5.4 dependency resolution"""


    def test_dep_resolved_after_success(self, tmp_path):
        """uuid-b starts after uuid-a succeeds"""
        config = _make_config(
            tmp_path,
            "uuid-a: echo ok\n"
            "uuid-b[depends:uuid-a]: echo done\n",
        )
        hooks = MagicMock()
        engine = DagEngine(config, hooks)

        _run_engine_with_timeout(engine, timeout=5.0)

        assert is_done(config.exec_done_dir, "uuid-a")
        assert is_done(config.exec_done_dir, "uuid-b")
        succeeded = load_succeeded_from_dir(config.exec_done_dir)
        assert "uuid-a" in succeeded
        assert "uuid-b" in succeeded


class TestAppendTask:
    """§5.4 append_task exclusivity"""


    def test_append_task_concurrent(self, tmp_path):
        """Concurrent append_task() from 2 threads must not interleave lines"""
        config = _make_config(tmp_path, "")
        engine = DagEngine(config, hooks=MagicMock())
        # Don't run the engine loop — just test append_task
        engine._lock_fh = open(str(config.lock_file), "w")

        errors = []

        def appender(prefix: str, count: int):
            try:
                for i in range(count):
                    line = json.dumps({"uuid": f"{prefix}-{i}", "command": f"echo {prefix}-{i}", "depends": []})
                    engine.append_task(line)
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=appender, args=("thread1", 20))
        t2 = threading.Thread(target=appender, args=("thread2", 20))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert not errors

        lines = Path(config.exec_jsonl_path).read_text().strip().split("\n")
        # Should have 40 non-empty lines
        non_empty = [line for line in lines if line.strip()]
        assert len(non_empty) == 40

        # Each line should be a complete JSONL record
        for line in non_empty:
            data = json.loads(line)
            assert "echo " in data["command"]


class TestValidateDependenciesEngine:
    """AC 3: validate_dependencies is integrated into the engine"""

    def test_orphan_dep_marks_dep_failed(self, tmp_path):
        """Orphan-dependency tasks are marked DEP_FAILED"""
        config = _make_config(
            tmp_path,
            "uuid-b[depends:nonexistent-uuid]: echo should-not-run\n",
        )
        hooks = MagicMock()
        engine = DagEngine(config, hooks)

        _run_engine_with_timeout(engine, timeout=3.0)

        assert is_done(config.exec_done_dir, "uuid-b")
        succeeded = load_succeeded_from_dir(config.exec_done_dir)
        assert "uuid-b" not in succeeded


class TestStdinMissingInputSkip:
    """AC-1–AC-5: skip behavior when stdin input file is missing"""


    def test_existing_stdin_file_launches_normally(self, tmp_path):
        """AC-2: when stdin file exists, starts and completes as before"""
        stdin_file = tmp_path / "input.txt"
        stdin_file.write_text("hello", encoding="utf-8")
        config = _make_config(
            tmp_path,
            f"uuid-a: cat < {stdin_file}\n",
        )
        hooks = MagicMock()
        engine = DagEngine(config, hooks)

        _run_engine_with_timeout(engine, timeout=5.0)

        assert _read_done_status(config.exec_done_dir, "uuid-a") == "0"


    def test_relative_stdin_uses_cwd(self, tmp_path):
        """AC-5: relative path resolved against cwd; missing → SKIPPED_MISSING_INPUT"""
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        # orders/task.md does not exist
        config = _make_config(
            tmp_path,
            "uuid-a: agent < orders/task.md\n",
            cwd=str(work_dir),
        )
        hooks = MagicMock()
        engine = DagEngine(config, hooks)

        _run_engine_with_timeout(engine, timeout=3.0)

        assert _read_done_status(config.exec_done_dir, "uuid-a") == "SKIPPED_MISSING_INPUT"


class TestEngineModelFromStructuredFields:
    """AC3: task.engine/model priority and parse_engine_model fallback"""

    def _make_jsonl_config(self, tmp_path, jsonl_content: str, **overrides) -> DagConfig:
        exec_jsonl = tmp_path / "exec.jsonl"
        exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
        exec_jsonl.write_text(jsonl_content, encoding="utf-8")
        defaults = dict(
            exec_jsonl_path=str(exec_jsonl),
            exec_done_dir=str(tmp_path / "jobs" / "done"),
            poll_interval=0.1,
            launch_stagger=0.0,
            lock_file=str(tmp_path / "lock"),
        )
        defaults.update(overrides)
        return DagConfig(**defaults)


_TZ_UUID = "tz-test-uuid-0000-0000-0000-000000000001"


def _make_tz_task() -> Task:
    return Task(uuid=_TZ_UUID, command="echo hello")


def _make_tz_metrics() -> TaskMetrics:
    started = 1_735_800_000.0
    return TaskMetrics(
        uuid=_TZ_UUID,
        engine="claude",
        model="claude-sonnet-4-6",
        wall_time_sec=1.0,
        token_count=10,
        status="success",
        started_at=started,
        finished_at=started + 1.0,
    )


def test_fake_clock_advances_without_wallclock_wait() -> None:
    """Refs #7833 AC1."""
    clock = FakeClock(100.0)
    clock.sleep(2.5)
    clock.advance(1.5)
    assert clock.time() == 104.0
    assert clock.monotonic() == 104.0
    assert clock.sleeps == [2.5]


def _skipped_audit_records(audit_path: Path) -> list[dict]:
    if not audit_path.exists():
        return []
    records: list[dict] = []
    for line in audit_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("event_type") == "exec_line_skipped":
            records.append(rec)
    return records


def _write_exec_with_bad_line(exec_path: Path) -> None:
    exec_path.write_text(
        json.dumps({"uuid": "uuid-a", "command": "echo ok", "depends": []})
        + "\nnot json\n",
        encoding="utf-8",
    )


def _run_engine_until_tasks_done(
    engine: DagEngine,
    hooks: MemoryHooks,
    uuids: list[str],
) -> None:
    """Run engine until listed uuids are done (exec.jsonl may contain non-JSON lines)."""
    state_changed = threading.Condition()
    check_completions = engine._launcher.check_completions

    def check_completions_and_notify() -> None:
        try:
            check_completions()
        finally:
            with state_changed:
                state_changed.notify_all()

    def run_and_notify() -> None:
        try:
            engine.run()
        finally:
            with state_changed:
                state_changed.notify_all()

    def all_done() -> bool:
        if engine._launcher.running_count > 0:
            return False
        return all(is_done(engine._config.exec_done_dir, u) for u in uuids)

    engine._launcher.check_completions = check_completions_and_notify
    t = threading.Thread(target=run_and_notify, daemon=True)
    t.start()
    with state_changed:
        state_changed.wait_for(lambda: not t.is_alive() or all_done())
    engine._shutdown = True
    t.join()


def test_unreadable_exec_line_is_audited_and_others_run(tmp_path) -> None:
    """Refs #9152 AC4."""
    audit_path = tmp_path / "audit.jsonl"
    config = _make_jsonl_config(
        tmp_path,
        [{"uuid": "uuid-a", "command": "echo ok", "depends": []}],
        audit_path=audit_path,
    )
    exec_path = Path(config.exec_jsonl_path)
    _write_exec_with_bad_line(exec_path)

    hooks = MemoryHooks()
    engine = DagEngine(config, hooks)
    _run_engine_until_tasks_done(engine, hooks, ["uuid-a"])

    skipped = _skipped_audit_records(audit_path)
    assert len(skipped) == 1
    assert skipped[0]["line"] == 2
    assert skipped[0]["code"] == "EXEC_LINE_INVALID_JSON"


def test_reread_does_not_duplicate_exec_line_skipped(tmp_path) -> None:
    """Refs #9152 AC5."""
    audit_path = tmp_path / "audit.jsonl"
    config = _make_jsonl_config(
        tmp_path,
        [{"uuid": "uuid-a", "command": "echo ok", "depends": []}],
        audit_path=audit_path,
    )
    exec_path = Path(config.exec_jsonl_path)
    _write_exec_with_bad_line(exec_path)

    appended = {"done": False}

    def append_on_first_start(_uuid, _task) -> None:
        if appended["done"]:
            return
        appended["done"] = True
        with open(exec_path, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {"uuid": "uuid-b", "command": "echo more", "depends": []}
                )
                + "\n"
            )

    hooks = MemoryHooks()
    hooks._on_task_start_extra = append_on_first_start
    engine = DagEngine(config, hooks)
    _run_engine_until_tasks_done(engine, hooks, ["uuid-a", "uuid-b"])

    assert len(_skipped_audit_records(audit_path)) == 1


def test_audit_hooks_none_uses_machine_timezone(tmp_path, monkeypatch) -> None:
    """Refs #6872."""
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(
        "ghdag.io.audit.now_ts",
        lambda tz_name=None: "2026-01-15T12:00:00+13:00",
    )
    hooks = AuditHooks(audit_path=audit_path, tz_name=None)
    hooks.on_task_success(_TZ_UUID, _make_tz_task(), _make_tz_metrics())

    record = json.loads(audit_path.read_text(encoding="utf-8").strip())
    assert record["timestamp"].endswith("+13:00")


def test_engine_delivers_dep_result_to_node_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/ghdag#9179 — DagEngine pushes dependency results to node tasks."""
    ctrl = tmp_path / "ctrl"
    node_workdir = tmp_path / "node"
    ctrl.mkdir()
    node_workdir.mkdir()
    queue = ctrl / "queue"
    queue.mkdir()
    a_result = queue / "a-result.md"
    b_result = queue / "b-result.md"
    nodes_path = tmp_path / "nodes.yml"
    nodes_path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {linux: 2}\n"
        "    ssh: build-1\n"
        f"    workdir: {node_workdir}\n"
        "    max_parallel: 2\n",
        encoding="utf-8",
    )
    ssh_bin = tmp_path / "ssh"
    ssh_bin.write_text(
        """#!/usr/bin/env bash
if [[ "$*" == *ghdag-push* ]]; then
  workdir=$(printf '%s\n' "${@: -1}" | awk '{print $NF}')
  cd "$workdir" || exit 1
  while IFS= read -r p; do
    [ -z "$p" ] && break
    case "$p" in /*|*..*) exit 1;; esac
    IFS= read -r n || exit 1
    d="${p%/*}"
    if [ "$d" != "$p" ]; then mkdir -p -- "$d" || exit 1; fi
    dd of="$p" bs=1 count="$n" 2>/dev/null || exit 1
  done
  exit 0
fi
last="${@: -1}"
exec /bin/bash -c "$last"
""",
        encoding="utf-8",
    )
    ssh_bin.chmod(ssh_bin.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(
        "PATH",
        f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    config = _make_jsonl_config(
        tmp_path,
        [
            {
                "uuid": "a",
                "command": "echo ok",
                "depends": [],
                "result_path": str(a_result),
                "retry": 0,
                "annotations": {},
            },
            {
                "uuid": "b",
                "command": "cat queue/a-result.md",
                "depends": ["a"],
                "result_path": str(b_result),
                "retry": 0,
                "annotations": {"node_label": "linux"},
            },
        ],
        cwd=ctrl,
        nodes_path=str(nodes_path),
    )
    hooks = MemoryHooks()
    engine = DagEngine(config, hooks)
    _run_engine_with_timeout(engine, timeout=5.0)
    succeeded = load_succeeded_from_dir(config.exec_done_dir)
    assert "a" in succeeded
    assert "b" in succeeded
    assert "ok" in b_result.read_text(encoding="utf-8")


_REJECTED_TASK_UUID = "14036ae7-f47f-4669-8a80-679a5e87c147"
_DEPENDENT_TASK_UUID = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
_REJECTED_RESULT_TS = "20260510194041"
_REJECTED_REASON = "X"


def _rejected_reply_shell_tasks(
    tmp_path: Path,
    jobs_dir: Path,
    *,
    include_dependent: bool = False,
) -> list[dict]:
    reject_result = (
        jobs_dir
        / f"{_REJECTED_RESULT_TS}-shell-result-{_REJECTED_TASK_UUID}.md"
    )
    reject_cmd = (
        f"printf '%s\\n' 'body' '```ghdag' 'status: rejected' "
        f"'reason: {_REJECTED_REASON}' '```' > {reject_result}"
    )
    tasks: list[dict] = [
        {
            "uuid": _REJECTED_TASK_UUID,
            "engine": "shell",
            "command": reject_cmd,
            "depends": [],
            "result_path": str(reject_result),
            "retry": 0,
            "annotations": {},
        },
    ]
    if include_dependent:
        dep_result = (
            jobs_dir
            / f"{_REJECTED_RESULT_TS}-shell-result-{_DEPENDENT_TASK_UUID}.md"
        )
        tasks.append(
            {
                "uuid": _DEPENDENT_TASK_UUID,
                "engine": "shell",
                "command": f"echo dep > {dep_result}",
                "depends": [_REJECTED_TASK_UUID],
                "result_path": str(dep_result),
                "retry": 0,
                "annotations": {},
            }
        )
    return tasks


def _run_rejected_reply_engine(
    tmp_path: Path,
    *,
    include_dependent: bool = False,
) -> tuple[DagConfig, Path, Path]:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "done").mkdir()
    config = _make_jsonl_config(
        tmp_path,
        _rejected_reply_shell_tasks(
            tmp_path, jobs_dir, include_dependent=include_dependent
        ),
    )
    engine = DagEngine(config, DefaultHooks())
    _run_engine_with_timeout(engine, timeout=5.0)
    return config, jobs_dir, jobs_dir / "done"


def test_rejected_reply_keeps_result(tmp_path: Path) -> None:
    """Refs #9850 AC2."""
    config, jobs_dir, _done_dir = _run_rejected_reply_engine(tmp_path)
    reject_result = (
        jobs_dir
        / f"{_REJECTED_RESULT_TS}-shell-result-{_REJECTED_TASK_UUID}.md"
    )
    assert (
        _read_done_status(config.exec_done_dir, _REJECTED_TASK_UUID)
        == DONE_REJECTED_FINAL
    )
    assert reject_result.exists()
    assert _REJECTED_REASON in reject_result.read_text(encoding="utf-8")


def test_rejected_reason_reaches_read_result(tmp_path: Path) -> None:
    """Refs #9850 AC3."""
    config, jobs_dir, done_dir = _run_rejected_reply_engine(tmp_path)
    out = read_result(done_dir, jobs_dir, _REJECTED_TASK_UUID)
    assert out is not None
    assert out.outcome == "rejected"
    assert out.reply is not None
    assert out.reply.reason == _REJECTED_REASON
    assert (
        _read_done_status(config.exec_done_dir, _REJECTED_TASK_UUID)
        == DONE_REJECTED_FINAL
    )


def test_rejected_dependency_marks_dependent_dep_failed(tmp_path: Path) -> None:
    """Refs #9850 AC4."""
    config, _jobs_dir, _done_dir = _run_rejected_reply_engine(
        tmp_path, include_dependent=True
    )
    assert (
        _read_done_status(config.exec_done_dir, _DEPENDENT_TASK_UUID)
        == DONE_DEP_FAILED
    )


def test_finished_task_is_not_rerun_when_cleanup_runs_after_load(
    tmp_path: Path,
) -> None:
    """Refs #9929 AC4."""
    from ghdag.io import exec_jsonl
    from ghdag.io.done import mark_done

    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True)
    done_dir = jobs / "done"
    ran = jobs / "would-run.txt"
    finished_uuid = "finished-cleanup"
    config = _make_jsonl_config(
        tmp_path,
        [
            {
                "uuid": finished_uuid,
                "command": f"echo ran > {ran}",
                "depends": [],
            },
        ],
        exec_done_dir=str(done_dir),
        poll_interval=0.01,
    )
    mark_done(done_dir, finished_uuid, 0)
    exec_path = Path(config.exec_jsonl_path)

    polls = 0
    real_adopt = None

    def run_with_limited_polls(engine: DagEngine) -> None:
        nonlocal polls, real_adopt
        real_adopt = engine._launcher.adopt_orphans

        def adopt_and_simulate_cleanup(tasks: dict) -> list[str]:
            exec_jsonl.prune(exec_path, {finished_uuid})
            (done_dir / finished_uuid).unlink(missing_ok=True)
            return real_adopt(tasks)

        engine._launcher.adopt_orphans = adopt_and_simulate_cleanup  # type: ignore[method-assign]
        real_check = engine._launcher.check_completions

        def check_and_stop() -> None:
            nonlocal polls
            real_check()
            polls += 1
            if polls >= 5:
                engine._shutdown = True

        engine._launcher.check_completions = check_and_stop  # type: ignore[method-assign]
        t = threading.Thread(target=engine.run, daemon=True)
        t.start()
        t.join()
        engine._shutdown = True

    engine = DagEngine(config, hooks=MagicMock())
    run_with_limited_polls(engine)

    assert not ran.exists()
    assert not is_done(str(done_dir), finished_uuid)
