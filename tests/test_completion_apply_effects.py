"""apply_completion with real services rooted under tmp_path."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import jsonschema
import pytest

from ghdag.core.models.metrics import TaskMetrics
from ghdag.schemas import load_schema
from ghdag.core.vocabulary import DONE_FANOUT_PARSE_FAILED
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.completion import (
    CompletionFacts,
    ContractErrorFact,
    WaitQuotaFact,
    WaitSlotFact,
    decide_completion,
)
from ghdag.dag.completion_apply import (
    CompletionApplyServices,
    RepairRelaunch,
    _apply_completion_circuit,
    apply_completion,
)
from ghdag.dag.completion_facts import ExitContext, read_completion_facts
from ghdag.dag.engine_quarantine import EngineQuarantine
from ghdag.dag.fanout_manager import FanOutManager
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.launch_gates import QuotaWaitingGate
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.redo_manager import RedoManager
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

FENCE = "```"


class RecordingHooks(DefaultHooks):
    def __init__(self, fail_success: bool = False) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.fail_success = fail_success

    def on_task_success(self, uuid, task, metrics):
        self.calls.append(("success", (uuid, metrics)))
        if self.fail_success:
            raise RuntimeError("hook boom")

    def on_task_failure(self, uuid, task, returncode, stderr_text, metrics):
        self.calls.append(("failure", (uuid, returncode, stderr_text, metrics)))


class Env:
    def __init__(
        self, tmp_path: Path, fail_success: bool = False, timezone: str = "UTC"
    ) -> None:
        self.tmp = tmp_path
        self.config = DagConfig(
            timezone=timezone,
            exec_jsonl_path=tmp_path / "exec.jsonl",
            quota_state_path=tmp_path / "quota-gate.json",
            max_retry=1,
        )
        (tmp_path / "exec.jsonl").write_text("", encoding="utf-8")
        self.audit = Path(self.config.audit_path)
        self.hooks = RecordingHooks(fail_success)
        self.promoted: list[str | None] = []
        self.quota = QuotaGate(
            Path(self.config.quota_state_path), audit_path=self.audit
        )
        self.waiting = QuotaWaitingGate(tmp_path, [self.quota])
        self.sessions = SessionStore(tmp_path / ".sessions")
        self.services = CompletionApplyServices(
            config=self.config,
            hooks=self.hooks,
            quota_gate=self.quota,
            quota_waiting=self.waiting,
            engine_quarantine=EngineQuarantine(),
            circuit_breaker=CircuitBreakerPolicy(
                failure_window_sec=60.0, max_consecutive_failures=5
            ),
            fanout_manager=FanOutManager(
                self.config, self.hooks, self._append_child, self.promoted.append
            ),
            session_store=self.sessions,
            promote_fn=self.promoted.append,
            redo=RedoManager(self.config, self.audit),
        )

    def _append_child(self, line: str, parent_uuid: str) -> None:
        with open(self.config.exec_jsonl_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def ctx(self, text=None, *, engine=None, returncode=0, stderr="", stdout=b""):
        result = self.tmp / "result.md"
        if text is not None:
            result.write_text(text, encoding="utf-8")
        task = Task(
            uuid="u1",
            command="cat < order.md",
            result_path=str(result),
            engine=engine,
        )
        return ExitContext(
            was_cancelled=False,
            was_timeout=False,
            finished_at=time.time(),
            returncode=returncode,
            stderr_text=stderr,
            stdout_data=stdout,
            stderr_bytes=stderr.encode(),
            task=task,
            engine=engine,
            model=None,
            started_at=time.time() - 2,
        )

    def run(self, ctx, facts=None, path="unset"):
        if facts is None:
            facts, read_path = read_completion_facts(ctx)
        else:
            read_path = ctx.task.result_path
        if path != "unset":
            read_path = path
        decision = decide_completion(
            facts, max_retry=self.config.max_retry, task_timeout=None
        )
        return apply_completion(
            self.services,
            "u1",
            ctx,
            facts,
            decision,
            effective_result_path=read_path,
            usage=None,
        )

    def done_files(self) -> list[Path]:
        d = Path(self.config.exec_done_dir)
        return sorted(d.iterdir()) if d.exists() else []

    def audit_records(self) -> list[dict]:
        if not self.audit.exists():
            return []
        return [json.loads(x) for x in self.audit.read_text().splitlines() if x]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def block(body: str) -> str:
    return f"answer\n{FENCE}ghdag\n{body}\n{FENCE}\n"


def failing_facts(**kw) -> CompletionFacts:
    base = dict(
        returncode=3, cancelled=False, timed_out=False, retry=0,
        engine=None, stderr_text="boom",
    )
    base.update(kw)
    return CompletionFacts(**base)


def test_a1_success(env):
    assert env.run(env.ctx("fine\n")) is None
    assert (Path(env.config.exec_done_dir) / "u1").exists()
    assert env.hooks.calls[0][0] == "success"
    metrics = env.hooks.calls[0][1][1]
    assert isinstance(metrics, TaskMetrics) and metrics.status == "success"
    assert env.promoted == [str(env.tmp / "result.md")]


def test_a1_success_hook_failure_is_audited_and_promotes(tmp_path):
    env = Env(tmp_path, fail_success=True)
    env.run(env.ctx("fine\n"))
    events = [r for r in env.audit_records()
              if r["event_type"] == "task_success_postprocess_failed"]
    assert len(events) == 1
    jsonschema.Draft202012Validator(load_schema("audit-record")).validate(events[0])
    assert events[0]["component"] == "on_task_success"
    assert events[0]["exception_type"] == "RuntimeError"
    assert env.promoted == [str(tmp_path / "result.md")]


def test_a1_success_resets_circuit_breaker(env):
    env.services.circuit_breaker.record_failure()
    env.run(env.ctx("fine\n"))
    assert env.services.circuit_breaker.consecutive_failures == 0


def test_a2_failure_persists_stderr(env):
    ctx = env.ctx(None, returncode=3, stderr="something broke")
    env.run(ctx)
    kind, args = env.hooks.calls[0]
    assert kind == "failure"
    rel = args[3].stderr_path
    assert rel is not None
    parts = Path(rel).parts
    assert parts[0] == "stderr" and parts[1] == "u1"
    assert parts[2].endswith("-r0.log")
    assert (env.tmp / rel).read_text() == "something broke"


def test_a2_stderr_artifact_is_capped(env):
    big = "a" * 1_100_000
    env.run(env.ctx(None, returncode=3, stderr=big))
    rel = env.hooks.calls[0][1][3].stderr_path
    assert (env.tmp / rel).stat().st_size == 1_048_576


def test_a3_nonzero_quota_exhausted_pauses_engine(env):
    ctx = env.ctx("partial\n", engine="claude", returncode=1,
                  stderr="You've hit your usage limit. try again later")
    env.run(ctx)
    state = env.quota.read_state()
    assert "claude" in json.dumps(state)
    assert not env.quota.begin_run(task_uuid="other", engine="claude").allowed
    assert not (env.tmp / "result.md").exists()
    assert env.done_files() == []


def test_a3_engine_error_quota_exhausted_pauses_engine(env):
    stdout = json.dumps(
        {"type": "result", "is_error": True, "result": "quota exhausted"}
    ).encode()
    ctx = env.ctx("partial\n", engine="claude", stdout=stdout)
    env.run(ctx)
    assert not env.quota.begin_run(task_uuid="other", engine="claude").allowed
    assert not (env.tmp / "result.md").exists()


def test_a4_wait_quota(env):
    text = block("status: wait_quota\nengines: [claude]\nreason: later")
    ctx = env.ctx(text)
    env.run(ctx)
    paused = env.quota.begin_run(task_uuid="other", engine="claude")
    assert not paused.allowed
    assert "task:u1" in json.dumps(env.quota.read_state())
    waits = [r for r in env.audit_records() if r.get("event_type") == "task_waiting"]
    assert len(waits) == 1
    jsonschema.Draft202012Validator(load_schema("audit-record")).validate(waits[0])
    assert waits[0]["wait_kind"] == "quota" and waits[0]["engines"] == ["claude"]
    assert env.waiting._waiting_engines["u1"].wait_kind == "quota"
    assert not (env.tmp / "result.md").exists()
    assert env.done_files() == []


def test_a4_wait_quota_without_after_uses_pause_ttl(env):
    facts = failing_facts(
        returncode=0, pipeline_status="WAIT_QUOTA",
        wait_quota=WaitQuotaFact(engines=("codex",)),
    )
    env.run(env.ctx("x\n"), facts)
    assert not env.quota.begin_run(task_uuid="other", engine="codex").allowed


def test_a4_wait_slot(env):
    text = block("status: wait_slot\nengines: [codex]\nreason: full")
    env.run(env.ctx(text))
    waits = [r for r in env.audit_records() if r.get("event_type") == "task_waiting"]
    assert len(waits) == 1 and waits[0]["wait_kind"] == "slot"
    assert env.waiting._waiting_engines["u1"].wait_kind == "slot"
    assert not (env.tmp / "result.md").exists()
    assert env.done_files() == []


def test_a4_wait_slot_fact_direct(env):
    facts = failing_facts(
        returncode=0, pipeline_status="WAIT_SLOT",
        wait_slot=WaitSlotFact(engines=("claude",)),
    )
    env.run(env.ctx("x\n"), facts)
    waits = [r for r in env.audit_records() if r.get("event_type") == "task_waiting"]
    assert waits[0]["reason"] == "pipeline WAIT_SLOT"


def test_a5_fanout_appends_children(env):
    text = block("status: ok\nchildren:\n  - id: a\n    command: echo hi")
    assert env.run(env.ctx(text)) is None
    lines = [x for x in (env.tmp / "exec.jsonl").read_text().splitlines() if x]
    assert len(lines) == 1
    assert "echo hi" in lines[0]


def test_a5_fanout_spawn_failure_falls_back(env):
    text = block("status: ok\nchildren:\n  - id: a\n    prompt: do a")
    ctx = env.ctx(text, engine=None)
    assert env.run(ctx) is None
    assert (env.tmp / "exec.jsonl").read_text() == ""
    assert env.hooks.calls and env.hooks.calls[0][0] == "failure"
    marker = Path(env.config.exec_done_dir) / "u1"
    assert DONE_FANOUT_PARSE_FAILED in marker.read_text()
    assert env.promoted == []


def _repair_facts():
    return failing_facts(
        returncode=0,
        pipeline_status="REPLY_BLOCK_FAILED",
        reply_block_error=ContractErrorFact("REPLY_BLOCK_INVALID", "bad", "fix it"),
    )


def test_a6_repair_relaunch_with_session(env):
    env.sessions.record("u1", "claude", "sess-9", cwd=str(env.tmp))
    ctx = env.ctx(block("status: bogus"), engine="claude")
    facts = _repair_facts()
    result = env.run(ctx, facts)
    assert isinstance(result, RepairRelaunch)
    assert result.engine == "claude"
    assert result.command
    expected = decide_completion(facts, max_retry=1, task_timeout=None).fallback
    assert result.fallback == expected
    assert env.done_files() == []


def test_a6_repair_without_session_applies_fallback(env):
    ctx = env.ctx(block("status: bogus"), engine="claude")
    assert env.run(ctx, _repair_facts()) is None
    assert env.done_files()
    assert env.hooks.calls[0][0] == "failure"


def _assert_utc_equals_observed(rec: dict) -> None:
    ts = datetime.fromisoformat(rec["timestamp"])
    assert ts.utcoffset() == timedelta(0)
    assert ts == datetime.fromisoformat(rec["observed_at"])


@pytest.mark.parametrize("tz", ["UTC", "Asia/Tokyo"])
def test_task_waiting_records_have_utc_timestamp(tmp_path, tz):
    env = Env(tmp_path, timezone=tz)
    env.run(env.ctx(block("status: wait_quota\nengines: [claude]\nreason: later")))
    env.run(env.ctx(block("status: wait_slot\nengines: [codex]\nreason: full")))
    waits = [r for r in env.audit_records() if r.get("event_type") == "task_waiting"]
    assert {w["wait_kind"] for w in waits} == {"quota", "slot"}
    for w in waits:
        _assert_utc_equals_observed(w)


@pytest.mark.parametrize("tz", ["UTC", "Asia/Tokyo"])
def test_circuit_breaker_tripped_has_utc_timestamp(tmp_path, tz):
    from types import SimpleNamespace

    from ghdag.dag.completion import CircuitAction

    env = Env(tmp_path, timezone=tz)
    for _ in range(4):
        env.services.circuit_breaker.record_failure()
    decision = SimpleNamespace(circuit=CircuitAction.RECORD_FAILURE)
    _apply_completion_circuit(env.services, "u1", env.ctx("x\n"), decision)
    recs = [r for r in env.audit_records() if r.get("event_type") == "circuit_breaker_tripped"]
    assert len(recs) == 1
    jsonschema.Draft202012Validator(load_schema("audit-record")).validate(recs[0])
    _assert_utc_equals_observed(recs[0])


_OVERLOADED = json.dumps(
    {"type": "result", "is_error": True, "result": "API overloaded, try later"}
).encode()


def _task_retry_records(env) -> list[dict]:
    return [r for r in env.audit_records() if r.get("event_type") == "task_retry"]


def _counts_file(env) -> Path:
    return env.tmp / "task-counts" / "u1.json"


def _engine_error_run(env, retry: int):
    ctx = env.ctx("partial\n", engine="claude", returncode=1, stdout=_OVERLOADED)
    facts, path = read_completion_facts(ctx)
    assert facts.engine_error is not None and facts.engine_error.retryable
    facts = replace(facts, retry=retry)
    return env.run(ctx, facts=facts, path=path)


def test_retryable_engine_error_below_limit_is_relaunched(env):
    _engine_error_run(env, retry=0)
    assert env.done_files() == []
    assert not (env.tmp / "result.md").exists()
    assert len(list(env.tmp.glob("result.md.prev-*"))) == 1
    assert len(_task_retry_records(env)) == 1
    assert [c for c in env.hooks.calls if c[0] == "failure"] == []
    assert json.loads(_counts_file(env).read_text())["engine_retries"] == 1


def test_retryable_engine_error_at_limit_is_final(env):
    _engine_error_run(env, retry=1)
    assert [p.read_text() for p in env.done_files()] == ["ENGINE_ERROR_FINAL"]
    assert _task_retry_records(env) == []
    assert len([c for c in env.hooks.calls if c[0] == "failure"]) == 1
    assert not _counts_file(env).exists()


def test_max_retry_zero_is_final(tmp_path):
    env = Env(tmp_path)
    env.config.max_retry = 0
    _engine_error_run(env, retry=0)
    assert [p.read_text() for p in env.done_files()] == ["ENGINE_ERROR_FINAL"]
    assert _task_retry_records(env) == []


def test_quota_error_does_not_use_up_a_retry(env):
    stdout = json.dumps(
        {"type": "result", "is_error": True, "result": "quota exhausted"}
    ).encode()
    ctx = env.ctx("partial\n", engine="claude", stdout=stdout)
    env.run(ctx)
    assert env.done_files() == []
    assert _task_retry_records(env) == []
    assert not _counts_file(env).exists()


class _OrderHooks(RecordingHooks):
    def __init__(self, done_dir: Path) -> None:
        super().__init__()
        self.done_dir = done_dir
        self.marker_at_hook: list[bool] = []

    def on_task_success(self, uuid, task, metrics):
        self.marker_at_hook.append((self.done_dir / uuid).exists())

    def on_task_failure(self, uuid, task, returncode, stderr_text, metrics):
        self.marker_at_hook.append((self.done_dir / uuid).exists())


def test_terminal_record_precedes_done_marker(env):
    env.services.hooks = _OrderHooks(Path(env.config.exec_done_dir))
    env.run(env.ctx("fine\n"))
    assert env.services.hooks.marker_at_hook == [False]
    assert (Path(env.config.exec_done_dir) / "u1").exists()


@pytest.mark.parametrize("failing", [False, True])
def test_unwritable_audit_path_leaves_task_open(tmp_path, failing):
    from ghdag.dag.audit_hooks import AuditHooks
    from ghdag.io.audit import AuditWriteError

    env = Env(tmp_path)
    env.audit.mkdir()
    env.services.hooks = AuditHooks(audit_path=env.audit)
    ctx = env.ctx(None, returncode=3, stderr="boom") if failing else env.ctx("fine\n")
    with pytest.raises(AuditWriteError):
        env.run(ctx)
    assert env.done_files() == []


# one-off shell tasks queued through ghdag_enqueue stay out of the breaker


def _marked(env, *, engine="shell", marked=True, **kw):
    ctx = env.ctx(None, engine=engine, **kw)
    annotations = {"_source": "mcp"} if marked else {}
    return replace(ctx, task=replace(ctx.task, annotations=annotations))


def _tripped_records(env) -> list[dict]:
    return [r for r in env.audit_records() if r["event_type"] == "circuit_breaker_tripped"]


def test_marked_shell_failures_do_not_trip_breaker(env):
    for _ in range(5):
        env.run(_marked(env, returncode=1))
    breaker = env.services.circuit_breaker
    assert breaker.tripped is False
    assert breaker.consecutive_failures == 0
    assert _tripped_records(env) == []
    assert [p.read_text() for p in env.done_files()] == ["1"]
    assert len([c for c in env.hooks.calls if c[0] == "failure"]) == 5


def test_unmarked_shell_failures_trip_breaker(env):
    for _ in range(5):
        env.run(_marked(env, marked=False, returncode=1))
    assert env.services.circuit_breaker.tripped is True
    assert len(_tripped_records(env)) == 1


def test_marked_shell_success_does_not_reset_breaker(env):
    for _ in range(2):
        env.run(_marked(env, marked=False, returncode=1))
    env.run(_marked(env, returncode=0))
    assert env.services.circuit_breaker.consecutive_failures == 2
    assert [p.read_text() for p in env.done_files()] == ["0"]


def test_marked_shell_timeout_still_counts(env):
    ctx = _marked(env, returncode=-15)
    ctx = replace(ctx, was_timeout=True)
    env.run(ctx)
    assert env.services.circuit_breaker.consecutive_failures == 1


def test_marked_llm_failure_still_counts(env):
    env.run(_marked(env, engine="claude", returncode=1))
    assert env.services.circuit_breaker.consecutive_failures == 1


def test_claude_two_result_events_set_result_event_count(env):
    stdout = "\n".join(
        json.dumps({"type": "result", "result": t}) for t in ("one", "two")
    ).encode()
    env.run(env.ctx("fine\n", engine="claude", stdout=stdout))
    metrics = env.hooks.calls[0][1][1]
    assert metrics.result_event_count == 2


def test_engine_without_counter_leaves_result_event_count_none(env):
    env.run(env.ctx("fine\n"))
    assert env.hooks.calls[0][1][1].result_event_count is None


def test_engine_error_result_file_has_no_secret(env):
    secret = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"
    stdout = json.dumps(
        {"type": "result", "is_error": True, "result": f"overloaded {secret}"}
    ).encode()
    ctx = env.ctx("partial\n", engine="claude", returncode=1, stdout=stdout)
    facts, path = read_completion_facts(ctx)
    facts = replace(facts, retry=1)
    env.run(ctx, facts=facts, path=path)
    text = (env.tmp / "result.md").read_text()
    assert secret not in text
    assert "[REDACTED:ghp]" in text


def test_engine_quota_error_token_not_in_quota_gate_file(env):
    token = "ghp_" + "A" * 36
    stdout = json.dumps(
        {"type": "result", "is_error": True, "result": f"quota exhausted {token}"}
    ).encode()
    env.run(env.ctx("partial\n", engine="claude", stdout=stdout))
    text = (env.tmp / "quota-gate.json").read_text()
    assert "claude" in text
    assert token not in text
    assert "A" * 5 not in text


def test_retry_audit_stderr_excerpt_has_no_token_fragment(env):
    token = "ghp_" + "A" * 36
    stderr = "e" * 190 + token
    ctx = env.ctx("partial\n", engine="claude", returncode=1, stdout=_OVERLOADED, stderr=stderr)
    facts, path = read_completion_facts(ctx)
    facts = replace(facts, retry=0)
    env.run(ctx, facts=facts, path=path)
    (rec,) = _task_retry_records(env)
    assert rec["stderr_excerpt"]
    assert "A" * 5 not in rec["stderr_excerpt"]
