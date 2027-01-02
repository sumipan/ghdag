"""read_completion_facts / observe_exit: what is read from a finished task."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from ghdag.core.models.metrics import FailureClass
from ghdag.core.reply_block import ReplyBlockError, parse_reply_block
from ghdag.core.vocabulary import (
    PIPELINE_REPLY_BLOCK_FAILED,
    PIPELINE_WAIT_QUOTA,
    PIPELINE_WAIT_SLOT,
)
from ghdag.dag.completion import FanoutState
from ghdag.dag.completion_facts import (
    ExitContext,
    observe_exit,
    read_completion_facts,
    reply_block_error_from_result,
)
from ghdag.dag.models import Task
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

FENCE = "```"


def block(body: str) -> str:
    return f"answer\n{FENCE}ghdag\n{body}\n{FENCE}\n"


def make_ctx(
    tmp_path,
    text: str | None,
    *,
    engine: str | None = None,
    returncode: int = 0,
    stdout: bytes = b"",
    stderr: bytes = b"",
    stderr_text: str = "",
    retry: int = 0,
    **task_kwargs,
) -> ExitContext:
    result = tmp_path / "result.md"
    if text is not None:
        result.write_text(text, encoding="utf-8")
    task = Task(
        uuid="u1",
        command="true",
        retry=retry,
        result_path=str(result),
        **task_kwargs,
    )
    return ExitContext(
        was_cancelled=False,
        was_timeout=False,
        finished_at=2.0,
        returncode=returncode,
        stderr_text=stderr_text,
        stdout_data=stdout,
        stderr_bytes=stderr,
        task=task,
        engine=engine,
        model=None,
        started_at=1.0,
    )


def test_f1_plain_result_copies_context(tmp_path):
    ctx = make_ctx(tmp_path, "done\n", stderr_text="warn", retry=2)
    facts, path = read_completion_facts(ctx)
    assert facts.returncode == 0
    assert facts.retry == 2
    assert facts.stderr_text == "warn"
    assert path == ctx.task.result_path
    assert facts.fanout is not None and facts.fanout.state == FanoutState.NONE
    assert facts.engine_error is None
    assert (tmp_path / "result.md").read_text() == "done\n"


def test_f1_empty_existing_result_is_overwritten_by_stdout(tmp_path):
    ctx = make_ctx(tmp_path, "", stdout=b"from stdout\n")
    read_completion_facts(ctx)
    assert (tmp_path / "result.md").read_bytes() == b"from stdout\n"


def test_f1_stdout_only_policy_overwrites_nonempty(tmp_path):
    ctx = make_ctx(
        tmp_path, "kept?\n", stdout=b"stdout wins\n", result_finalize="stdout_only"
    )
    read_completion_facts(ctx)
    assert (tmp_path / "result.md").read_bytes() == b"stdout wins\n"


def test_f1_preserve_nonempty_ignores_stdout(tmp_path):
    ctx = make_ctx(tmp_path, "kept\n", stdout=b"ignored\n")
    read_completion_facts(ctx)
    assert (tmp_path / "result.md").read_text() == "kept\n"


def test_f2_malformed_reply_block(tmp_path):
    text = block("status: nonsense_value")
    with pytest.raises(ReplyBlockError) as raised:
        parse_reply_block(text)
    facts, _ = read_completion_facts(make_ctx(tmp_path, text))
    assert facts.pipeline_status == PIPELINE_REPLY_BLOCK_FAILED
    assert facts.reply_block_error is not None
    assert facts.reply_block_error.code == raised.value.code
    assert reply_block_error_from_result(str(tmp_path / "result.md")).code == (
        raised.value.code
    )


def test_f2_reply_block_error_helper_without_error(tmp_path):
    assert reply_block_error_from_result(None) is None
    assert reply_block_error_from_result(str(tmp_path / "missing.md")) is None
    ok = tmp_path / "ok.md"
    ok.write_text(block("status: ok"), encoding="utf-8")
    assert reply_block_error_from_result(str(ok)) is None


def test_f3_wait_quota_valid(tmp_path):
    after = "2030-01-01T00:00:00Z"
    text = block(f'status: wait_quota\nengines: [claude]\nafter: "{after}"\nreason: busy')
    facts, _ = read_completion_facts(make_ctx(tmp_path, text))
    assert facts.pipeline_status == PIPELINE_WAIT_QUOTA
    assert facts.wait_quota is not None
    assert facts.wait_quota.engines == ("claude",)
    assert facts.wait_quota.after == datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert facts.wait_quota.reason == "busy"
    assert facts.wait_quota.invalid_reason is None


def test_f3_wait_quota_invalid(tmp_path):
    text = block("status: wait_quota\nengines: [no-such-engine]")
    facts, _ = read_completion_facts(make_ctx(tmp_path, text))
    assert facts.pipeline_status == PIPELINE_WAIT_QUOTA
    assert facts.wait_quota is not None
    assert facts.wait_quota.invalid_reason
    assert facts.wait_quota.engines is None


def test_f3_wait_slot_valid(tmp_path):
    text = block("status: wait_slot\nengines: [codex]\nreason: slots")
    facts, _ = read_completion_facts(make_ctx(tmp_path, text))
    assert facts.pipeline_status == PIPELINE_WAIT_SLOT
    assert facts.wait_slot is not None
    assert facts.wait_slot.engines == ("codex",)
    assert facts.wait_slot.reason == "slots"
    assert facts.wait_slot.invalid_reason is None


def test_f3_wait_slot_invalid(tmp_path):
    text = block("status: wait_slot\nengines: [no-such-engine]")
    facts, _ = read_completion_facts(make_ctx(tmp_path, text))
    assert facts.pipeline_status == PIPELINE_WAIT_SLOT
    assert facts.wait_slot is not None
    assert facts.wait_slot.invalid_reason


def test_f4_invalid_fanout_spec(tmp_path):
    text = block("status: ok\nchildren:\n  - id: a")
    facts, _ = read_completion_facts(make_ctx(tmp_path, text))
    assert facts.fanout is not None
    assert facts.fanout.state == FanoutState.PARSE_FAILED
    assert facts.fanout.error is not None and facts.fanout.error.code


def test_f4_valid_fanout_spec_is_present(tmp_path):
    text = block("status: ok\nchildren:\n  - id: a\n    prompt: do a")
    facts, _ = read_completion_facts(make_ctx(tmp_path, text))
    assert facts.fanout is not None and facts.fanout.state == FanoutState.PRESENT


def test_f5_engine_error_skips_result_handling(tmp_path):
    stdout = json.dumps(
        {"type": "result", "is_error": True, "result": "server overloaded"}
    ).encode()
    ctx = make_ctx(tmp_path, None, engine="claude", stdout=stdout)
    facts, path = read_completion_facts(ctx)
    assert facts.engine_error is not None
    assert facts.engine_error.message == "server overloaded"
    assert facts.engine_error.retryable is True
    assert path is None
    assert not (tmp_path / "result.md").exists()
    assert facts.fanout is None


def test_nonzero_interactive_prompt(tmp_path):
    stdout = json.dumps(
        {"type": "result", "result": "Plan ready.\nWhich file should I edit?"}
    ).encode()
    ctx = make_ctx(tmp_path, None, engine="claude", returncode=1, stdout=stdout)
    facts, _ = read_completion_facts(ctx)
    assert facts.failure_class == FailureClass.INTERACTIVE_PROMPT
    assert "Which file should I edit?" in facts.failure_output
    assert facts.failure_class_reason == "Which file should I edit?"


def test_observe_exit_records_session(tmp_path):
    stdout = json.dumps(
        {"type": "result", "subtype": "success", "session_id": "sess-1", "result": "x"}
    ).encode()
    ctx = make_ctx(tmp_path, "x\n", engine="claude", stdout=stdout)
    store = SessionStore(tmp_path / "sessions")
    gate = QuotaGate(tmp_path / "quota.json", audit_path=tmp_path / "audit.jsonl")
    observe_exit(
        "u1", ctx, quota_gate=gate, session_store=store, cwd=str(tmp_path)
    )
    record = store.lookup("u1")
    assert record is not None
    assert record.session_id == "sess-1"
    assert record.engine == "claude"


def test_observe_exit_skips_session_on_failure(tmp_path):
    stdout = json.dumps({"type": "result", "session_id": "sess-2"}).encode()
    ctx = make_ctx(tmp_path, None, engine="claude", returncode=1, stdout=stdout)
    store = SessionStore(tmp_path / "sessions")
    gate = QuotaGate(tmp_path / "quota.json", audit_path=tmp_path / "audit.jsonl")
    observe_exit("u1", ctx, quota_gate=gate, session_store=store, cwd=None)
    assert store.lookup("u1") is None


def test_two_result_events_are_joined_and_first_reply_block_judges(tmp_path):
    first = f"I could not finish.\n{FENCE}ghdag\nstatus: failed\ncode: E1\n{FENCE}"
    second = "One more remark."
    stdout = "\n".join(
        json.dumps({"type": "result", "result": text}) for text in (first, second)
    ).encode()
    ctx = make_ctx(tmp_path, None, engine="claude", stdout=stdout)
    facts, _ = read_completion_facts(ctx)
    assert (tmp_path / "result.md").read_text() == f"{first}\n\n{second}"
    assert facts.pipeline_status == "E1_FAILED"


SECRET = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"


def _reply_stdout(text: str, **extra) -> bytes:
    return json.dumps(
        {"type": "result", "subtype": "success", "result": text, **extra}
    ).encode()


def test_result_file_redacts_secret_and_final_text_file_too(tmp_path):
    def assistant(text):
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}

    stdout = "\n".join(
        json.dumps(e)
        for e in (
            assistant("first turn"),
            {"type": "tool_call"},
            assistant(f"final key {SECRET} end"),
        )
    ).encode()
    ctx = make_ctx(tmp_path, None, engine="cursor", stdout=stdout)
    uid = "0123456789abcdef0123456789abcdef0123"
    result = tmp_path / f"20260101000000-cursor-result-{uid}.md"
    ctx.task.result_path = str(result)
    read_completion_facts(ctx)
    final = tmp_path / f"20260101000000-cursor-final-{uid}.md"
    assert final.exists()
    assert "[REDACTED:ghp]" in final.read_text()
    assert SECRET not in final.read_text()
    assert SECRET not in result.read_text()


def test_result_file_equals_extracted_invalid_utf8_without_secret(tmp_path):
    from ghdag.llm.adapters import get_output_adapter

    stdout = b"plain \xff\xfe output\n" + f"{FENCE}ghdag\nstatus: failed\ncode: E1\n{FENCE}".encode()
    ctx = make_ctx(tmp_path, None, engine=None, stdout=stdout)
    read_completion_facts(ctx)
    expected = get_output_adapter(None).extract_result_text(stdout, b"")
    assert (tmp_path / "result.md").read_bytes() == expected


def test_result_file_equals_extracted_text_without_secret(tmp_path):
    from ghdag.llm.adapters import get_output_adapter

    stdout = b'{"type": "result", "result": "ok \xc3\xa9"}\n'
    ctx = make_ctx(tmp_path, None, engine="claude", stdout=stdout)
    read_completion_facts(ctx)
    adapter = get_output_adapter("claude")
    expected = adapter.extract_result_text(stdout, b"")
    assert (tmp_path / "result.md").read_bytes() == expected


def test_extraction_from_raw_stdout_ignores_redaction(tmp_path):
    from ghdag.llm.adapters import get_output_adapter

    stdout = _reply_stdout(
        f"key {SECRET}",
        session_id="sess-9",
        usage={"input_tokens": 3, "output_tokens": 4},
    )
    adapter = get_output_adapter("claude")
    ctx = make_ctx(tmp_path, None, engine="claude", stdout=stdout)
    store = SessionStore(tmp_path / "sessions")
    gate = QuotaGate(tmp_path / "quota.json", audit_path=tmp_path / "audit.jsonl")
    observe_exit("u1", ctx, quota_gate=gate, session_store=store, cwd=str(tmp_path))
    assert store.lookup("u1").session_id == adapter.extract_session_id(stdout, b"")
    assert adapter.extract_session_id(stdout, b"") == "sess-9"
    assert adapter.extract_token_usage(stdout, b"") is not None


def test_engine_error_message_is_read_from_raw_stdout(tmp_path):
    stdout = json.dumps(
        {"type": "result", "is_error": True, "result": f"overloaded {SECRET}"}
    ).encode()
    ctx = make_ctx(tmp_path, None, engine="claude", stdout=stdout)
    facts, _ = read_completion_facts(ctx)
    assert facts.engine_error is not None
    assert facts.engine_error.message == f"overloaded {SECRET}"


def test_interactive_prompt_message_has_no_token_fragment(tmp_path):
    from ghdag.dag.completion import decide_completion

    token = "ghp_" + "A" * 36
    text = "p" * 189 + " " + token + " Which file should I edit?"
    stdout = json.dumps({"type": "result", "result": text}).encode()
    ctx = make_ctx(tmp_path, None, engine="claude", returncode=1, stdout=stdout)
    facts, _ = read_completion_facts(ctx)
    assert facts.failure_class == FailureClass.INTERACTIVE_PROMPT
    decision = decide_completion(facts, max_retry=1, task_timeout=None)
    assert decision.hook is not None and decision.hook.message
    assert "A" * 5 not in decision.hook.message
