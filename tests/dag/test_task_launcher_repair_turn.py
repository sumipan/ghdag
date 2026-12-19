"""Repair-turn relaunch for reply-block and fan-out contract violations (#6249)."""

from __future__ import annotations

import io
import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from ghdag_dag_conftest_helpers import MemoryHooks

from ghdag.core.stall_guard import StallTracker
from ghdag.core.vocabulary import PIPELINE_REPLY_BLOCK_FAILED
from ghdag.dag import completion_apply as completion_apply_mod
from ghdag.dag.completion import CompletionDecision, ContractErrorFact
from ghdag.dag.completion_apply import RepairRelaunch, _apply_completion_state
from ghdag.dag.completion_facts import ExitContext
from ghdag.dag.models import DagConfig, Task, _RunningProcess
from ghdag.dag.repair_turn import engine_supports_repair_resume, prepare_repair_turn
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.io.task_counts import TaskCounts, read_counts, write_counts
from ghdag.quota import QuotaGate


@dataclass
class _Proc:
    returncode: int = 0

    def poll(self):
        return self.returncode

    def wait(self):
        return self.returncode


def _make_launcher(
    tmp_path: Path,
    *,
    max_repair_turns: int = 1,
    quota_gate: QuotaGate | None = None,
) -> TaskLauncher:
    from ghdag.dag.circuit_breaker import CircuitBreakerPolicy

    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    done = jobs / "done"
    done.mkdir()
    config = DagConfig(
        exec_jsonl_path=jobs / "exec.jsonl",
        exec_done_dir=done,
        max_repair_turns=max_repair_turns,
    )
    hooks = MemoryHooks()
    fm = MagicMock()
    gate = quota_gate or QuotaGate(jobs / "quota-gate.json", audit_path=jobs / "audit.jsonl")
    return TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        fm,
        lambda _: None,
        quota_gate=gate,
    )


def _deny_popen(attempts: list) -> patch:
    def _unexpected(*_args, **_kwargs):
        attempts.append(1)
        raise AssertionError("subprocess must not launch")

    return patch("ghdag.dag._process_host.subprocess.Popen", side_effect=_unexpected)


def _seed_running(launcher: TaskLauncher, uuid: str, task: Task) -> None:
    proc = _Proc(returncode=0)
    launcher._running[uuid] = _RunningProcess(
        uuid=uuid,
        task=task,
        proc=proc,  # type: ignore[arg-type]
        started_at=1_700_000_000.0,
        started_at_mono=1_700_000_000.0,
        stderr_buf=io.BytesIO(b""),
        retry_depth=0,
        stdout_buf=io.BytesIO(b""),
    )


def test_repair_relaunch_is_owned_by_task_launcher(tmp_path: Path) -> None:
    """Refs #8985 AC5 — launcher owns relaunch; fallback runs once on spawn failure."""
    launcher = _make_launcher(tmp_path)
    uuid = "repair-owner"
    result = tmp_path / "jobs" / "result.md"
    result.write_text("ok\n", encoding="utf-8")
    task = Task(
        uuid=uuid,
        command="claude -p < order.md",
        engine="claude",
        result_path=str(result),
    )
    _seed_running(launcher, uuid, task)
    fallback_done = f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"
    fallback = CompletionDecision(done=fallback_done, metrics_status="failure")
    relaunch = RepairRelaunch(
        engine="claude",
        command="claude -p repaired",
        fallback=fallback,
    )

    apply_calls: list[CompletionDecision] = []

    real_apply = completion_apply_mod.apply_completion

    def fake_apply(services, _uuid, exit_ctx, facts, decision, **kwargs):
        apply_calls.append(decision)
        if len(apply_calls) == 1:
            return relaunch
        return real_apply(services, _uuid, exit_ctx, facts, decision, **kwargs)

    with (
        patch("ghdag.dag.task_launcher.apply_completion", side_effect=fake_apply),
        patch(
            "ghdag.dag._process_host.subprocess.Popen",
            side_effect=OSError("spawn failed"),
        ),
    ):
        launcher.check_completions()

    assert len(apply_calls) == 2
    assert apply_calls[1] is fallback
    done = tmp_path / "jobs" / "done" / uuid
    assert done.exists()
    assert done.read_text(encoding="utf-8") == fallback_done
    assert uuid not in launcher.quota_gate.snapshot().running_tasks


def test_repair_relaunch_success_applies_once_without_fallback(tmp_path: Path) -> None:
    """Refs #8985 AC5 — successful relaunch skips fallback apply and done marker."""
    launcher = _make_launcher(tmp_path)
    uuid = "repair-success"
    result = tmp_path / "jobs" / "result.md"
    result.write_text("ok\n", encoding="utf-8")
    task = Task(
        uuid=uuid,
        command="claude -p < order.md",
        engine="claude",
        result_path=str(result),
    )
    _seed_running(launcher, uuid, task)
    fallback_done = f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"
    fallback = CompletionDecision(done=fallback_done, metrics_status="failure")
    relaunch = RepairRelaunch(
        engine="claude",
        command="claude -p repaired",
        fallback=fallback,
    )

    apply_calls: list[CompletionDecision] = []

    def fake_apply(services, _uuid, exit_ctx, facts, decision, **kwargs):
        apply_calls.append(decision)
        return relaunch

    real_popen = subprocess.Popen

    def fake_popen(*args, **kwargs):
        return real_popen(["true"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    with (
        patch("ghdag.dag.task_launcher.apply_completion", side_effect=fake_apply),
        patch("ghdag.dag._process_host.subprocess.Popen", new=fake_popen),
    ):
        launcher.check_completions()

    assert len(apply_calls) == 1
    done = tmp_path / "jobs" / "done" / uuid
    assert not done.exists()
    assert launcher._hooks.failures == []
    assert launcher.is_running(uuid)
    launcher._running[uuid].proc.wait()


def test_claude_supports_repair_resume() -> None:
    """Refs sumipan/ghdag#8746 AC6; sumipan/ghdag#8339 AC11."""
    assert engine_supports_repair_resume("claude") is True


class TestRepairTurn:
    def test_invalid_reply_block_triggers_one_repair(self, tmp_path):
        launcher = _make_launcher(tmp_path)
        uuid = "task-1"
        result = tmp_path / "jobs" / "result.md"
        result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
        order = tmp_path / "jobs" / "order.md"
        order.write_text("run", encoding="utf-8")
        task = Task(
            uuid=uuid,
            command=f'claude -p --model m < {order}',
            engine="claude",
            model="claude-sonnet-4-6",
            result_path=str(result),
        )
        _seed_running(launcher, uuid, task)
        launcher._session_store.record(uuid, "claude", "sess-1")

        popen_calls: list = []
        real_popen = subprocess.Popen

        def fake_popen(*args, **kwargs):
            popen_calls.append((args, kwargs))
            return real_popen(["true"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        with patch("ghdag.dag._process_host.subprocess.Popen", new=fake_popen):
            launcher.check_completions()

        assert len(popen_calls) == 1
        assert launcher.is_running(uuid)
        assert (tmp_path / "jobs" / "done" / uuid).exists() is False
        repair_orders = list(tmp_path.glob(f"jobs/*-claude-order-{uuid}-repair1.md"))
        assert repair_orders
        body = repair_orders[0].read_text(encoding="utf-8")
        assert "REPLY_BLOCK_INVALID" in body
        assert "Reply again" in body
        launched_cmd = popen_calls[0][0][0][4]
        assert "--resume" in launched_cmd
        audit = tmp_path / "jobs" / "audit.jsonl"
        assert audit.exists()
        repair_records = [
            json.loads(line)
            for line in audit.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        rec = next(r for r in repair_records if r.get("event_type") == "llm.repair_turn")
        assert rec["event_type"] == "llm.repair_turn"
        assert rec["turn"] == 1
        assert rec["code"] == "REPLY_BLOCK_INVALID"

    def test_second_violation_fails_without_third_launch(self, tmp_path):
        launcher = _make_launcher(tmp_path)
        uuid = "task-2"
        result = tmp_path / "jobs" / "result.md"
        result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
        write_counts(
            tmp_path / "jobs",
            uuid,
            TaskCounts(repair_turns=1),
        )
        task = Task(
            uuid=uuid,
            command="claude -p < order.md",
            engine="claude",
            result_path=str(result),
        )
        _seed_running(launcher, uuid, task)
        launcher._session_store.record(uuid, "claude", "sess-1")
        popen_attempts: list = []
        with _deny_popen(popen_attempts):
            launcher.check_completions()
        assert not popen_attempts
        done = tmp_path / "jobs" / "done" / uuid
        assert done.exists()
        assert done.read_text(encoding="utf-8") == f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"

    def test_no_session_skips_repair(self, tmp_path):
        launcher = _make_launcher(tmp_path)
        uuid = "task-3"
        result = tmp_path / "jobs" / "result.md"
        result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
        task = Task(
            uuid=uuid,
            command="claude -p < order.md",
            engine="claude",
            result_path=str(result),
        )
        launcher._running[uuid] = _RunningProcess(
            uuid=uuid,
            task=task,
            proc=_Proc(returncode=0),  # type: ignore[arg-type]
            started_at=1_700_000_000.0,
            started_at_mono=1_700_000_000.0,
            stderr_buf=io.BytesIO(b""),
            retry_depth=0,
            stdout_buf=io.BytesIO(b""),
        )
        launcher.check_completions()
        done = tmp_path / "jobs" / "done" / uuid
        assert done.exists()
        assert done.read_text(encoding="utf-8") == f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"
        assert list(tmp_path.glob("jobs/*-repair*.md")) == []

    def test_max_repair_turns_zero_disables_repair(self, tmp_path):
        launcher = _make_launcher(tmp_path, max_repair_turns=0)
        uuid = "task-5"
        result = tmp_path / "jobs" / "result.md"
        result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
        task = Task(
            uuid=uuid,
            command="claude -p < order.md",
            engine="claude",
            result_path=str(result),
        )
        _seed_running(launcher, uuid, task)
        launcher._session_store.record(uuid, "claude", "sess")
        launcher.check_completions()
        done = tmp_path / "jobs" / "done" / uuid
        assert done.exists()
        assert done.read_text(encoding="utf-8") == f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"
        assert list(tmp_path.glob("jobs/*-repair*.md")) == []



    def test_repair_turn_skipped_when_engine_paused(self, tmp_path):
        """Refs #6802."""
        jobs = tmp_path / "jobs"
        launcher = _make_launcher(tmp_path)
        launcher.quota_gate.report(
            engine="claude",
            status="paused",
            observed_at=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            resume_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
        )
        uuid = "task-quota-3"
        result = tmp_path / "jobs" / "result.md"
        result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
        task = Task(
            uuid=uuid,
            command="claude -p < order.md",
            engine="claude",
            result_path=str(result),
        )
        _seed_running(launcher, uuid, task)
        launcher._session_store.record(uuid, "claude", "sess-1")

        popen_attempts: list = []
        with _deny_popen(popen_attempts):
            launcher.check_completions()
        assert not popen_attempts

        done = tmp_path / "jobs" / "done" / uuid
        assert done.read_text(encoding="utf-8") == f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"
        assert not list(tmp_path.glob(f"jobs/*-claude-order-{uuid}-repair1.md"))
        assert not result.with_name("result.md.repair1.md").exists()
        audit = jobs / "audit.jsonl"
        if audit.exists():
            assert "llm.repair_turn" not in audit.read_text(encoding="utf-8")

    def test_repair_turn_finish_clears_running_task(self, tmp_path):
        """Refs #6802."""
        launcher = _make_launcher(tmp_path)
        uuid = "task-quota-4"
        result = tmp_path / "jobs" / "result.md"
        result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
        order = tmp_path / "jobs" / "order.md"
        order.write_text("run", encoding="utf-8")
        task = Task(
            uuid=uuid,
            command=f'claude -p < {order}',
            engine="claude",
            result_path=str(result),
        )
        _seed_running(launcher, uuid, task)
        launcher._session_store.record(uuid, "claude", "sess-1")
        repair_proc = MagicMock()
        repair_proc.returncode = 0
        repair_proc.pid = 4244
        repair_proc.stdout = io.BytesIO()
        repair_proc.stderr = io.BytesIO()

        poll_reads = {"n": 0}

        def poll_repair():
            poll_reads["n"] += 1
            if poll_reads["n"] <= 1:
                return None
            return 0

        repair_proc.poll.side_effect = poll_repair

        def fake_popen(*args, **kwargs):
            return repair_proc

        with patch("ghdag.dag._process_host.subprocess.Popen", new=fake_popen):
            launcher.check_completions()
            assert uuid in launcher.quota_gate.snapshot().running_tasks
            launcher.check_completions()
            assert uuid in launcher.quota_gate.snapshot().running_tasks
            launcher.check_completions()

        assert uuid not in launcher.quota_gate.snapshot().running_tasks

    def test_repair_order_ts_defaults_to_machine_timezone(self, tmp_path, monkeypatch):
        """Refs #6872."""
        import os
        import time
        from zoneinfo import ZoneInfo

        from ghdag.io.audit import file_ts as audit_file_ts

        old_tz = os.environ.get("TZ")
        monkeypatch.setenv("TZ", "Pacific/Auckland")
        time.tzset()
        try:
            launcher = _make_launcher(tmp_path)
            uuid = "task-tz-repair"
            result = tmp_path / "jobs" / "result.md"
            result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
            order = tmp_path / "jobs" / "order.md"
            order.write_text("run", encoding="utf-8")
            task = Task(
                uuid=uuid,
                command=f'claude -p --model m < {order}',
                engine="claude",
                model="claude-sonnet-4-6",
                result_path=str(result),
            )
            _seed_running(launcher, uuid, task)
            launcher._session_store.record(uuid, "claude", "sess-1")

            fixed = datetime(2024, 7, 4, 16, 0, 0, tzinfo=ZoneInfo("UTC"))
            expected = audit_file_ts(None, now=fixed)

            def _file_ts(tz_name: str | None) -> str:
                return audit_file_ts(tz_name, now=fixed)

            real_popen = subprocess.Popen

            def fake_popen(*args, **kwargs):
                return real_popen(["true"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            with (
                patch("ghdag.dag.repair_turn.file_ts", side_effect=_file_ts),
                patch("ghdag.dag._process_host.subprocess.Popen", new=fake_popen),
            ):
                launcher.check_completions()

            repair_orders = list(tmp_path.glob(f"jobs/*-claude-order-{uuid}-repair1.md"))
            assert repair_orders
            assert repair_orders[0].name.startswith(expected)
        finally:
            if old_tz is None:
                monkeypatch.delenv("TZ", raising=False)
            else:
                monkeypatch.setenv("TZ", old_tz)
            time.tzset()

    def test_repair_turn_relaunch_attaches_stall_tracker_for_cursor(
        self, tmp_path, monkeypatch
    ):
        """Refs #6874."""
        launcher = _make_launcher(tmp_path)
        uuid = "task-cursor-stall-repair"
        result = tmp_path / "jobs" / "result.md"
        result.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
        order = tmp_path / "jobs" / "order.md"
        order.write_text("run", encoding="utf-8")
        task = Task(
            uuid=uuid,
            command=f"agent -p --force < {order}",
            engine="cursor",
            result_path=str(result),
        )
        _seed_running(launcher, uuid, task)
        launcher._session_store.record(uuid, "cursor", "sess-cursor")

        repair_proc = MagicMock()
        repair_proc.poll.return_value = None
        repair_proc.pid = 4242
        repair_proc.stdout = io.BytesIO()
        repair_proc.stderr = io.BytesIO()

        with patch("ghdag.dag._process_host.subprocess.Popen", return_value=repair_proc):
            launcher.check_completions()

        rt = launcher._running[uuid]
        assert isinstance(rt.stall_tracker, StallTracker)
        assert rt.stall_tracker._root_pid == 4242


def test_repair_turn_count_survives_restart(tmp_path: Path) -> None:
    """Refs #10332 AC1 — repair turn count persists in task-counts across restarts."""
    launcher = _make_launcher(tmp_path)
    uuid = "repair-persist"
    jobs = tmp_path / "jobs"
    task = Task(
        uuid=uuid,
        command="claude -p < order.md",
        engine="claude",
        result_path=str(jobs / "result.md"),
    )
    launcher._session_store.record(uuid, "claude", "sess-1")
    repair = ContractErrorFact("REPLY_BLOCK_INVALID", "bad", None)
    config = launcher._config

    popen_calls: list = []
    with _deny_popen(popen_calls):
        cmd = prepare_repair_turn(
            uuid,
            task,
            "claude",
            repair,
            result_path=None,
            config=config,
            session_store=launcher._session_store,
            quota_gate=launcher.quota_gate,
        )
    assert cmd is not None
    assert not popen_calls
    assert read_counts(jobs, uuid).repair_turns == 1
    repair_orders = list(jobs.glob(f"*-claude-order-{uuid}-repair1.md"))
    assert len(repair_orders) == 1

    fresh_task = Task(
        uuid=uuid,
        command="claude -p < order.md",
        engine="claude",
        result_path=str(jobs / "result.md"),
    )
    assert (
        prepare_repair_turn(
            uuid,
            fresh_task,
            "claude",
            repair,
            result_path=None,
            config=config,
            session_store=launcher._session_store,
            quota_gate=launcher.quota_gate,
        )
        is None
    )
    assert len(list(jobs.glob(f"*-claude-order-{uuid}-repair*.md"))) == 1


def test_repair_turn_count_removed_on_done(tmp_path: Path) -> None:
    """Refs #10332 AC2 — task-counts file removed when done marker is written."""
    launcher = _make_launcher(tmp_path)
    jobs = tmp_path / "jobs"
    uuid = "repair-done"
    write_counts(jobs, uuid, TaskCounts(repair_turns=1))
    task = Task(uuid=uuid, command="true", engine="claude")
    exit_ctx = ExitContext(
        was_cancelled=False,
        was_timeout=False,
        task=task,
        returncode=0,
        stdout_data=b"",
        stderr_bytes=b"",
        stderr_text="",
        started_at=1.0,
        finished_at=2.0,
        engine="claude",
        model=None,
    )
    services = launcher._completion_services()
    _apply_completion_state(
        services,
        uuid,
        exit_ctx,
        CompletionDecision(done="0"),
        None,
    )
    assert read_counts(jobs, uuid) == TaskCounts()
    assert not (jobs / "task-counts" / f"{uuid}.json").exists()
