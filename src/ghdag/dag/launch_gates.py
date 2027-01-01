"""Pre-launch gate chain for TaskLauncher."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol

from ghdag.core.command import inject_resume
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import GhdagError
from ghdag.core.vocabulary import DONE_SKIPPED_MISSING_INPUT, DONE_UNKNOWN_FAILURE
from ghdag.dag._node_groups import NodeGroups
from ghdag.dag._node_state import NodeState
from ghdag.dag._nodes import NodeSpec, add_counts, pick_node
from ghdag.dag._process_host import _STDIN_REDIR_RE
from ghdag.dag.engine_quarantine import EngineQuarantine
from ghdag.dag.models import Task
from ghdag.io.atomic import atomic_write_text
from ghdag.io.audit import append_audit_record, now_ts, write_quarantine_audit
from ghdag.llm.quota_probe import QuotaProbeResult, exhausted_resume_at
from ghdag.llm.session import SessionStore
from ghdag.metrics.parsers import parse_engine_model
from ghdag.quota import AdmissionDecision, AdmissionStatus, QuotaGate

logger = logging.getLogger(__name__)

_PRELAUNCH_PROBE_TTL_SEC = 300
_PRELAUNCH_PROBE_TIMEOUT_SEC = 30

Outcome = Literal["pass", "wait", "fail"]
ResumeStatus = Literal["not_requested", "resumed", "unavailable"]
ResumeUnavailableReason = Literal[
    "missing_session", "engine_mismatch", "cwd_mismatch", "unsupported_engine"
]


@dataclass(frozen=True)
class ResumeResolution:
    status: ResumeStatus
    reason: ResumeUnavailableReason | None = None


@dataclass(frozen=True)
class GateVerdict:
    outcome: Outcome
    reason: str | None = None
    done_code: str | None = None
    log_level: int | None = None
    failure_message: str | None = None


@dataclass
class LaunchPlan:
    cwd: str | None
    engine: str | None
    busy_counts: dict[str, dict[str, int]]
    node: str | None = None
    node_group: str | None = None
    quota_reserved_engine: str | None = None


class LaunchGate(Protocol):
    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict: ...


def route_head_engine(task: Task) -> str | None:
    """Return the first route candidate's engine, or None without a route."""
    route_raw = task.annotations.get("route")
    if isinstance(route_raw, str):
        try:
            route_raw = json.loads(route_raw)
        except ValueError:
            return None
    if not isinstance(route_raw, list) or not route_raw:
        return None
    head = route_raw[0]
    if not isinstance(head, dict):
        return None
    engine = head.get("engine")
    return engine if isinstance(engine, str) and engine else None


def _effective_cwd(cwd: str | None) -> str:
    return os.path.realpath(cwd or os.getcwd())


def run_gates(
    gates: Sequence[LaunchGate],
    uuid: str,
    task: Task,
    plan: LaunchPlan,
) -> GateVerdict:
    for gate in gates:
        verdict = gate.check(uuid, task, plan)
        if verdict.outcome != "pass":
            return verdict
    return GateVerdict("pass")


def build_launch_gates(
    *,
    quarantine: EngineQuarantine,
    waiting: QuotaWaitingGate,
    nodes: list[NodeSpec],
    node_groups: NodeGroups,
    node_state: NodeState,
    quota_gate_holder: list[QuotaGate],
    quota_probe_fn: Callable[..., QuotaProbeResult],
    monotonic_fn: Callable[[], float],
    audit_path: Path,
    timezone: str | None,
) -> list[LaunchGate]:
    return [
        TaskCwdGate(),
        EngineQuarantineGate(quarantine, audit_path=audit_path),
        StdinInputGate(),
        NodeGate(nodes, node_groups, node_state),
        waiting,
        RouteAdmissionGate(
            quarantine=quarantine,
            quota_gate_holder=quota_gate_holder,
            quota_probe_fn=quota_probe_fn,
            monotonic_fn=monotonic_fn,
            audit_path=audit_path,
            timezone=timezone,
        ),
    ]


@dataclass
class TaskCwdGate:
    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        if not task.cwd:
            return GateVerdict("pass")
        node_label = task.annotations.get("node_label")
        if isinstance(node_label, str) and node_label:
            return GateVerdict(
                "fail",
                done_code=DONE_UNKNOWN_FAILURE,
                failure_message=(
                    "TASK_CWD_NODE_UNSUPPORTED: task cwd is not supported for "
                    "node-routed tasks (node_label=%s, cwd=%s)"
                    % (node_label, task.cwd)
                ),
            )
        if not os.path.isdir(task.cwd):
            return GateVerdict(
                "fail",
                done_code=DONE_UNKNOWN_FAILURE,
                failure_message=(
                    "TASK_CWD_MISSING: task cwd is not a directory: %s" % task.cwd
                ),
            )
        return GateVerdict("pass")


@dataclass
class EngineQuarantineGate:
    _quarantine: EngineQuarantine
    audit_path: Path

    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        head_engine = route_head_engine(task) or plan.engine
        if not isinstance(head_engine, str):
            return GateVerdict("pass")
        had_entry = self._quarantine.has_entry(head_engine)
        if self._quarantine.is_quarantined(head_engine):
            reason = "Task [%s] launch skipped: engine %s is quarantined" % (
                uuid,
                head_engine,
            )
            return GateVerdict("wait", reason=reason, log_level=logging.INFO)
        if had_entry:
            write_quarantine_audit(
                self.audit_path,
                engine=head_engine,
                action="expire",
                cooldown_sec=None,
            )
        return GateVerdict("pass")


@dataclass
class StdinInputGate:
    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        match = _STDIN_REDIR_RE.search(task.command)
        if not match:
            return GateVerdict("pass")
        input_file = match.group(1)
        base = Path(plan.cwd) if plan.cwd else Path()
        check_path = (
            Path(input_file) if Path(input_file).is_absolute() else base / input_file
        )
        if check_path.exists():
            return GateVerdict("pass")
        reason = (
            "Task [%s] skipped — stdin input file missing: %s (command: %s)"
            % (uuid, input_file, task.command)
        )
        return GateVerdict(
            "fail",
            reason=reason,
            done_code=DONE_SKIPPED_MISSING_INPUT,
            log_level=logging.ERROR,
        )


@dataclass(frozen=True)
class _QuotaWaitState:
    engines: tuple[str, ...]
    wait_kind: Literal["quota", "slot"] = "quota"


@dataclass
class QuotaWaitingGate:
    _state_dir: Path
    _quota_gate_holder: list[QuotaGate]
    _waiting_engines: dict[str, _QuotaWaitState]

    def __init__(self, state_dir: Path, quota_gate_holder: list[QuotaGate]) -> None:
        self._state_dir = state_dir
        self._quota_gate_holder = quota_gate_holder
        self._waiting_engines = {}

    @property
    def _quota_gate(self) -> QuotaGate:
        return self._quota_gate_holder[0]

    def enter(
        self,
        uuid: str,
        engines: tuple[str, ...],
        *,
        wait_kind: Literal["quota", "slot"] = "quota",
    ) -> None:
        state = _QuotaWaitState(engines=engines, wait_kind=wait_kind)
        self._waiting_engines[uuid] = state
        self._write_waiting_file(uuid, state)

    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        waiting_state = self._waiting_engines.get(uuid)
        if not waiting_state:
            return GateVerdict("pass")
        waiting = waiting_state.engines
        defer_reason: str | None = None
        for eng in waiting:
            if waiting_state.wait_kind == "slot":
                decision = self._quota_gate.begin_run(task_uuid=uuid, engine=eng)
            else:
                decision = self._quota_gate.admit(
                    task_uuid=uuid,
                    engine=eng,
                    phase="launch",
                )
            if decision.allowed:
                self._waiting_engines.pop(uuid, None)
                self._remove_waiting_file(uuid)
                if waiting_state.wait_kind == "slot":
                    plan.quota_reserved_engine = eng
                return GateVerdict("pass")
            defer_reason = decision.reason
        reason = "Task [%s] launch deferred by quota gate: engine=%s reason=%s" % (
            uuid,
            ",".join(waiting),
            defer_reason,
        )
        return GateVerdict("wait", reason=reason, log_level=logging.INFO)

    def restore(self, tasks: dict[str, Task], known_done: set[str]) -> list[str]:
        waiting_dir = self._state_dir / "quota-waiting"
        if not waiting_dir.is_dir():
            return []
        restored: list[str] = []
        for path in sorted(waiting_dir.glob("*.json")):
            uuid = path.stem
            if uuid not in tasks or uuid in known_done:
                self._waiting_engines.pop(uuid, None)
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning(
                        "Failed to remove stale quota-waiting file %s; remove it by hand",
                        path,
                        exc_info=True,
                    )
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                logger.warning(
                    "Corrupt quota-waiting file %s — ignoring; remove or repair the file",
                    path,
                )
                continue
            if not isinstance(payload, dict):
                logger.warning(
                    "Corrupt quota-waiting file %s — ignoring; remove or repair the file",
                    path,
                )
                continue
            engines = payload.get("engines")
            if not isinstance(engines, list) or not all(
                isinstance(e, str) for e in engines
            ):
                logger.warning(
                    "Corrupt quota-waiting file %s — ignoring; remove or repair the file",
                    path,
                )
                continue
            wait_kind_raw = payload.get("wait_kind", "quota")
            if wait_kind_raw not in ("quota", "slot"):
                logger.warning(
                    "Corrupt quota-waiting file %s — ignoring; remove or repair the file",
                    path,
                )
                continue
            wait_kind: Literal["quota", "slot"] = wait_kind_raw
            self._waiting_engines[uuid] = _QuotaWaitState(
                engines=tuple(engines),
                wait_kind=wait_kind,
            )
            restored.append(uuid)
        return restored

    def _waiting_path(self, uuid: str) -> Path:
        return self._state_dir / "quota-waiting" / f"{uuid}.json"

    def _write_waiting_file(self, uuid: str, state: _QuotaWaitState) -> None:
        path = self._waiting_path(uuid)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, object] = {"engines": list(state.engines)}
        if state.wait_kind != "quota":
            payload["wait_kind"] = state.wait_kind
        atomic_write_text(path, json.dumps(payload))

    def _remove_waiting_file(self, uuid: str) -> None:
        path = self._waiting_path(uuid)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "Failed to remove quota-waiting file for [%s]; remove it by hand", uuid, exc_info=True
            )


@dataclass
class NodeGate:
    _nodes: list[NodeSpec]
    _node_groups: NodeGroups
    _node_state: NodeState

    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        node_label = task.annotations.get("node_label")
        if not isinstance(node_label, str) or not node_label:
            return GateVerdict("pass")
        excluded = self._node_state.excluded()
        node_group = task.annotations.get("node_group")
        if not isinstance(node_group, str) or not node_group:
            return self._check_pick(
                task, uuid, node_label, None, plan, excluded=excluded,
            )

        binding = self._node_groups.lookup(node_group)
        if binding is None:
            return self._check_pick(
                task, uuid, node_label, node_group, plan, excluded=excluded,
            )

        bound = self._node_by_name(binding.node)
        if bound is None:
            return GateVerdict(
                "fail",
                done_code=DONE_UNKNOWN_FAILURE,
                failure_message=(
                    "node group '%s' is bound to node '%s', which is no longer defined"
                    % (node_group, binding.node)
                ),
            )
        if binding.node in excluded:
            reason = (
                "Task [%s] launch deferred: node group '%s' is bound to node '%s', "
                "which is %s"
                % (uuid, node_group, binding.node, excluded[binding.node])
            )
            return GateVerdict("wait", reason=reason, log_level=logging.INFO)
        if node_label not in bound.labels:
            return GateVerdict(
                "fail",
                done_code=DONE_UNKNOWN_FAILURE,
                failure_message=(
                    "node group '%s' is bound to node '%s', "
                    "which no longer has label '%s'"
                    % (node_group, binding.node, node_label)
                ),
            )
        if binding.holding:
            unavailable = self._unavailable_engine_verdict(
                task, plan, bound, node_label,
            )
            if unavailable is not None:
                return unavailable
            plan.node = binding.node
            plan.node_group = node_group
            return GateVerdict("pass")
        return self._check_pick(
            task,
            uuid,
            node_label,
            node_group,
            plan,
            candidates=[bound],
            excluded=excluded,
        )

    def _node_by_name(self, name: str) -> NodeSpec | None:
        for node in self._nodes:
            if node.name == name:
                return node
        return None

    def _unavailable_engine_verdict(
        self,
        task: Task,
        plan: LaunchPlan,
        node: NodeSpec,
        node_label: str,
    ) -> GateVerdict | None:
        task_engines = _task_engines_for_node_filter(task, plan)
        blocked = task_engines.intersection(node.unavailable_engines)
        if not blocked:
            return None
        engines_str = ",".join(sorted(blocked))
        return GateVerdict(
            "fail",
            done_code=DONE_UNKNOWN_FAILURE,
            failure_message=(
                "no node with label '%s' supports engine(s) %s"
                % (node_label, engines_str)
            ),
        )

    def _check_pick(
        self,
        task: Task,
        uuid: str,
        node_label: str,
        node_group: str | None,
        plan: LaunchPlan,
        *,
        candidates: Sequence[NodeSpec] | None = None,
        excluded: dict[str, str] | None = None,
    ) -> GateVerdict:
        pool = candidates if candidates is not None else self._nodes
        exc = excluded or {}
        task_engines = _task_engines_for_node_filter(task, plan)
        nodes = [
            n
            for n in pool
            if n.name not in exc
            and not task_engines.intersection(n.unavailable_engines)
        ]
        if task_engines:
            blocked = [
                n
                for n in pool
                if n.name not in exc
                and node_label in n.labels
                and task_engines.intersection(n.unavailable_engines)
            ]
            # Fail only when no label-matching node could ever run the engine.
            # A supporting node that is merely excluded (unreachable) is
            # transient, so fall through and wait for it instead.
            supported_anywhere = any(
                node_label in n.labels
                and not task_engines.intersection(n.unavailable_engines)
                for n in pool
            )
            if blocked and not supported_anywhere:
                engines_str = ",".join(sorted(task_engines))
                return GateVerdict(
                    "fail",
                    done_code=DONE_UNKNOWN_FAILURE,
                    failure_message=(
                        "no node with label '%s' supports engine(s) %s"
                        % (node_label, engines_str)
                    ),
                )
        busy = plan.busy_counts
        if candidates is None:
            busy = add_counts(busy, self._node_groups.waiting_slots())
        pick = pick_node(nodes, node_label, busy)
        if pick == "wait":
            reason = "Task [%s] launch deferred: no free node for label %s" % (
                uuid,
                node_label,
            )
            if exc:
                label_names = {n.name for n in pool if node_label in n.labels}
                excluded_here = {
                    name: detail
                    for name, detail in exc.items()
                    if name in label_names
                }
                if excluded_here:
                    parts = ", ".join(
                        f"{name}={detail}"
                        for name, detail in sorted(excluded_here.items())
                    )
                    reason = (
                        "Task [%s] launch deferred: no free node for label %s "
                        "(excluded: %s)"
                        % (uuid, node_label, parts)
                    )
            return GateVerdict("wait", reason=reason, log_level=logging.INFO)
        if pick == "missing":
            all_matching = [n for n in pool if node_label in n.labels]
            if all_matching and exc:
                parts = ", ".join(f"{k}={v}" for k, v in sorted(exc.items()))
                reason = (
                    "Task [%s] launch deferred: no free node for label %s "
                    "(excluded: %s)"
                    % (uuid, node_label, parts)
                )
                return GateVerdict("wait", reason=reason, log_level=logging.INFO)
            return GateVerdict(
                "fail",
                done_code=DONE_UNKNOWN_FAILURE,
                failure_message="no node has label '%s'" % node_label,
            )
        plan.node = pick.name
        if node_group is not None:
            plan.node_group = node_group
        return GateVerdict("pass")


@dataclass
class RouteAdmissionGate:
    _quarantine: EngineQuarantine
    _quota_gate_holder: list[QuotaGate]
    _quota_probe_fn: Callable[..., QuotaProbeResult]
    _monotonic_fn: Callable[[], float]
    audit_path: Path
    timezone: str | None
    _last_prelaunch_probe: dict[tuple[str, str | None], float]

    def __init__(
        self,
        *,
        quarantine: EngineQuarantine,
        quota_gate_holder: list[QuotaGate],
        quota_probe_fn: Callable[..., QuotaProbeResult],
        monotonic_fn: Callable[[], float],
        audit_path: Path,
        timezone: str | None,
    ) -> None:
        self._quarantine = quarantine
        self._quota_gate_holder = quota_gate_holder
        self._quota_probe_fn = quota_probe_fn
        self._monotonic_fn = monotonic_fn
        self.audit_path = audit_path
        self.timezone = timezone
        self._last_prelaunch_probe = {}

    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        if plan.quota_reserved_engine is not None:
            return GateVerdict("pass")
        decision, resolved_engine = self._begin_run(uuid, task, plan.engine)
        if decision.allowed:
            if resolved_engine is not None:
                plan.engine = resolved_engine
            return GateVerdict("pass")
        logged_engine = resolved_engine if resolved_engine is not None else plan.engine
        reason = "Task [%s] launch deferred by quota gate: engine=%s reason=%s" % (
            uuid,
            logged_engine,
            decision.reason,
        )
        return GateVerdict("wait", reason=reason, log_level=logging.INFO)

    def _prelaunch_probe(self, engine: str, model: str | None) -> None:
        spec = ENGINE_SPECS.get(engine)
        if spec is None or not spec.prelaunch_quota_probe:
            return
        cache_key = (engine, model)
        now_mono = self._monotonic_fn()
        last = self._last_prelaunch_probe.get(cache_key)
        if last is not None and now_mono - last < _PRELAUNCH_PROBE_TTL_SEC:
            return
        self._last_prelaunch_probe[cache_key] = now_mono
        try:
            result = self._quota_probe_fn(
                engine,
                model=model,
                timeout=_PRELAUNCH_PROBE_TIMEOUT_SEC,
            )
        except GhdagError as exc:
            logger.debug(
                "prelaunch quota probe for %s failed: %s",
                engine,
                exc,
            )
            return
        if result.returncode != 0 or not result.windows:
            logger.debug(
                "prelaunch quota probe for %s returned no windows (rc=%s)",
                engine,
                result.returncode,
            )
            return
        observed_at = datetime.now(timezone.utc)
        self._quota_gate_holder[0].observe(
            engine=engine,
            windows=result.windows,
            observed_at=observed_at,
        )
        resume_at = exhausted_resume_at(result.windows)
        if resume_at is not None:
            self._quota_gate_holder[0].report(
                engine=engine,
                status="paused",
                observed_at=observed_at,
                resume_at=resume_at,
                reason="prelaunch probe: quota window exhausted",
                kind="failure",
            )

    def _begin_run(
        self,
        uuid: str,
        task: Task,
        launch_engine: str | None,
    ) -> tuple[AdmissionDecision, str | None]:
        route_raw = task.annotations.get("route")
        if not route_raw:
            return self._begin_run_single(uuid, task, launch_engine)

        if isinstance(route_raw, str):
            route_raw = json.loads(route_raw)
        if not isinstance(route_raw, list) or not route_raw:
            return self._begin_run_single(uuid, task, launch_engine)

        last_decision: AdmissionDecision | None = None
        skip_reason: str | None = None
        from_engine = task.engine or launch_engine or ""

        for index, entry in enumerate(route_raw):
            if not isinstance(entry, dict):
                continue
            cand_engine = entry.get("engine")
            if not isinstance(cand_engine, str) or not cand_engine:
                continue
            if index > 0 and self._quarantine.is_quarantined(cand_engine):
                continue
            cand_model = entry.get("model")
            model = cand_model if isinstance(cand_model, str) else None
            self._prelaunch_probe(cand_engine, model)
            decision = self._quota_gate_holder[0].begin_run(
                task_uuid=uuid, engine=cand_engine,
            )
            if decision.allowed:
                cand_command = entry.get("command")
                switched = cand_engine != task.engine or (
                    isinstance(cand_command, str) and cand_command != task.command
                )
                if switched:
                    append_audit_record(
                        self.audit_path,
                        {
                            "schema_version": 3,
                            "event_type": "route_switched",
                            "timestamp": now_ts(self.timezone),
                            "uuid": uuid,
                            "from_engine": from_engine,
                            "to_engine": cand_engine,
                            "reason": skip_reason,
                        },
                    )
                    logger.info(
                        "Task [%s] route switched: %s -> %s",
                        uuid,
                        from_engine,
                        cand_engine,
                    )
                    if isinstance(cand_command, str):
                        task.command = cand_command
                    task.engine = cand_engine
                    if "model" in entry:
                        task.model = (
                            cand_model if isinstance(cand_model, str) else None
                        )
                    launch_engine = cand_engine
                return decision, launch_engine

            last_decision = decision
            if decision.cause == "engine_limit":
                return decision, launch_engine
            if decision.cause in ("paused", "draining"):
                skip_reason = decision.reason
                continue
            return decision, launch_engine

        if last_decision is not None:
            return last_decision, launch_engine
        return (
            AdmissionDecision(False, AdmissionStatus.DEFERRED, "no route candidate", None),
            launch_engine,
        )

    def _begin_run_single(
        self,
        uuid: str,
        task: Task,
        launch_engine: str | None,
    ) -> tuple[AdmissionDecision, str | None]:
        engine_name = launch_engine or task.engine
        if engine_name is None:
            parsed, _ = parse_engine_model(task.command)
            engine_name = parsed
        if engine_name is None:
            return AdmissionDecision(True, AdmissionStatus.ALLOWED, None, None), launch_engine
        self._prelaunch_probe(engine_name, task.model)
        decision = self._quota_gate_holder[0].begin_run(
            task_uuid=uuid, engine=engine_name,
        )
        return decision, launch_engine


def _task_engines_for_node_filter(task: Task, plan: LaunchPlan) -> set[str]:
    route_raw = task.annotations.get("route")
    if route_raw:
        if isinstance(route_raw, str):
            try:
                route_raw = json.loads(route_raw)
            except ValueError:
                route_raw = None
        if isinstance(route_raw, list):
            engines: set[str] = set()
            for entry in route_raw:
                if isinstance(entry, dict):
                    engine = entry.get("engine")
                    if isinstance(engine, str) and engine:
                        engines.add(engine)
            if engines:
                return engines
    engine = plan.engine or task.engine
    if engine is None:
        parsed, _ = parse_engine_model(task.command)
        engine = parsed
    if engine is None:
        return set()
    return {engine}


def apply_resume(
    uuid: str,
    task: Task,
    *,
    session_store: SessionStore,
    effective_cwd: str | None,
) -> ResumeResolution:
    resume_from_uuid = task.annotations.get("resume_from_uuid")
    if not resume_from_uuid:
        return ResumeResolution("not_requested")
    resolved = session_store.lookup(resume_from_uuid)
    if not resolved:
        logger.warning(
            "Task [%s] resume unavailable: no session for %s; the task starts a new session, "
            "check that the parent task saved its session",
            uuid,
            resume_from_uuid,
        )
        return ResumeResolution("unavailable", "missing_session")
    parent_engine = resolved.engine
    session_id = resolved.session_id
    engine = task.engine or parent_engine
    if task.engine and parent_engine != task.engine:
        logger.warning(
            "Task [%s] resume skipped due to engine mismatch: parent=%s task=%s; "
            "give both tasks the same engine to resume",
            uuid,
            parent_engine,
            task.engine,
        )
        return ResumeResolution("unavailable", "engine_mismatch")

    spec = ENGINE_SPECS.get(engine) if engine else None
    cwd_path = _effective_cwd(effective_cwd)
    if (
        spec is not None
        and spec.resume_binds_workspace
        and (resolved.cwd is None or resolved.cwd != cwd_path)
    ):
        logger.warning(
            "Task [%s] resume skipped due to cwd mismatch: parent=%s task=%s; give both tasks the same cwd to resume",
            uuid,
            resolved.cwd,
            cwd_path,
        )
        return ResumeResolution("unavailable", "cwd_mismatch")

    if not engine:
        return ResumeResolution("unavailable", "unsupported_engine")
    spec = ENGINE_SPECS.get(engine)
    if spec is None:
        return ResumeResolution("unavailable", "unsupported_engine")
    command = inject_resume(spec, task.command, session_id)
    if command == task.command:
        return ResumeResolution("unavailable", "unsupported_engine")
    task.annotations["_command_without_resume"] = task.command
    task.annotations["resumed_session_id"] = session_id
    task.command = command
    return ResumeResolution("resumed")
