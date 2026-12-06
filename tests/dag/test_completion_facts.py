"""Completion fact collection without TaskLauncher — Issue #8746."""

from __future__ import annotations

from pathlib import Path

from ghdag.core.models.metrics import FailureClass
from ghdag.core.vocabulary import PIPELINE_REPLY_BLOCK_FAILED
from ghdag.dag.completion import FanoutState
from ghdag.dag.completion_facts import ExitContext, observe_exit, read_completion_facts
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.models import Task
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _claude_success_bytes() -> bytes:
    return (_FIXTURES / "claude_json_success.json").read_bytes()


def _claude_interactive_bytes() -> bytes:
    return (_FIXTURES / "claude_json_interactive_prompt.json").read_bytes()


def _exit_ctx(
    *,
    returncode: int = 0,
    stdout_data: bytes,
    task: Task,
    was_cancelled: bool = False,
) -> ExitContext:
    return ExitContext(
        was_cancelled=was_cancelled,
        was_timeout=False,
        finished_at=1_700_000_100.0,
        returncode=returncode,
        stderr_text="",
        stdout_data=stdout_data,
        stderr_bytes=b"",
        task=task,
        engine="claude",
        model="claude-sonnet-4-6",
        started_at=1_700_000_000.0,
    )


def test_read_completion_facts_success_writes_result(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8746 AC1."""
    result_path = tmp_path / "result.md"
    task = Task(
        uuid="u1",
        command="claude -p",
        engine="claude",
        model="m",
        result_path=str(result_path),
    )
    exit_ctx = _exit_ctx(stdout_data=_claude_success_bytes(), task=task)
    facts, effective = read_completion_facts(exit_ctx, hooks=DefaultHooks())
    body = result_path.read_text(encoding="utf-8")
    assert body.startswith("Implementation complete.")
    assert effective == str(result_path)
    assert facts.engine_error is None
    assert facts.fanout is not None
    assert facts.fanout.state == FanoutState.NONE


def test_read_completion_facts_interactive_prompt(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8746 AC2."""
    task = Task(uuid="u2", command="claude -p", engine="claude", model="m")
    exit_ctx = _exit_ctx(
        returncode=1,
        stdout_data=_claude_interactive_bytes(),
        task=task,
    )
    facts, effective = read_completion_facts(exit_ctx, hooks=DefaultHooks())
    assert facts.failure_class == FailureClass.INTERACTIVE_PROMPT
    assert facts.failure_class_reason
    assert effective is None


def test_read_completion_facts_reply_block_error(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8746 AC3."""
    result_path = tmp_path / "result.md"
    result_path.write_text("```ghdag\n: bad\n```\n", encoding="utf-8")
    task = Task(
        uuid="u3",
        command="claude -p",
        engine="claude",
        model="m",
        result_path=str(result_path),
    )
    exit_ctx = _exit_ctx(stdout_data=_claude_success_bytes(), task=task)
    facts, _ = read_completion_facts(exit_ctx, hooks=DefaultHooks())
    assert facts.pipeline_status == PIPELINE_REPLY_BLOCK_FAILED
    assert facts.reply_block_error is not None


def test_observe_exit_records_session_on_success(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8746 AC4."""
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    store = SessionStore(jobs / ".sessions")
    gate = QuotaGate(jobs / "quota-gate.json", audit_path=jobs / "audit.jsonl")
    task = Task(uuid="u4", command="claude -p", engine="claude", model="m")
    exit_ctx = _exit_ctx(stdout_data=_claude_success_bytes(), task=task)
    observe_exit(
        "u4",
        exit_ctx,
        quota_gate=gate,
        session_store=store,
        cwd=str(tmp_path),
    )
    resolved = store.lookup("u4")
    assert resolved is not None
    assert resolved.session_id == "claude-sess-success-001"


def test_observe_exit_skips_session_when_cancelled(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8746 AC5."""
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    store = SessionStore(jobs / ".sessions")
    gate = QuotaGate(jobs / "quota-gate.json", audit_path=jobs / "audit.jsonl")
    task = Task(uuid="u5", command="claude -p", engine="claude", model="m")
    exit_ctx = _exit_ctx(
        stdout_data=_claude_success_bytes(),
        task=task,
        was_cancelled=True,
    )
    observe_exit(
        "u5",
        exit_ctx,
        quota_gate=gate,
        session_store=store,
        cwd=str(tmp_path),
    )
    assert store.lookup("u5") is None
