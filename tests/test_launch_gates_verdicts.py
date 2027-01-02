"""Verdict tests for the pre-launch gate chain."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jsonschema

from ghdag.core.models.dag import Task
from ghdag.schemas import load_schema
from ghdag.core.vocabulary import DONE_SKIPPED_MISSING_INPUT
from ghdag.dag._node_groups import NodeGroups
from ghdag.dag._node_state import NodeState
from ghdag.dag._nodes import NodeSpec
from ghdag.dag.engine_quarantine import EngineQuarantine
from ghdag.dag.launch_gates import (
    EngineQuarantineGate,
    LaunchPlan,
    NodeGate,
    QuotaWaitingGate,
    ResumeResolution,
    RouteAdmissionGate,
    StdinInputGate,
    TaskCwdGate,
    apply_resume,
    build_launch_gates,
    run_gates,
)
from ghdag.llm.quota_probe import QuotaProbeResult
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def _task(command: str = "echo hi", **kwargs) -> Task:
    kwargs.setdefault("uuid", "task-1")
    return Task(command=command, **kwargs)


def _plan(engine: str | None = None, cwd: str | None = None) -> LaunchPlan:
    return LaunchPlan(cwd=cwd, engine=engine, busy_counts={})


def _quota(tmp_path: Path) -> QuotaGate:
    return QuotaGate(tmp_path / "quota-gate.json")


def _pause(gate: QuotaGate, engine: str) -> None:
    gate.report(
        engine=engine,
        status="paused",
        observed_at=NOW,
        resume_at=NOW + timedelta(hours=1),
    )


def _unpause(gate: QuotaGate, engine: str) -> None:
    gate.report(
        engine=engine,
        status="available",
        observed_at=NOW + timedelta(minutes=5),
    )


def _node(name: str, labels: tuple[str, ...], tmp_path: Path, unavailable=()) -> NodeSpec:
    return NodeSpec(
        name,
        labels=labels,
        ssh="",
        workdir=str(tmp_path),
        label_limits=tuple((label, 1) for label in labels),
        unavailable_engines=tuple(unavailable),
    )


def _node_gate(tmp_path: Path, nodes: list[NodeSpec]) -> NodeGate:
    clock = lambda: 1_700_000_000.0  # noqa: E731
    return NodeGate(
        nodes,
        NodeGroups(tmp_path / "node-groups.json", now_fn=clock),
        NodeState(state_dir=tmp_path, now_fn=clock, audit_path=tmp_path / "audit.jsonl"),
    )


def _route_gate(
    tmp_path: Path, quota: QuotaGate, quarantine: EngineQuarantine | None = None
) -> RouteAdmissionGate:
    return RouteAdmissionGate(
        quarantine=quarantine or EngineQuarantine(),
        quota_gate_holder=[quota],
        quota_probe_fn=lambda *a, **k: QuotaProbeResult("claude", "m", 0, (), ""),
        monotonic_fn=lambda: 0.0,
        audit_path=tmp_path / "audit.jsonl",
        timezone=None,
    )


# --- TaskCwdGate -----------------------------------------------------------


def test_cwd_missing_fails_naming_cwd(tmp_path: Path) -> None:
    missing = str(tmp_path / "nope")
    verdict = TaskCwdGate().check("task-1", _task(cwd=missing), _plan())
    assert verdict.outcome == "fail"
    assert missing in (verdict.failure_message or "")


def test_cwd_existing_passes(tmp_path: Path) -> None:
    verdict = TaskCwdGate().check("task-1", _task(cwd=str(tmp_path)), _plan())
    assert verdict.outcome == "pass"


def test_cwd_with_node_label_is_rejected(tmp_path: Path) -> None:
    task = _task(cwd=str(tmp_path), annotations={"node_label": "gpu"})
    verdict = TaskCwdGate().check("task-1", task, _plan())
    assert verdict.outcome == "fail"
    assert "gpu" in (verdict.failure_message or "")


# --- EngineQuarantineGate --------------------------------------------------


def test_quarantined_engine_waits_and_chain_stops(tmp_path: Path) -> None:
    quarantine = EngineQuarantine()
    quarantine.enter("claude", cooldown=300)
    quota = _quota(tmp_path)
    gates = build_launch_gates(
        quarantine=quarantine,
        waiting=QuotaWaitingGate(tmp_path / "state", [quota]),
        nodes=[_node("n1", ("gpu",), tmp_path)],
        node_groups=NodeGroups(tmp_path / "ng.json", now_fn=lambda: 0.0),
        node_state=NodeState(
            state_dir=tmp_path, now_fn=lambda: 0.0, audit_path=tmp_path / "a.jsonl"
        ),
        quota_gate_holder=[quota],
        quota_probe_fn=lambda *a, **k: QuotaProbeResult("claude", "m", 0, (), ""),
        monotonic_fn=lambda: 0.0,
        audit_path=tmp_path / "audit.jsonl",
        timezone=None,
    )
    task = _task(engine="claude", annotations={"node_label": "gpu"})
    plan = _plan(engine="claude")
    verdict = run_gates(gates, "task-1", task, plan)
    assert verdict.outcome == "wait"
    assert verdict.reason
    assert plan.node is None


def test_quarantine_uses_first_route_entry(tmp_path: Path) -> None:
    quarantine = EngineQuarantine()
    quarantine.enter("codex", cooldown=300)
    gate = EngineQuarantineGate(quarantine, audit_path=tmp_path / "audit.jsonl")
    route = json.dumps([{"engine": "codex"}, {"engine": "claude"}])
    task = _task(annotations={"route": route})
    assert gate.check("task-1", task, _plan(engine="claude")).outcome == "wait"


def test_unquarantined_engine_passes(tmp_path: Path) -> None:
    gate = EngineQuarantineGate(EngineQuarantine(), audit_path=tmp_path / "audit.jsonl")
    assert gate.check("task-1", _task(), _plan(engine="claude")).outcome == "pass"
    assert gate.check("task-1", _task(), _plan(engine=None)).outcome == "pass"


def test_expired_quarantine_passes_and_writes_audit(tmp_path: Path) -> None:
    quarantine = EngineQuarantine()
    quarantine.enter("claude", cooldown=0)
    audit = tmp_path / "audit.jsonl"
    gate = EngineQuarantineGate(quarantine, audit_path=audit)
    assert gate.check("task-1", _task(), _plan(engine="claude")).outcome == "pass"
    assert audit.exists()


# --- StdinInputGate --------------------------------------------------------


def test_stdin_missing_input_fails(tmp_path: Path) -> None:
    plan = _plan(cwd=str(tmp_path))
    verdict = StdinInputGate().check("task-1", _task("cat < missing.txt"), plan)
    assert verdict.outcome == "fail"
    assert verdict.done_code == DONE_SKIPPED_MISSING_INPUT


def test_stdin_existing_input_passes(tmp_path: Path) -> None:
    (tmp_path / "in.txt").write_text("x", encoding="utf-8")
    plan = _plan(cwd=str(tmp_path))
    assert StdinInputGate().check("task-1", _task("cat < in.txt"), plan).outcome == "pass"


def test_stdin_absolute_path_and_no_redirect(tmp_path: Path) -> None:
    absent = tmp_path / "abs.txt"
    gate = StdinInputGate()
    assert gate.check("t", _task(f"cat < {absent}"), _plan()).outcome == "fail"
    absent.write_text("x", encoding="utf-8")
    assert gate.check("t", _task(f"cat < {absent}"), _plan()).outcome == "pass"
    assert gate.check("t", _task("echo hi"), _plan()).outcome == "pass"


# --- QuotaWaitingGate ------------------------------------------------------


def test_waiting_gate_waits_then_passes_and_removes_file(tmp_path: Path) -> None:
    quota = _quota(tmp_path)
    _pause(quota, "claude")
    gate = QuotaWaitingGate(tmp_path / "state", [quota])
    task = _task()
    assert gate.check("task-1", task, _plan()).outcome == "pass"

    gate.enter("task-1", ("claude",))
    path = tmp_path / "state" / "quota-waiting" / "task-1.json"
    assert path.exists()
    verdict = gate.check("task-1", task, _plan())
    assert verdict.outcome == "wait"
    assert verdict.reason
    assert path.exists()

    _unpause(quota, "claude")
    assert gate.check("task-1", task, _plan()).outcome == "pass"
    assert not path.exists()


def test_waiting_gate_slot_kind_reserves_engine(tmp_path: Path) -> None:
    quota = _quota(tmp_path)
    gate = QuotaWaitingGate(tmp_path / "state", [quota])
    gate.enter("task-1", ("claude",), wait_kind="slot")
    plan = _plan()
    assert gate.check("task-1", _task(), plan).outcome == "pass"
    assert plan.quota_reserved_engine == "claude"


def test_restore_keeps_running_and_drops_stale_and_corrupt(tmp_path: Path) -> None:
    quota = _quota(tmp_path)
    _pause(quota, "claude")
    state = tmp_path / "state"
    writer = QuotaWaitingGate(state, [quota])
    for uid in ("running", "done", "gone"):
        writer.enter(uid, ("claude",))
    waiting_dir = state / "quota-waiting"
    (waiting_dir / "badjson.json").write_text("{not json", encoding="utf-8")
    (waiting_dir / "badengines.json").write_text('{"engines": "claude"}', encoding="utf-8")
    (waiting_dir / "badlist.json").write_text("[1]", encoding="utf-8")
    (waiting_dir / "badkind.json").write_text(
        '{"engines": ["claude"], "wait_kind": "x"}', encoding="utf-8"
    )

    tasks = {
        uid: _task(uuid=uid)
        for uid in ("running", "done", "badjson", "badengines", "badlist", "badkind")
    }
    fresh = QuotaWaitingGate(state, [quota])
    restored = fresh.restore(tasks, {"done"})

    assert restored == ["running"]
    assert (waiting_dir / "running.json").exists()
    assert not (waiting_dir / "done.json").exists()
    assert not (waiting_dir / "gone.json").exists()
    assert fresh.check("running", tasks["running"], _plan()).outcome == "wait"
    assert fresh.check("badjson", tasks["badjson"], _plan()).outcome == "pass"


def test_restore_without_directory_returns_empty(tmp_path: Path) -> None:
    gate = QuotaWaitingGate(tmp_path / "state", [_quota(tmp_path)])
    assert gate.restore({}, set()) == []


# --- NodeGate --------------------------------------------------------------


def test_node_gate_skips_without_label(tmp_path: Path) -> None:
    gate = _node_gate(tmp_path, [_node("n1", ("gpu",), tmp_path)])
    assert gate.check("task-1", _task(), _plan()).outcome == "pass"


def test_node_gate_picks_node_supporting_engine(tmp_path: Path) -> None:
    gate = _node_gate(
        tmp_path,
        [
            _node("blocked", ("gpu",), tmp_path, unavailable=("claude",)),
            _node("ok", ("gpu",), tmp_path),
        ],
    )
    task = _task(engine="claude", annotations={"node_label": "gpu"})
    plan = _plan(engine="claude")
    assert gate.check("task-1", task, plan).outcome == "pass"
    assert plan.node == "ok"


def test_node_gate_fails_when_all_nodes_lack_engine(tmp_path: Path) -> None:
    gate = _node_gate(
        tmp_path,
        [
            _node("a", ("gpu",), tmp_path, unavailable=("claude",)),
            _node("b", ("gpu",), tmp_path, unavailable=("claude",)),
        ],
    )
    task = _task(engine="claude", annotations={"node_label": "gpu"})
    plan = _plan(engine="claude")
    verdict = gate.check("task-1", task, plan)
    assert verdict.outcome == "fail"
    assert "gpu" in (verdict.failure_message or "")
    assert "claude" in (verdict.failure_message or "")
    assert plan.node is None


def test_node_gate_fails_for_unknown_label(tmp_path: Path) -> None:
    gate = _node_gate(tmp_path, [_node("a", ("gpu",), tmp_path)])
    task = _task(engine="claude", annotations={"node_label": "tpu"})
    verdict = gate.check("task-1", task, _plan(engine="claude"))
    assert verdict.outcome == "fail"
    assert "tpu" in (verdict.failure_message or "")


def test_node_gate_waits_when_label_node_is_busy(tmp_path: Path) -> None:
    gate = _node_gate(tmp_path, [_node("a", ("gpu",), tmp_path)])
    task = _task(annotations={"node_label": "gpu"})
    plan = LaunchPlan(cwd=None, engine=None, busy_counts={"a": {"gpu": 1}})
    verdict = gate.check("task-1", task, plan)
    assert verdict.outcome == "wait"
    assert verdict.reason


def test_node_gate_bound_group_missing_node_fails(tmp_path: Path) -> None:
    clock = lambda: 1_700_000_000.0  # noqa: E731
    groups = NodeGroups(tmp_path / "node-groups.json", now_fn=clock)
    groups.acquire("grp", "gone", "gpu")
    gate = NodeGate(
        [_node("a", ("gpu",), tmp_path)],
        groups,
        NodeState(state_dir=tmp_path, now_fn=clock, audit_path=tmp_path / "audit.jsonl"),
    )
    task = _task(annotations={"node_label": "gpu", "node_group": "grp"})
    verdict = gate.check("task-1", task, _plan())
    assert verdict.outcome == "fail"
    assert "gone" in (verdict.failure_message or "")


# --- RouteAdmissionGate ----------------------------------------------------


def _route(*engines: str) -> str:
    return json.dumps([{"engine": e, "command": f"{e} -p hi"} for e in engines])


def test_route_switches_to_next_when_head_paused(tmp_path: Path) -> None:
    quota = _quota(tmp_path)
    _pause(quota, "claude")
    gate = _route_gate(tmp_path, quota)
    task = _task("claude -p hi", engine="claude", annotations={"route": _route("claude", "codex")})
    plan = _plan(engine="claude")

    assert gate.check("task-1", task, plan).outcome == "pass"
    assert plan.engine == "codex"
    assert task.engine == "codex"
    assert task.command == "codex -p hi"

    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    jsonschema.Draft202012Validator(load_schema("audit-record")).validate(record)
    assert record["event_type"] == "route_switched"
    assert record["from_engine"] == "claude"
    assert record["to_engine"] == "codex"


def test_route_waits_when_all_candidates_paused(tmp_path: Path) -> None:
    quota = _quota(tmp_path)
    _pause(quota, "claude")
    _pause(quota, "codex")
    gate = _route_gate(tmp_path, quota)
    task = _task(engine="claude", annotations={"route": _route("claude", "codex")})
    verdict = gate.check("task-1", task, _plan(engine="claude"))
    assert verdict.outcome == "wait"
    assert verdict.reason
    assert task.engine == "claude"


def test_route_head_available_does_not_switch(tmp_path: Path) -> None:
    gate = _route_gate(tmp_path, _quota(tmp_path))
    task = _task("claude -p hi", engine="claude", annotations={"route": _route("claude", "codex")})
    plan = _plan(engine="claude")
    assert gate.check("task-1", task, plan).outcome == "pass"
    assert plan.engine == "claude"
    assert not (tmp_path / "audit.jsonl").exists()


def test_route_skips_quarantined_fallback(tmp_path: Path) -> None:
    quota = _quota(tmp_path)
    _pause(quota, "claude")
    quarantine = EngineQuarantine()
    quarantine.enter("codex", cooldown=300)
    gate = _route_gate(tmp_path, quota, quarantine)
    task = _task(engine="claude", annotations={"route": _route("claude", "codex")})
    assert gate.check("task-1", task, _plan(engine="claude")).outcome == "wait"


def test_single_engine_paused_waits_and_reserved_passes(tmp_path: Path) -> None:
    quota = _quota(tmp_path)
    _pause(quota, "claude")
    gate = _route_gate(tmp_path, quota)
    task = _task("claude -p hi", engine="claude")
    assert gate.check("task-1", task, _plan(engine="claude")).outcome == "wait"
    plan = _plan(engine="claude")
    plan.quota_reserved_engine = "claude"
    assert gate.check("task-1", task, plan).outcome == "pass"


def test_no_engine_passes(tmp_path: Path) -> None:
    gate = _route_gate(tmp_path, _quota(tmp_path))
    assert gate.check("task-1", _task("echo hi"), _plan()).outcome == "pass"


# --- apply_resume ----------------------------------------------------------


def test_resume_not_requested(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    task = _task("claude -p hi", engine="claude")
    result = apply_resume("task-1", task, session_store=store, effective_cwd=str(tmp_path))
    assert result == ResumeResolution("not_requested")
    assert task.command == "claude -p hi"


def test_resume_injects_session_id(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.record("parent", "claude", "sess-123")
    task = _task("claude -p hi", engine="claude", annotations={"resume_from_uuid": "parent"})
    result = apply_resume("task-1", task, session_store=store, effective_cwd=str(tmp_path))
    assert result.status == "resumed"
    assert "sess-123" in task.command
    assert task.annotations["resumed_session_id"] == "sess-123"


def test_resume_missing_session(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    task = _task("claude -p hi", engine="claude", annotations={"resume_from_uuid": "parent"})
    result = apply_resume("task-1", task, session_store=store, effective_cwd=str(tmp_path))
    assert result == ResumeResolution("unavailable", "missing_session")


def test_resume_engine_mismatch(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.record("parent", "claude", "sess-123")
    task = _task("codex exec hi", engine="codex", annotations={"resume_from_uuid": "parent"})
    result = apply_resume("task-1", task, session_store=store, effective_cwd=str(tmp_path))
    assert result == ResumeResolution("unavailable", "engine_mismatch")
    assert task.command == "codex exec hi"


def test_resume_unsupported_engine(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.record("parent", "shell", "sess-123")
    task = _task("echo hi", engine="shell", annotations={"resume_from_uuid": "parent"})
    result = apply_resume("task-1", task, session_store=store, effective_cwd=str(tmp_path))
    assert result == ResumeResolution("unavailable", "unsupported_engine")


def test_stdin_gate_ignores_less_than_inside_quotes(tmp_path: Path) -> None:
    plan = _plan(cwd=str(tmp_path))
    for cmd in ("awk '$1 < 5' data.txt", 'awk "\\$1 < 5" data.txt'):
        assert StdinInputGate().check("t", _task(cmd), plan).outcome == "pass"


def test_stdin_gate_quoted_path_with_space(tmp_path: Path) -> None:
    (tmp_path / "my project").mkdir()
    (tmp_path / "my project" / "order.md").write_text("x", encoding="utf-8")
    plan = _plan(cwd=str(tmp_path))
    gate = StdinInputGate()
    ok = gate.check("t", _task("claude -p < '%s/my project/order.md'" % tmp_path), plan)
    assert ok.outcome == "pass"
    bad = gate.check("t", _task("claude -p < '%s/my project/none.md'" % tmp_path), plan)
    assert bad.outcome == "fail"
    assert bad.done_code == DONE_SKIPPED_MISSING_INPUT
