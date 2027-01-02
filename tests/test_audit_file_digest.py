"""Terminal audit records carry order_sha256 / result_sha256 of the files on disk."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ghdag.core.models.metrics import TaskMetrics
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.completion import (
    CompletionDecision,
    CompletionFacts,
    EngineErrorFact,
    _engine_error_decision,
    _rejected_decision,
)
from ghdag.dag.completion_apply import CompletionApplyServices, apply_completion
from ghdag.dag.completion_facts import ExitContext
from ghdag.dag.engine_quarantine import EngineQuarantine
from ghdag.dag.fanout_manager import FanOutManager
from ghdag.dag.launch_gates import QuotaWaitingGate
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.redo_manager import RedoManager
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

UUID = "11111111-1111-1111-1111-111111111111"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def metrics() -> TaskMetrics:
    return TaskMetrics(
        uuid="u", engine="e", model="m", wall_time_sec=1.0, token_count=1,
        status="success", started_at=1.0, finished_at=2.0,
    )


def records(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def last(path: Path) -> dict:
    return records(path)[-1]


@pytest.fixture
def audit(tmp_path):
    return tmp_path / "audit.jsonl"


def test_success_record_matches_files_and_detects_change(tmp_path, audit):
    (tmp_path / "order.md").write_bytes(b"do it\n")
    (tmp_path / "result.md").write_bytes(b"done\n")
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)
    task = Task(uuid="u", command="claude -p < order.md | tee result.md")
    hooks.on_task_success("u", task, metrics())
    rec = last(audit)
    assert rec["event_type"] == "task_complete" and rec["status"] == "success"
    assert rec["order_sha256"] == sha(b"do it\n")
    assert rec["result_sha256"] == sha(b"done\n")
    (tmp_path / "result.md").write_bytes(b"donE\n")
    assert sha(b"donE\n") != rec["result_sha256"]


def test_task_cwd_and_explicit_result_path_take_priority(tmp_path, audit):
    other = tmp_path / "other"
    work = tmp_path / "work"
    other.mkdir()
    work.mkdir()
    (work / "order.md").write_bytes(b"w-order")
    (other / "order.md").write_bytes(b"o-order")
    explicit = tmp_path / "explicit.md"
    explicit.write_bytes(b"explicit")
    (work / "result.md").write_bytes(b"tee-result")
    hooks = AuditHooks(audit_path=audit, cwd=other)
    task = Task(
        uuid="u", command="claude < order.md | tee result.md",
        cwd=str(work), result_path=str(explicit),
    )
    hooks.on_task_failure("u", task, 1, "err", metrics())
    rec = last(audit)
    assert rec["order_sha256"] == sha(b"w-order")
    assert rec["result_sha256"] == sha(b"explicit")


def test_relative_paths_not_resolved_against_process_cwd(tmp_path, audit, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "order.md").write_bytes(b"decoy")
    base = tmp_path / "base"
    base.mkdir()
    (base / "order.md").write_bytes(b"real")
    monkeypatch.chdir(elsewhere)
    hooks = AuditHooks(audit_path=audit, cwd=base)
    hooks.on_task_success("u", Task(uuid="u", command="x < order.md | tee r.md"), metrics())
    assert last(audit)["order_sha256"] == sha(b"real")


def test_missing_result_directory_and_no_target_give_unknown(tmp_path, audit):
    (tmp_path / "order.md").write_bytes(b"o")
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)
    hooks.on_task_success("u", Task(uuid="u", command="x < order.md | tee missing.md"), metrics())
    rec = last(audit)
    assert rec["event_type"] == "task_complete" and rec["status"] == "success"
    assert rec["result_sha256"] == "unknown"
    assert rec["order_sha256"] == sha(b"o")

    (tmp_path / "adir").mkdir()
    hooks.on_task_success("u", Task(uuid="u", command="x < order.md | tee adir"), metrics())
    assert last(audit)["result_sha256"] == "unknown"

    hooks.on_task_success("u", Task(uuid="u", command="x < order.md"), metrics())
    assert last(audit)["result_sha256"] == "unknown"


def test_repair_turn_and_redo_use_original_order(tmp_path, audit):
    name = "20260101000000-claude-order-11111111-1111-1111-1111-111111111111"
    (tmp_path / f"{name}.md").write_bytes(b"original")
    (tmp_path / f"{name}-repair1.md").write_bytes(b"repair")
    (tmp_path / f"{name}-redo1.md").write_bytes(b"redo")
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)

    task = Task(uuid="u", command=f"claude < {name}-repair1.md | tee r.md")
    task.annotations["_command_without_resume"] = f"claude < {name}.md | tee r.md"
    hooks.on_task_success("u", task, metrics())
    assert last(audit)["order_sha256"] == sha(b"original")

    redo = Task(uuid="u", command=f"claude < {name}-redo1.md | tee r.md")
    hooks.on_task_success("u", redo, metrics())
    assert last(audit)["order_sha256"] == sha(b"original")


def test_dep_failed_and_skipped_have_unknown_result_even_with_stale_file(tmp_path, audit):
    (tmp_path / "order.md").write_bytes(b"o")
    (tmp_path / "result.md").write_bytes(b"stale")
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)
    task = Task(uuid="u", command="x < order.md | tee result.md")
    hooks.on_task_dep_failed("u", task, "d")
    assert last(audit)["result_sha256"] == "unknown"
    assert last(audit)["order_sha256"] == sha(b"o")
    hooks.on_task_skipped_by_upstream("u", task, "s", "r")
    assert last(audit)["result_sha256"] == "unknown"
    assert last(audit)["event_type"] == "task_skipped_by_upstream"


def test_start_record_has_no_hashes(tmp_path, audit):
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)
    hooks.on_task_start("u", Task(uuid="u", command="x"))
    rec = last(audit)
    assert "order_sha256" not in rec and "result_sha256" not in rec


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.config = DagConfig(
            timezone="UTC",
            exec_jsonl_path=tmp_path / "exec.jsonl",
            quota_state_path=tmp_path / "quota-gate.json",
            max_retry=1,
        )
        (tmp_path / "exec.jsonl").write_text("", encoding="utf-8")
        self.audit = Path(self.config.audit_path)
        self.hooks = AuditHooks(audit_path=self.audit, cwd=tmp_path)
        self.promoted: list[str | None] = []
        quota = QuotaGate(Path(self.config.quota_state_path), audit_path=self.audit)
        self.services = CompletionApplyServices(
            config=self.config,
            hooks=self.hooks,
            quota_gate=quota,
            quota_waiting=QuotaWaitingGate(tmp_path, [quota]),
            engine_quarantine=EngineQuarantine(),
            circuit_breaker=CircuitBreakerPolicy(
                failure_window_sec=60.0, max_consecutive_failures=5
            ),
            fanout_manager=FanOutManager(
                self.config, self.hooks, lambda *a: None, self.promoted.append
            ),
            session_store=SessionStore(tmp_path / ".sessions"),
            promote_fn=self.promoted.append,
            redo=RedoManager(self.config, self.audit),
        )

    def run(self, task: Task, decision: CompletionDecision) -> None:
        ctx = ExitContext(
            was_cancelled=False, was_timeout=False, finished_at=time.time(),
            returncode=1, stderr_text="", stdout_data=b"", stderr_bytes=b"",
            task=task, engine=None, model=None, started_at=time.time() - 2,
        )
        facts = CompletionFacts(
            returncode=1, cancelled=False, timed_out=False, retry=0,
            engine=None, stderr_text="",
        )
        apply_completion(
            self.services, "u1", ctx, facts, decision,
            effective_result_path=task.result_path, usage=None,
        )


def test_engine_error_record_hashes_the_written_summary(tmp_path):
    env = Env(tmp_path)
    (tmp_path / "order.md").write_bytes(b"o")
    result = tmp_path / "result.md"
    result.write_text("partial", encoding="utf-8")
    task = Task(uuid="u1", command="x < order.md", result_path=str(result))
    decision = _engine_error_decision(
        EngineErrorFact(kind="API_ERROR", message="bad", retryable=False),
        retry=0, max_retry=1, returncode=1,
    )
    env.run(task, decision)
    rec = last(env.audit)
    assert rec["event_type"] == "task_failed"
    assert rec["result_sha256"] == sha(decision.engine_error_summary.encode())
    assert rec["order_sha256"] == sha(b"o")


def test_redo_record_hashes_result_from_before_rewind(tmp_path):
    env = Env(tmp_path)
    (tmp_path / "order.md").write_bytes(b"o")
    result = tmp_path / "result.md"
    result.write_bytes(b"rejected reply")
    task = Task(
        uuid="u1", command="x < order.md", result_path=str(result),
        annotations={"redo": {"max": 2, "range": ["u1"]}},
    )
    env.run(task, _rejected_decision(True))
    rec = [r for r in records(env.audit) if r["event_type"] == "task_rejected"][-1]
    assert rec["result_sha256"] == sha(b"rejected reply")
    assert not result.exists()


def test_hook_writes_result_event_count_from_metrics(tmp_path, audit):
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)
    task = Task(uuid="u", command="claude -p < order.md | tee result.md")
    m = replace(metrics(), result_event_count=2)
    hooks.on_task_success("u", task, m)
    assert last(audit)["result_event_count"] == 2


def test_hook_leaves_out_result_event_count_when_none(tmp_path, audit):
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)
    task = Task(uuid="u", command="claude -p < order.md | tee result.md")
    hooks.on_task_success("u", task, replace(metrics(), result_event_count=None))
    assert "result_event_count" not in last(audit)


def test_order_digest_for_path_with_space(tmp_path, audit):
    d = tmp_path / "my project"
    d.mkdir()
    (d / "order.md").write_bytes(b"original")
    (d / "order-redo1.md").write_bytes(b"redo")
    hooks = AuditHooks(audit_path=audit, cwd=tmp_path)
    task = Task(uuid="u", command=f"claude < '{d / 'order-redo1.md'}' | tee r.md")
    hooks.on_task_success("u", task, metrics())
    assert last(audit)["order_sha256"] == sha(b"original")
