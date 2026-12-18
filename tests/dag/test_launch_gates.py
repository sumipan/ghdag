"""Launch gates — sumipan/ghdag#8745."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.vocabulary import DONE_SKIPPED_MISSING_INPUT, DONE_UNKNOWN_FAILURE
from ghdag.dag._node_groups import NodeGroups
from ghdag.dag._node_state import NodeState
from ghdag.dag._nodes import NodeSpec
from ghdag.dag.engine_quarantine import EngineQuarantine
from ghdag.dag.launch_gates import (
    EngineQuarantineGate,
    GateVerdict,
    LaunchPlan,
    NodeGate,
    QuotaWaitingGate,
    ResumeResolution,
    RouteAdmissionGate,
    StdinInputGate,
    TaskCwdGate,
    apply_resume,
    build_launch_gates,
    route_head_engine,
    run_gates,
)
from ghdag.dag.models import Task
from ghdag.llm.session import SessionStore
from ghdag.quota import QuotaGate


def test_build_launch_gates_order(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8745 AC1."""
    quarantine = EngineQuarantine()
    holder = [QuotaGate(tmp_path / "quota.json")]
    waiting = QuotaWaitingGate(tmp_path, holder)
    gates = build_launch_gates(
        quarantine=quarantine,
        waiting=waiting,
        nodes=[],
        node_groups=NodeGroups(tmp_path / "node-groups.json", lambda: 0.0),
        node_state=NodeState(tmp_path, lambda: 0.0, tmp_path / "audit.jsonl"),
        quota_gate_holder=holder,
        quota_probe_fn=MagicMock(),
        monotonic_fn=lambda: 0.0,
        audit_path=tmp_path / "audit.jsonl",
        timezone="UTC",
    )
    assert [type(g).__name__ for g in gates] == [
        "TaskCwdGate",
        "EngineQuarantineGate",
        "StdinInputGate",
        "NodeGate",
        "QuotaWaitingGate",
        "RouteAdmissionGate",
    ]


def test_task_cwd_gate_fails_when_cwd_missing(tmp_path: Path) -> None:
    """Refs #10077 AC3."""
    gate = TaskCwdGate()
    missing = tmp_path / "no-such-workdir"
    task = Task(uuid="u1", command="echo ok", cwd=str(missing))
    verdict = gate.check("u1", task, LaunchPlan(cwd=None, engine=None, busy_counts={}))
    assert verdict.outcome == "fail"
    assert verdict.done_code == DONE_UNKNOWN_FAILURE
    assert verdict.failure_message is not None
    assert "TASK_CWD_MISSING" in verdict.failure_message
    assert str(missing) in verdict.failure_message

    task_ok = Task(uuid="u2", command="echo ok")
    assert gate.check("u2", task_ok, LaunchPlan(cwd=None, engine=None, busy_counts={})).outcome == "pass"


def test_task_cwd_gate_fails_for_node_routed_task(tmp_path: Path) -> None:
    """Refs #10077 AC4."""
    gate = TaskCwdGate()
    workdir = tmp_path / "ws"
    workdir.mkdir()
    task = Task(
        uuid="u1",
        command="echo ok",
        cwd=str(workdir),
        annotations={"node_label": "gpu"},
    )
    verdict = gate.check("u1", task, LaunchPlan(cwd=None, engine=None, busy_counts={}))
    assert verdict.outcome == "fail"
    assert verdict.done_code == DONE_UNKNOWN_FAILURE
    assert verdict.failure_message is not None
    assert "TASK_CWD_NODE_UNSUPPORTED" in verdict.failure_message


def test_engine_quarantine_gate_waits_while_head_engine_quarantined(
    tmp_path: Path,
) -> None:
    """Refs sumipan/ghdag#8745 AC2."""
    quarantine = EngineQuarantine()
    gate = EngineQuarantineGate(quarantine, audit_path=tmp_path / "audit.jsonl")
    task = Task(
        uuid="u1",
        command="codex exec - < order.md",
        engine="codex",
        annotations={
            "route": [
                {"engine": "claude", "command": "claude -p hi"},
                {"engine": "codex", "command": "codex exec - < order.md"},
            ],
        },
    )
    plan = LaunchPlan(cwd=str(tmp_path), engine="codex", busy_counts={})
    quarantine.enter("claude", cooldown=3600)

    verdict = gate.check("u1", task, plan)
    assert verdict.outcome == "wait"
    assert verdict.log_level == logging.INFO
    assert verdict.reason is not None

    quarantine._quarantined["claude"] = 0.0

    verdict2 = gate.check("u1", task, plan)
    assert verdict2.outcome == "pass"
    audit_lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(audit_lines) == 1
    assert json.loads(audit_lines[0])["action"] == "expire"


def test_stdin_input_gate_fails_with_missing_input_done_code(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8745 AC3."""
    gate = StdinInputGate()
    missing = "no-such-order.md"
    task = Task(
        uuid="u2",
        command=f"codex exec - < {missing}",
        engine="codex",
    )
    plan = LaunchPlan(cwd=str(tmp_path), engine="codex", busy_counts={})
    verdict = gate.check("u2", task, plan)
    assert verdict.outcome == "fail"
    assert verdict.done_code == DONE_SKIPPED_MISSING_INPUT
    assert verdict.log_level == logging.ERROR
    assert verdict.failure_message is None

    order = tmp_path / "order.md"
    order.write_text("ok", encoding="utf-8")
    task_ok = Task(
        uuid="u2b",
        command="codex exec - < order.md",
        engine="codex",
    )
    assert gate.check("u2b", task_ok, plan).outcome == "pass"


def test_quota_waiting_gate_waits_then_passes_and_removes_file(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8745 AC4."""
    holder = [QuotaGate(tmp_path / "quota.json")]
    gate = QuotaWaitingGate(tmp_path, holder)
    uuid = "wait-uuid"
    gate.enter(uuid, ("claude",))
    waiting_path = tmp_path / "quota-waiting" / f"{uuid}.json"
    assert json.loads(waiting_path.read_text(encoding="utf-8")) == {
        "engines": ["claude"],
    }

    task = Task(uuid=uuid, command="claude -p hi", engine="claude")
    plan = LaunchPlan(cwd=str(tmp_path), engine="claude", busy_counts={})
    observed = datetime(2099, 1, 1, tzinfo=timezone.utc)
    gate._quota_gate.report(
        engine="claude",
        status="paused",
        observed_at=observed,
        resume_at=observed,
    )

    verdict = gate.check(uuid, task, plan)
    assert verdict.outcome == "wait"

    gate._quota_gate.clear(engine="claude", observed_at=observed)
    verdict2 = gate.check(uuid, task, plan)
    assert verdict2.outcome == "pass"
    assert not waiting_path.exists()


def test_quota_waiting_gate_restore_drops_done_and_unknown(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8745 AC5."""
    holder = [QuotaGate(tmp_path / "quota.json")]
    gate = QuotaWaitingGate(tmp_path, holder)
    keep_uuid = "keep-me"
    done_uuid = "known-done"
    orphan_uuid = "orphan"
    for uid, engines in (
        (keep_uuid, ("claude",)),
        (done_uuid, ("codex",)),
        (orphan_uuid, ("cursor",)),
    ):
        gate.enter(uid, engines)

    tasks = {keep_uuid: Task(uuid=keep_uuid, command="echo", engine="claude")}
    restored = gate.restore(tasks, {done_uuid})
    assert restored == [keep_uuid]
    assert (tmp_path / "quota-waiting" / f"{keep_uuid}.json").exists()
    assert not (tmp_path / "quota-waiting" / f"{done_uuid}.json").exists()
    assert not (tmp_path / "quota-waiting" / f"{orphan_uuid}.json").exists()
    assert gate._waiting_engines[keep_uuid].engines == ("claude",)
    assert gate._waiting_engines[keep_uuid].wait_kind == "quota"


def test_node_gate_waits_fails_or_picks_node(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8745 AC6."""
    nodes = [
        NodeSpec(
            name="n1",
            labels=("gpu",),
            ssh="h",
            workdir="/w",
            label_limits=(("gpu", 1),),
            max_parallel=1,
        ),
    ]
    node_groups = NodeGroups(tmp_path / "node-groups.json", lambda: 0.0)
    gate = NodeGate(nodes, node_groups, _node_state(tmp_path))
    plan = LaunchPlan(cwd="/tmp", engine="claude", busy_counts={"n1": {"gpu": 1}})
    task_wait = Task(
        uuid="nw",
        command="echo",
        engine="claude",
        annotations={"node_label": "gpu"},
    )
    wait_verdict = gate.check("nw", task_wait, plan)
    assert wait_verdict.outcome == "wait"
    assert wait_verdict.log_level == logging.INFO

    plan_busy = LaunchPlan(cwd="/tmp", engine="claude", busy_counts={})
    verdict_pass = gate.check("np", task_wait, plan_busy)
    assert verdict_pass.outcome == "pass"
    assert plan_busy.node == "n1"

    task_missing = Task(
        uuid="nm",
        command="echo",
        engine="claude",
        annotations={"node_label": "missing-label"},
    )
    verdict_fail = gate.check("nm", task_missing, LaunchPlan(cwd="/tmp", engine="claude", busy_counts={}))
    assert verdict_fail.outcome == "fail"
    assert verdict_fail.done_code == DONE_UNKNOWN_FAILURE
    assert verdict_fail.failure_message == "no node has label 'missing-label'"


def test_run_gates_stops_at_first_wait() -> None:
    """Refs sumipan/ghdag#8745 AC7."""

    class AlwaysWait:
        def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
            return GateVerdict("wait", reason="blocked")

    seen: list[str] = []

    class Recorder:
        def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
            seen.append(uuid)
            return GateVerdict("pass")

    task = Task(uuid="x", command="echo", engine="claude")
    plan = LaunchPlan(cwd=None, engine="claude", busy_counts={})
    verdict = run_gates([AlwaysWait(), Recorder()], "x", task, plan)
    assert verdict.outcome == "wait"
    assert seen == []


def test_route_head_engine_parses_json_route() -> None:
    task = Task(
        uuid="r",
        command="echo",
        annotations={"route": json.dumps([{"engine": "claude", "command": "claude run"}])},
    )
    assert route_head_engine(task) == "claude"


def test_apply_resume_respects_workspace_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    import sys
    import types

    from ghdag.core.capabilities import Permission
    from ghdag.core.command import render_exec_command
    from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
    from ghdag.llm.registry import register_engine

    resume_engine = "sample-resume-ws"
    perm_mod_name = "ghdag._test_launch_gates_resume_perm"
    adapter_mod_name = "ghdag._test_launch_gates_resume_adapter"

    def build_flags(
        permission: Permission, dangerously_skip_permissions: bool
    ) -> list[str]:
        return ["--dangerously-skip-permissions", "--input-format", "stream-json"]

    perm_mod = types.ModuleType(perm_mod_name)
    perm_mod.build_flags = build_flags
    monkeypatch.setitem(sys.modules, perm_mod_name, perm_mod)

    class SampleAdapter:
        def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
            return stdout

        def extract_token_usage(self, stdout: bytes, stderr: bytes):
            return None

        def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple:
            return ()

        def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
            return None

        def extract_error(self, stdout: bytes, stderr: bytes):
            return None

        def classify_failure(self, returncode: int, stdout: bytes, stderr: bytes):
            return None

    adapter_mod = types.ModuleType(adapter_mod_name)
    adapter_mod.SampleAdapter = SampleAdapter
    monkeypatch.setitem(sys.modules, adapter_mod_name, adapter_mod)

    register_engine(
        EngineSpec(
            name=resume_engine,
            cli="sample-resume-cli",
            input_mode=InputMode.STDIN_NDJSON,
            prompt_flag=PromptFlag.NONE,
            prompt_flag_token=None,
            model_flag="--model",
            default_model="m",
            resume_style="flag",
            resume_binds_workspace=True,
            output_adapter=f"{adapter_mod_name}:SampleAdapter",
            permission_flag_builder=f"{perm_mod_name}:build_flags",
            bypass_permission_mode=True,
        )
    )

    def unregister_engine() -> None:
        ENGINE_SPECS.pop(resume_engine, None)
        from ghdag.llm import engines as engines_mod

        engines_mod.ENGINE_DEFAULTS.pop(resume_engine, None)
        engines_mod._ENGINE_MODELS = None

    request.addfinalizer(unregister_engine)

    parent = tmp_path / "p"
    child = tmp_path / "c"
    parent.mkdir()
    child.mkdir()
    store = SessionStore(tmp_path / ".sessions")
    store.record("parent", resume_engine, "sess-1", cwd=str(parent))
    command = render_exec_command(
        ENGINE_SPECS[resume_engine], order_path="order.md", model="m"
    )
    task = Task(
        uuid="child",
        command=command,
        engine=resume_engine,
        annotations={"resume_from_uuid": "parent"},
    )
    apply_resume(
        "child",
        task,
        session_store=store,
        effective_cwd=str(parent),
    )
    assert task.annotations.get("resumed_session_id") == "sess-1"

    task2 = Task(
        uuid="child-2",
        command=command,
        engine=resume_engine,
        annotations={"resume_from_uuid": "parent"},
    )
    apply_resume(
        "child-2",
        task2,
        session_store=store,
        effective_cwd=str(child),
    )
    assert "resumed_session_id" not in task2.annotations


def _node_state(tmp_path: Path) -> NodeState:
    return NodeState(tmp_path, lambda: 0.0, tmp_path / "audit.jsonl")


def _two_impl_nodes() -> list[NodeSpec]:
    return [
        NodeSpec(
            name="n1",
            labels=("impl",),
            ssh="h1",
            workdir="/w1",
            label_limits=(("impl", 1),),
            max_parallel=1,
        ),
        NodeSpec(
            name="n2",
            labels=("impl",),
            ssh="h2",
            workdir="/w2",
            label_limits=(("impl", 1),),
            max_parallel=1,
        ),
    ]


def test_bound_node_missing_fails_with_group_and_node_name(tmp_path: Path) -> None:
    """AC5."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, lambda: 1.0)
    groups.acquire("g", "vanished", "impl")
    gate = NodeGate(_two_impl_nodes(), groups, _node_state(tmp_path))
    task = Task(
        uuid="t1",
        command="echo",
        annotations={"node_label": "impl", "node_group": "g"},
    )
    plan = LaunchPlan(cwd="/tmp", engine="shell", busy_counts={})
    verdict = gate.check("t1", task, plan)
    assert verdict.outcome == "fail"
    assert verdict.failure_message is not None
    assert "g" in verdict.failure_message
    assert "vanished" in verdict.failure_message


def test_released_group_waits_for_bound_node_only(tmp_path: Path) -> None:
    """AC4."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, lambda: 1.0)
    groups.acquire("g", "n1", "impl")
    groups.release_finished(
        {"first": Task(
            uuid="first",
            command="echo",
            annotations={"node_label": "impl", "node_group": "g"},
        )},
        {"first"},
    )
    gate = NodeGate(_two_impl_nodes(), groups, _node_state(tmp_path))
    task = Task(
        uuid="second",
        command="echo",
        annotations={"node_label": "impl", "node_group": "g"},
    )
    plan = LaunchPlan(
        cwd="/tmp",
        engine="shell",
        busy_counts={"n1": {"impl": 1}},
    )
    verdict = gate.check("second", task, plan)
    assert verdict.outcome == "wait"


def test_drained_node_is_skipped_and_waits_when_no_other_candidate(
    tmp_path: Path,
) -> None:
    """Refs #9392 AC5."""
    state = _node_state(tmp_path)
    state.drain("build-1", "maint")
    nodes = [
        NodeSpec("build-1", ("linux",), "h1", "/w", (("linux", 1),), max_parallel=1),
        NodeSpec("build-2", ("linux",), "h2", "/w", (("linux", 1),), max_parallel=1),
    ]
    gate = NodeGate(nodes, NodeGroups(tmp_path / "g.json", lambda: 0.0), state)
    task = Task(
        uuid="t1",
        command="echo",
        annotations={"node_label": "linux"},
    )
    busy_free = LaunchPlan(cwd="/tmp", engine="shell", busy_counts={})
    verdict = gate.check("t1", task, busy_free)
    assert verdict.outcome == "pass"
    assert busy_free.node == "build-2"

    busy_full = LaunchPlan(
        cwd="/tmp",
        engine="shell",
        busy_counts={"build-2": {"linux": 1}},
    )
    verdict_wait = gate.check("t2", task, busy_full)
    assert verdict_wait.outcome == "wait"
    assert verdict_wait.reason is not None
    assert "drained" in verdict_wait.reason


def test_bound_node_group_waits_while_node_drained_then_launches(
    tmp_path: Path,
) -> None:
    """Refs #9392 AC11."""
    groups = NodeGroups(tmp_path / "node-groups.json", lambda: 1.0)
    groups.acquire("G", "build-1", "impl")
    state = _node_state(tmp_path)
    nodes = [
        NodeSpec("build-1", ("impl",), "h1", "/w1", (("impl", 1),), max_parallel=1),
        NodeSpec("build-2", ("impl",), "h2", "/w2", (("impl", 1),), max_parallel=1),
    ]
    gate = NodeGate(nodes, groups, state)
    task = Task(
        uuid="t1",
        command="echo",
        annotations={"node_label": "impl", "node_group": "G"},
    )
    plan = LaunchPlan(cwd="/tmp", engine="shell", busy_counts={})
    state.drain("build-1", "down")
    verdict = gate.check("t1", task, plan)
    assert verdict.outcome == "wait"
    assert verdict.reason is not None
    assert "G" in verdict.reason
    assert "build-1" in verdict.reason

    state.resume("build-1")
    verdict2 = gate.check("t1", task, plan)
    assert verdict2.outcome == "pass"
    assert plan.node == "build-1"


def test_waiting_groups_block_new_pick_but_not_each_other(tmp_path: Path) -> None:
    """Refs #9874 AC6."""
    nodes = [
        NodeSpec(
            "n1",
            ("impl",),
            "h1",
            "/w",
            (("impl", 1),),
            max_parallel=1,
        ),
    ]
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, lambda: 1.0)
    for name in ("g1", "g2"):
        groups.acquire(name, "n1", "impl")
        groups.release_finished(
            {name: Task(
                uuid=name,
                command="echo",
                annotations={"node_label": "impl", "node_group": name},
            )},
            {name},
        )
    tasks = {
        "g1-next": Task(
            uuid="g1-next",
            command="echo",
            annotations={"node_label": "impl", "node_group": "g1"},
        ),
        "g2-next": Task(
            uuid="g2-next",
            command="echo",
            annotations={"node_label": "impl", "node_group": "g2"},
        ),
    }
    groups.update_startable(tasks, set())
    gate = NodeGate(nodes, groups, _node_state(tmp_path))

    new_task = Task(
        uuid="new",
        command="echo",
        annotations={"node_label": "impl", "node_group": "new-g"},
    )
    new_plan = LaunchPlan(cwd="/tmp", engine="shell", busy_counts={})
    assert gate.check("new", new_task, new_plan).outcome == "wait"

    for uid, group in (("g1-next", "g1"), ("g2-next", "g2")):
        task = tasks[uid]
        plan = LaunchPlan(cwd="/tmp", engine="shell", busy_counts={})
        assert gate.check(uid, task, plan).outcome == "pass"
        assert plan.node == "n1"


def test_node_gate_routes_engine_away_from_unavailable_node(
    tmp_path: Path,
) -> None:
    """Refs #9892 AC8."""
    nodes = [
        NodeSpec(
            name="n1",
            labels=("impl",),
            ssh="h1",
            workdir="/w",
            label_limits=(("impl", 1),),
            unavailable_engines=("codex",),
        ),
        NodeSpec(
            name="n2",
            labels=("impl",),
            ssh="h2",
            workdir="/w2",
            label_limits=(("impl", 1),),
        ),
    ]
    gate = NodeGate(
        nodes,
        NodeGroups(tmp_path / "groups.json", lambda: 0.0),
        NodeState(tmp_path, lambda: 0.0, tmp_path / "audit.jsonl"),
    )
    codex_task = Task(
        uuid="codex-task",
        command="codex exec",
        engine="codex",
        annotations={"node_label": "impl"},
    )
    codex_plan = LaunchPlan(cwd=str(tmp_path), engine="codex", busy_counts={})
    verdict = gate.check("codex-task", codex_task, codex_plan)
    assert verdict.outcome == "pass"
    assert codex_plan.node == "n2"

    claude_task = Task(
        uuid="claude-task",
        command="claude -p hi",
        engine="claude",
        annotations={"node_label": "impl"},
    )
    claude_plan = LaunchPlan(cwd=str(tmp_path), engine="claude", busy_counts={})
    assert gate.check("claude-task", claude_task, claude_plan).outcome == "pass"
    assert claude_plan.node == "n1"


def test_node_gate_fails_when_only_node_blocks_engine(tmp_path: Path) -> None:
    """Refs #9892 AC8."""
    nodes = [
        NodeSpec(
            name="n1",
            labels=("impl",),
            ssh="h1",
            workdir="/w",
            label_limits=(("impl", 1),),
            unavailable_engines=("codex",),
        ),
    ]
    gate = NodeGate(
        nodes,
        NodeGroups(tmp_path / "groups.json", lambda: 0.0),
        NodeState(tmp_path, lambda: 0.0, tmp_path / "audit.jsonl"),
    )
    task = Task(
        uuid="t",
        command="codex exec",
        engine="codex",
        annotations={"node_label": "impl"},
    )
    plan = LaunchPlan(cwd=str(tmp_path), engine="codex", busy_counts={})
    verdict = gate.check("t", task, plan)
    assert verdict.outcome == "fail"
    assert verdict.failure_message is not None
    assert "impl" in verdict.failure_message
    assert "codex" in verdict.failure_message


def test_node_gate_waits_when_supporting_node_is_only_excluded(
    tmp_path: Path,
) -> None:
    """A drained node that supports the engine makes the task wait, not fail."""
    state = _node_state(tmp_path)
    state.drain("n2", "maint")
    nodes = [
        NodeSpec(
            name="n1",
            labels=("impl",),
            ssh="h1",
            workdir="/w",
            label_limits=(("impl", 1),),
            unavailable_engines=("codex",),
        ),
        NodeSpec(
            name="n2",
            labels=("impl",),
            ssh="h2",
            workdir="/w2",
            label_limits=(("impl", 1),),
        ),
    ]
    gate = NodeGate(nodes, NodeGroups(tmp_path / "groups.json", lambda: 0.0), state)
    task = Task(
        uuid="t",
        command="codex exec",
        engine="codex",
        annotations={"node_label": "impl"},
    )
    plan = LaunchPlan(cwd=str(tmp_path), engine="codex", busy_counts={})
    verdict = gate.check("t", task, plan)
    assert verdict.outcome == "wait"
    assert plan.node is None


def test_wait_slot_reserves_only_one_task_per_available_slot(tmp_path: Path) -> None:
    """Refs #10036 AC3."""
    holder = [QuotaGate(tmp_path / "quota.json", limits={"codex": 1})]
    gate = QuotaWaitingGate(tmp_path, holder)
    for uid in ("s1", "s2", "s3"):
        gate.enter(uid, ("codex",), wait_kind="slot")

    plans = {
        uid: LaunchPlan(cwd=str(tmp_path), engine="codex", busy_counts={})
        for uid in ("s1", "s2", "s3")
    }
    tasks = {
        uid: Task(uuid=uid, command="codex exec", engine="codex")
        for uid in ("s1", "s2", "s3")
    }
    v1 = gate.check("s1", tasks["s1"], plans["s1"])
    v2 = gate.check("s2", tasks["s2"], plans["s2"])
    v3 = gate.check("s3", tasks["s3"], plans["s3"])
    assert v1.outcome == "pass"
    assert v2.outcome == "wait"
    assert v3.outcome == "wait"
    assert plans["s1"].quota_reserved_engine == "codex"


def test_wait_slot_reservation_keeps_shell_launch_engine(tmp_path: Path) -> None:
    """A shell task reserves its LLM slot without becoming an LLM task."""
    holder = [QuotaGate(tmp_path / "quota.json", limits={"codex": 1})]
    waiting = QuotaWaitingGate(tmp_path, holder)
    uuid = "shell-slot"
    waiting.enter(uuid, ("codex",), wait_kind="slot")
    task = Task(uuid=uuid, command="run-llm-step", engine="shell")
    plan = LaunchPlan(cwd=str(tmp_path), engine="shell", busy_counts={})

    assert waiting.check(uuid, task, plan).outcome == "pass"
    assert plan.quota_reserved_engine == "codex"

    admission = RouteAdmissionGate(
        quarantine=EngineQuarantine(),
        quota_gate_holder=holder,
        quota_probe_fn=lambda *args, **kwargs: None,
        monotonic_fn=lambda: 0.0,
        audit_path=tmp_path / "audit.jsonl",
        timezone=None,
    )
    assert admission.check(uuid, task, plan).outcome == "pass"
    assert plan.engine == "shell"


def test_wait_slot_waits_while_all_candidate_engines_are_paused(
    tmp_path: Path,
) -> None:
    """Refs #10036 AC5."""
    holder = [QuotaGate(tmp_path / "quota.json", limits={"codex": 1})]
    gate = QuotaWaitingGate(tmp_path, holder)
    uuid = "slot-wait"
    gate.enter(uuid, ("claude", "codex"), wait_kind="slot")
    observed = datetime(2099, 1, 1, tzinfo=timezone.utc)
    for eng in ("claude", "codex"):
        gate._quota_gate.report(
            engine=eng,
            status="paused",
            observed_at=observed,
            resume_at=observed,
        )
    task = Task(uuid=uuid, command="claude -p hi", engine="claude")
    plan = LaunchPlan(cwd=str(tmp_path), engine="claude", busy_counts={})
    paused_verdict = gate.check(uuid, task, plan)
    assert paused_verdict.outcome == "wait"
    assert (tmp_path / "quota-waiting" / f"{uuid}.json").exists()

    gate._quota_gate.clear(engine="codex", observed_at=observed)
    plan_after = LaunchPlan(cwd=str(tmp_path), engine="claude", busy_counts={})
    assert gate.check(uuid, task, plan_after).outcome == "pass"
    assert plan_after.quota_reserved_engine == "codex"


def test_quota_waiting_gate_restore_legacy_wait_kind_defaults_quota(
    tmp_path: Path,
) -> None:
    """Refs #10036 — files without wait_kind behave as quota waits."""
    holder = [QuotaGate(tmp_path / "quota.json")]
    gate = QuotaWaitingGate(tmp_path, holder)
    uuid = "legacy"
    waiting_dir = tmp_path / "quota-waiting"
    waiting_dir.mkdir(parents=True)
    (waiting_dir / f"{uuid}.json").write_text(
        json.dumps({"engines": ["claude"]}),
        encoding="utf-8",
    )
    tasks = {uuid: Task(uuid=uuid, command="echo", engine="claude")}
    assert gate.restore(tasks, set()) == [uuid]
    assert gate._waiting_engines[uuid].wait_kind == "quota"


def test_external_resume_success(tmp_path: Path) -> None:
    """Refs #10306 AC1 — stored parent session is injected into the child command."""
    store = SessionStore(tmp_path / ".sessions")
    parent_uuid = "11111111-1111-1111-1111-111111111111"
    store.record(parent_uuid, "claude", "sess-parent")
    command = render_exec_command(
        ENGINE_SPECS["claude"],
        order_path="order.md",
        model="claude-sonnet-4-6",
    )
    task = Task(
        uuid="child",
        command=command,
        engine="claude",
        annotations={"resume_from_uuid": parent_uuid, "resume_required": "true"},
    )
    resolution = apply_resume(
        "child",
        task,
        session_store=store,
        effective_cwd=str(tmp_path),
    )
    assert resolution == ResumeResolution("resumed")
    assert task.annotations.get("resumed_session_id") == "sess-parent"
    assert "--resume" in task.command or "resume" in task.command


def test_optional_missing_resume_falls_back_to_fresh(tmp_path: Path) -> None:
    """Refs #10306 AC4 — missing parent session leaves the original command."""
    missing_uuid = "22222222-2222-2222-2222-222222222222"
    command = render_exec_command(
        ENGINE_SPECS["claude"],
        order_path="order.md",
        model="claude-sonnet-4-6",
    )
    task = Task(
        uuid="child",
        command=command,
        engine="claude",
        annotations={"resume_from_uuid": missing_uuid},
    )
    resolution = apply_resume(
        "child",
        task,
        session_store=SessionStore(tmp_path / ".sessions"),
        effective_cwd=str(tmp_path),
    )
    assert resolution.status == "unavailable"
    assert resolution.reason == "missing_session"
    assert "resumed_session_id" not in task.annotations
    assert task.command == command


def test_required_missing_resume_does_not_launch(tmp_path: Path) -> None:
    """Refs #10306 AC5 — unavailable resume with required blocks before injection."""
    missing_uuid = "33333333-3333-3333-3333-333333333333"
    resolution = apply_resume(
        "child",
        Task(
            uuid="child",
            command="claude -p hi",
            engine="claude",
            annotations={
                "resume_from_uuid": missing_uuid,
                "resume_required": "true",
            },
        ),
        session_store=SessionStore(tmp_path / ".sessions"),
        effective_cwd=str(tmp_path),
    )
    assert resolution == ResumeResolution("unavailable", "missing_session")


def test_required_engine_mismatch_does_not_launch(tmp_path: Path) -> None:
    """Refs #10306 AC6 — engine mismatch is unavailable for required resume."""
    parent_uuid = "44444444-4444-4444-4444-444444444444"
    store = SessionStore(tmp_path / ".sessions")
    store.record(parent_uuid, "claude", "sess-parent")
    task = Task(
        uuid="child",
        command="agent -p --force < order.md",
        engine="cursor",
        annotations={
            "resume_from_uuid": parent_uuid,
            "resume_required": "true",
        },
    )
    resolution = apply_resume(
        "child",
        task,
        session_store=store,
        effective_cwd=str(tmp_path),
    )
    assert resolution == ResumeResolution("unavailable", "engine_mismatch")
