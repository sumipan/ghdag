"""Completion fact collection without TaskLauncher — Issue #8746."""

from __future__ import annotations

from pathlib import Path

from ghdag.core.models.metrics import FailureClass
from ghdag.core.vocabulary import (
    DONE_EMPTY_RESULT,
    PIPELINE_REPLY_BLOCK_FAILED,
    PIPELINE_WAIT_SLOT,
)
from ghdag.dag.completion import FanoutState, HookKind, decide_completion
from ghdag.dag.completion_facts import ExitContext, observe_exit, read_completion_facts
from ghdag.dag.models import Task
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
_CURSOR_MULTI_TURN = (_FIXTURES / "cursor_stream_final_message.jsonl").read_bytes()
_CURSOR_UUID = "12345678-1234-1234-1234-123456789abc"
_CURSOR_TS = "20260831120000"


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
    engine: str | None = "claude",
    model: str | None = "claude-sonnet-4-6",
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
        engine=engine,
        model=model,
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
    facts, effective = read_completion_facts(exit_ctx)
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
    facts, effective = read_completion_facts(exit_ctx)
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
    facts, _ = read_completion_facts(exit_ctx)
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


def _empty_tee_task(tmp_path: Path, *, engine: str | None) -> tuple[Task, ExitContext]:
    result_file = tmp_path / "tee-result.md"
    result_file.write_bytes(b"")
    command = f": | tee {result_file}"
    task_kwargs: dict = {
        "uuid": "empty-tee",
        "command": command,
    }
    if engine is not None:
        task_kwargs["engine"] = engine
        if engine != "shell":
            task_kwargs["model"] = "m"
    task = Task(**task_kwargs)
    exit_ctx = _exit_ctx(
        stdout_data=b"",
        task=task,
        engine=engine,
        model="m" if engine and engine != "shell" else None,
    )
    return task, exit_ctx


def _assert_non_llm_empty_success(facts, decision) -> None:
    assert facts.result_empty is False
    assert facts.fanout is not None
    assert facts.fanout.state == FanoutState.NONE
    assert decision.done == 0
    assert decision.hook is not None and decision.hook.kind == HookKind.SUCCESS


def test_read_completion_facts_empty_shell_task_is_success(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9680 AC1."""
    _, exit_ctx = _empty_tee_task(tmp_path, engine="shell")
    facts, _ = read_completion_facts(exit_ctx)
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)
    _assert_non_llm_empty_success(facts, decision)


def test_read_completion_facts_empty_raw_command_is_success(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9680 AC2."""
    _, exit_ctx = _empty_tee_task(tmp_path, engine=None)
    facts, _ = read_completion_facts(exit_ctx)
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)
    _assert_non_llm_empty_success(facts, decision)


def test_read_completion_facts_empty_llm_task_is_empty_result(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9680 AC3."""
    _, exit_ctx = _empty_tee_task(tmp_path, engine="claude")
    facts, _ = read_completion_facts(exit_ctx)
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)
    assert facts.result_empty is True
    assert decision.done == DONE_EMPTY_RESULT
    assert decision.hook is not None and decision.hook.kind == HookKind.EMPTY_RESULT


def test_read_completion_facts_whitespace_only_llm_result_is_empty_result(
    tmp_path: Path,
) -> None:
    """Refs sumipan/ghdag#9680 AC4."""
    result_file = tmp_path / "ws-result.md"
    result_file.write_text("  \n\t\n", encoding="utf-8")
    task = Task(
        uuid="ws",
        command=f": | tee {result_file}",
        engine="claude",
        model="m",
    )
    exit_ctx = _exit_ctx(stdout_data=b"", task=task)
    facts, _ = read_completion_facts(exit_ctx)
    decision = decide_completion(facts, max_retry=2, task_timeout=60.0)
    assert facts.result_empty is True
    assert decision.done == DONE_EMPTY_RESULT
    assert decision.hook is not None and decision.hook.kind == HookKind.EMPTY_RESULT


def test_read_completion_facts_overwrites_whitespace_only_existing_result(
    tmp_path: Path,
) -> None:
    """Refs sumipan/ghdag#9680 AC7."""
    result_path = tmp_path / "result.md"
    result_path.write_text("\n\n", encoding="utf-8")
    task = Task(
        uuid="overwrite",
        command="claude -p",
        engine="claude",
        model="m",
        result_path=str(result_path),
        result_finalize="preserve_nonempty",
    )
    exit_ctx = _exit_ctx(stdout_data=_claude_success_bytes(), task=task)
    read_completion_facts(exit_ctx)
    body = result_path.read_text(encoding="utf-8")
    assert body.startswith("Implementation complete.")


def test_read_completion_facts_wait_slot_reply(tmp_path: Path) -> None:
    """Refs #10036."""
    result_path = tmp_path / "slot.md"
    result_path.write_text(
        "```ghdag\nstatus: wait_slot\n"
        "engines: [codex]\n"
        "reason: engine_limit\n"
        "```\n",
        encoding="utf-8",
    )
    task = Task(
        uuid="slot-u",
        command="true",
        engine="shell",
        result_path=str(result_path),
    )
    exit_ctx = _exit_ctx(stdout_data=b"", task=task, engine="shell", model=None)
    facts, effective = read_completion_facts(exit_ctx)
    assert effective == str(result_path)
    assert facts.pipeline_status == PIPELINE_WAIT_SLOT
    assert facts.wait_slot is not None
    assert facts.wait_slot.engines == ("codex",)
    assert facts.wait_slot.reason == "engine_limit"
    assert facts.wait_slot.invalid_reason is None


def _cursor_result_path(tmp_path: Path) -> Path:
    return tmp_path / f"{_CURSOR_TS}-cursor-result-{_CURSOR_UUID}.md"


def _cursor_final_path(tmp_path: Path) -> Path:
    return tmp_path / f"{_CURSOR_TS}-cursor-final-{_CURSOR_UUID}.md"


def test_cursor_completion_writes_canonical_final_artifact(tmp_path: Path) -> None:
    """Refs #10278 — stdout-driven result also writes canonical final artifact."""
    result_path = _cursor_result_path(tmp_path)
    task = Task(
        uuid="cursor-final",
        command="agent -p",
        engine="cursor",
        model="auto",
        result_path=str(result_path),
    )
    exit_ctx = _exit_ctx(
        stdout_data=_CURSOR_MULTI_TURN,
        task=task,
        engine="cursor",
        model="auto",
    )
    read_completion_facts(exit_ctx)
    final_path = _cursor_final_path(tmp_path)
    assert final_path.is_file()
    full_body = result_path.read_text(encoding="utf-8")
    assert "morning assistant flow" in full_body
    assert "Evening update" in full_body
    final_only = final_path.read_text(encoding="utf-8")
    assert "Evening update" in final_only
    assert "morning assistant flow" not in final_only


def test_preserve_nonempty_removes_stale_final_artifact(tmp_path: Path) -> None:
    """Refs #10278 — keeping an existing result drops a stale final sidecar."""
    result_path = _cursor_result_path(tmp_path)
    result_path.write_text("preserved body\n", encoding="utf-8")
    final_path = _cursor_final_path(tmp_path)
    final_path.write_text("stale final\n", encoding="utf-8")
    task = Task(
        uuid="preserve-final",
        command="agent -p",
        engine="cursor",
        model="auto",
        result_path=str(result_path),
        result_finalize="preserve_nonempty",
    )
    exit_ctx = _exit_ctx(
        stdout_data=_CURSOR_MULTI_TURN,
        task=task,
        engine="cursor",
        model="auto",
    )
    read_completion_facts(exit_ctx)
    assert result_path.read_text(encoding="utf-8") == "preserved body\n"
    assert not final_path.exists()
