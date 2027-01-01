"""TaskLauncher — subprocess launch, I/O threads, and completion detection."""

from __future__ import annotations

import fnmatch
import io
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from ghdag.config.env import set_pending_env_denied_count
from ghdag.config.project import resolve_settings
from ghdag.core.engine_spec import ENGINE_SPECS, InputMode, engine_launch_env, warn_if_unverified
from ghdag.core.models.metrics import FailureClass, TaskMetrics, TokenUsage
from ghdag.core.result_text import is_empty_result_text
from ghdag.core.stall_guard import (
    STALL_GUARD_INTERVAL_SEC,
    STALL_GUARD_STALL_SEC,
    StallTracker,
)
from ghdag.core.timefmt import record_now
from ghdag.core.vocabulary import (
    DONE_RESUME_UNAVAILABLE_PREFIX,
    DONE_UNKNOWN_FAILURE,
)
from ghdag.io.atomic import atomic_write_text
from ghdag.io.audit import AuditWriteError, append_audit_record, now_ts
from ghdag.io.done import mark_done_after as state_mark_done_after
from ghdag.io.redact import init_redact_patterns, redact_text
from ghdag.io.task_counts import read_counts, remove_counts, write_counts
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.engines import read_ps
from ghdag.llm.quota_probe import (
    QuotaProbeResult,
    probe_quota_windows,
)
from ghdag.llm.session import SessionStore
from ghdag.metrics.parsers import parse_engine_model
from ghdag.quota import QuotaGate, apply_task_reports

from ._node_groups import NodeGroups
from ._node_launch import NodeLaunch
from ._node_records import (
    forward_task_records,
    local_records_path,
    read_local_records,
    records_node_name,
)
from ._node_state import NodeState
from ._nodes import NodesFile, NodeSpec
from ._process_host import (
    ENV_TASK_UUID,
    LocalProcessHost,
    SshProcessHost,
    _stderr_tail,
    split_quota_reports,
    split_task_records,
    split_wrapper_marker,
)
from ._util import (
    _exit_path,
    _pid_path,
    _runner_state_dir,
    _running_path,
    _stderr_reader,
    _stdout_reader,
    _task_request_id,
)
from .circuit_breaker import CircuitBreakerPolicy
from .completion import CompletionDecision, CompletionFacts, decide_completion
from .completion_apply import (
    CompletionApplyServices,
    RepairRelaunch,
    apply_completion,
    call_task_failure,
    extract_completion_usage,
)
from .completion_apply import _run_success_postprocess as run_success_postprocess
from .completion_facts import ExitContext, observe_exit, read_completion_facts
from .engine_quarantine import EngineQuarantine
from .fanout_manager import FanOutManager
from .hooks import DagHooks
from .launch_gates import (
    LaunchPlan,
    QuotaWaitingGate,
    apply_resume,
    build_launch_gates,
    run_gates,
)
from .models import DagConfig, Task, _RunningProcess
from .orphans import (
    _MAX_INTERRUPTED_RERUNS,  # noqa: F401 — tests import from this module
    AdoptedTask,
    OrphanAdopter,
)
from .redo_manager import RedoManager, redo_max_env, strip_redo_env

logger = logging.getLogger(__name__)

init_redact_patterns(resolve_settings().redact_patterns)

_RESUME_ERROR_RE = re.compile(
    r"(resume|session|chat_id|not found|expired|invalid)",
    re.IGNORECASE,
)

def _command_supports_streaming(engine: str | None, command: str) -> bool:
    """Whether the command has the flags required for stream output."""
    from ghdag.llm.adapters import get_output_adapter
    from ghdag.llm.adapters.base import optional_adapter_method

    if not isinstance(engine, str):
        return False
    adapter = get_output_adapter(engine)
    command_streams = optional_adapter_method(adapter, "command_streams")
    if command_streams is None:
        return False
    return bool(command_streams(command))


def _engine_emits_stream_events(engine: str | None) -> bool:
    """Whether the engine can append per-line events to jobs/events on the DAG path."""
    from ghdag.llm.adapters import get_output_adapter
    from ghdag.llm.adapters.base import optional_adapter_method

    if not isinstance(engine, str):
        return False
    adapter = get_output_adapter(engine)
    return optional_adapter_method(adapter, "command_streams") is not None


def _should_use_line_reader(engine: str | None, command: str, annotations: dict) -> bool:
    """Whether to use the per-line drain. If unavailable, record stream_fallback and return False."""
    if not _engine_emits_stream_events(engine):
        return False
    if _command_supports_streaming(engine, command):
        return True
    annotations["stream_fallback"] = "true"
    return False


def _resolve_task_timeout(task: Task, default: float | None) -> float | None:
    raw = task.annotations.get("timeout_sec")
    if raw is not None:
        try:
            value = float(raw)
            if value > 0:
                return value
        except (TypeError, ValueError):
            logger.warning(
                "invalid timeout_sec annotation %r; using default %s; fix the timeout_sec annotation of the task",
                raw,
                default,
            )
    return default


def _parse_env_pattern_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _env_name_matches(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _task_env_passthrough(task: Task) -> frozenset[str]:
    raw = task.annotations.get("env_passthrough")
    if not raw:
        return frozenset()
    if isinstance(raw, list):
        return frozenset(str(item) for item in raw)
    raw = str(raw)
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return frozenset()
        if isinstance(parsed, list):
            return frozenset(str(item) for item in parsed)
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _apply_task_env_policy(
    env: dict[str, str],
    task: Task,
) -> tuple[dict[str, str], int]:
    passthrough = _task_env_passthrough(task)
    deny_patterns = _parse_env_pattern_list(resolve_settings().task_env_deny)
    denied_count = 0

    if deny_patterns:
        for key in list(env):
            if key in passthrough:
                continue
            if _env_name_matches(key, deny_patterns):
                del env[key]
                denied_count += 1
    return env, denied_count


def _build_task_env(
    uuid: str,
    task: Task,
    previous_attempt: str | None = None,
    redo_env: Mapping[str, str] | None = None,
    *,
    engine: str | None = None,
) -> tuple[dict[str, str], int]:
    env = strip_redo_env(os.environ.copy())
    env[ENV_TASK_UUID] = uuid
    env["GHDAG_RESULT_PATH"] = task.result_path or ""
    if previous_attempt is not None:
        env["GHDAG_PREVIOUS_ATTEMPT"] = previous_attempt
    env, denied_count = _apply_task_env_policy(env, task)
    workflow_dir = task.annotations.get("workflow_dir")
    if isinstance(workflow_dir, str):
        env["GHDAG_WORKFLOW_DIR"] = workflow_dir
    else:
        env.pop("GHDAG_WORKFLOW_DIR", None)
    env[ENV_TASK_UUID] = uuid
    env["GHDAG_RESULT_PATH"] = task.result_path or ""
    if previous_attempt is not None:
        env["GHDAG_PREVIOUS_ATTEMPT"] = previous_attempt
    if redo_env:
        env.update(redo_env)
    env.update(redo_max_env(task.annotations))
    env.update(engine_launch_env(engine))
    return env, denied_count


def _task_env(
    uuid: str,
    task: Task,
    previous_attempt: str | None = None,
    redo_env: Mapping[str, str] | None = None,
    *,
    engine: str | None = None,
) -> dict[str, str]:
    """Environment for a launched task: the parent's plus the task identity.

    ``GHDAG_TASK_UUID`` identifies the attempt in task and audit records so downstream
    dispatchers such as a workflow consumer can correlate it; ``GHDAG_RESULT_PATH`` is the result
    file ghdag will write for the attempt. A redo-range step running again also
    gets ``GHDAG_REDO_ATTEMPT`` / ``GHDAG_REDO_REASON_PATH`` /
    ``GHDAG_REDO_PREVIOUS_RESULT`` (``redo_env``). A step with a valid ``redo``
    definition gets ``GHDAG_REDO_MAX`` on every launch; the other three only in a rerun.
    """
    env, denied_count = _build_task_env(uuid, task, previous_attempt, redo_env, engine=engine)
    set_pending_env_denied_count(denied_count)
    return env


def _stdout_line_reader_redacting(
    proc: subprocess.Popen,
    buf: io.BytesIO,
    events_path: Path,
    on_event: Callable[[dict], None] | None = None,
) -> None:
    """Read stdout line-by-line into buf, redacting secrets in each line.

    Each redacted line is appended to events_path. on_event is called only for
    lines that parse as a JSON object.
    """
    redacted_total = 0
    try:
        stdout = proc.stdout
        if stdout is None:
            return
        events_path.parent.mkdir(parents=True, exist_ok=True)
        with open(events_path, "ab") as events_f:
            while True:
                line = stdout.readline()
                if not line:
                    break
                buf.write(line)
                try:
                    text = line.decode("utf-8", errors="replace")
                except UnicodeDecodeError:
                    events_f.write(line)
                    events_f.flush()
                    continue
                result = redact_text(text)
                redacted_total += result.count
                out_line = result.text
                if not out_line.endswith("\n") and text.endswith("\n"):
                    out_line += "\n"
                events_f.write(out_line.encode("utf-8"))
                events_f.flush()
                if on_event is None:
                    continue
                try:
                    stripped = out_line.strip()
                    if not stripped:
                        continue
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    try:
                        on_event(obj)
                    except Exception:
                        logger.warning(
                            "on_event callback failed for %s; fix the on_event callback", events_path, exc_info=True,
                        )
            if redacted_total > 0:
                summary = json.dumps(
                    {"redacted_count": redacted_total},
                    ensure_ascii=False,
                )
                events_f.write((summary + "\n").encode("utf-8"))
                events_f.flush()
    except (OSError, ValueError):
        logger.warning(
            "stream reader failed for %s (pid %s); the events file may be incomplete, "
            "check disk space and file permissions",
            events_path,
            proc.pid,
            exc_info=True,
        )
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except (OSError, ValueError):
            pass  # pipe already closed or broken; nothing left to release


class TaskLauncher:
    """Manage subprocess launch and completion detection for DAG tasks."""

    def __init__(
        self,
        config: DagConfig,
        hooks: DagHooks,
        circuit_breaker: CircuitBreakerPolicy,
        fanout_manager: FanOutManager,
        promote_fn: Callable[[str | None], None],
        quota_gate: QuotaGate | None = None,
        *,
        quota_probe_fn: Callable[..., QuotaProbeResult] = probe_quota_windows,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._hooks = hooks
        self._circuit_breaker = circuit_breaker
        self._fanout_manager = fanout_manager
        self._promote_fn = promote_fn
        self._running: dict[str, _RunningProcess] = {}
        self._adopted: dict[str, AdoptedTask] = {}
        self._cancelled: set[str] = set()
        self._interrupting: set[str] = set()
        self._session_store = SessionStore(self._state_dir() / ".sessions")
        self._quota_gate_holder: list[QuotaGate] = [
            quota_gate
            or QuotaGate(
                Path(config.quota_state_path or self._state_dir() / "quota-gate.json"),
                audit_path=Path(
                    config.quota_audit_path or self._state_dir() / "audit.jsonl"
                ),
            )
        ]
        self._quota_gate = self._quota_gate_holder[0]
        self._engine_quarantine = EngineQuarantine()
        self._last_deferred: dict[str, str] = {}
        state_dir = self._state_dir()
        self._quota_waiting = QuotaWaitingGate(state_dir, self._quota_gate_holder)
        self._node_groups = NodeGroups(state_dir / "node-groups.json", time.time)
        self._process_host = LocalProcessHost()
        self._nodes_file: NodesFile | None = None
        self._nodes: list[NodeSpec] = []
        self._node_hosts: dict[str, SshProcessHost] = {}
        if config.nodes_path is not None:
            self._nodes_file = NodesFile(config.nodes_path)
            self._nodes = self._nodes_file.nodes
            self._node_hosts = {
                n.name: SshProcessHost(n) for n in self._nodes if not n.local
            }
        self._audit_path = Path(config.audit_path or state_dir / "audit.jsonl")
        self.redo = RedoManager(config, self._audit_path)
        self._node_state = NodeState(
            state_dir,
            time.time,
            audit_path=self._audit_path,
        )
        self.node_launch = NodeLaunch(
            nodes_file=self._nodes_file,
            node_hosts=self._node_hosts,
            node_groups=self._node_groups,
            node_state=self._node_state,
            audit_path=self._audit_path,
            quota_gate_holder=self._quota_gate_holder,
        )
        self._quota_probe_fn = quota_probe_fn
        self._monotonic_fn = monotonic_fn
        self._gates = build_launch_gates(
            quarantine=self._engine_quarantine,
            waiting=self._quota_waiting,
            nodes=self._nodes,
            node_groups=self._node_groups,
            node_state=self._node_state,
            quota_gate_holder=self._quota_gate_holder,
            quota_probe_fn=self._quota_probe_fn,
            monotonic_fn=self._monotonic_fn,
            audit_path=self._audit_path,
            timezone=config.timezone,
        )
        self._orphans = OrphanAdopter(
            config=config,
            process_host=self._process_host,
            node_hosts=self._node_hosts,
            adopted=self._adopted,
            quota_gate_holder=self._quota_gate_holder,
            report_failure=self._report_orphan_failure,
            cleanup_control_files=self._cleanup_control_files,
            report_success=self._report_orphan_success,
            report_cancelled=self._report_orphan_cancelled,
            complete_from_exit=self._complete_orphan_from_exit,
        )

    def _completion_services(self) -> CompletionApplyServices:
        return CompletionApplyServices(
            config=self._config,
            hooks=self._hooks,
            quota_gate=self._quota_gate,
            quota_waiting=self._quota_waiting,
            engine_quarantine=self._engine_quarantine,
            circuit_breaker=self._circuit_breaker,
            fanout_manager=self._fanout_manager,
            session_store=self._session_store,
            promote_fn=self._promote_fn,
            redo=self.redo,
        )

    def _report_orphan_failure(
        self,
        uuid: str,
        task: Task,
        returncode: int,
        diagnostic: str,
        metrics: TaskMetrics,
    ) -> None:
        call_task_failure(
            self._completion_services(),
            uuid,
            task,
            returncode,
            diagnostic,
            metrics,
        )

    def _report_orphan_success(
        self, uuid: str, task: Task, metrics: TaskMetrics
    ) -> None:
        run_success_postprocess(
            self._completion_services(),
            uuid,
            task,
            "on_task_success",
            lambda: self._hooks.on_task_success(uuid, task, metrics),
        )

    def _report_orphan_cancelled(self, uuid: str, task: Task) -> None:
        on_cancel = getattr(self._hooks, "on_task_cancelled", None)
        if on_cancel is not None:
            on_cancel(uuid, task)

    @property
    def quota_gate(self) -> QuotaGate:
        return self._quota_gate

    def __setattr__(self, name: str, value: object) -> None:
        # Launch gates read the QuotaGate through a shared holder; keep it in
        # sync when callers replace ``_quota_gate`` on the launcher.
        object.__setattr__(self, name, value)
        if name == "_quota_gate":
            holder = getattr(self, "_quota_gate_holder", None)
            if isinstance(holder, list):
                holder[0] = value  # type: ignore[assignment]

    def _spawn(
        self,
        uuid: str,
        task: Task,
        command: str,
        engine: str | None,
        cwd: str | None,
        *,
        previous_attempt: str | None = None,
        host: LocalProcessHost | SshProcessHost | None = None,
        node_name: str | None = None,
        redo_env: Mapping[str, str] | None = None,
        pid_file: Path | None = None,
    ) -> _RunningProcess:
        warn_if_unverified(ENGINE_SPECS.get(engine) if engine else None)
        process_host = host or self._process_host
        if redo_env is None:
            info = self.redo.launch_info(uuid)
            redo_env = info.env() if info is not None else None
        env = _task_env(uuid, task, previous_attempt, redo_env, engine=engine)
        if host is None:
            records_path = local_records_path(self._state_dir(), uuid)
            records_path.parent.mkdir(parents=True, exist_ok=True)
            env = {**env, "GHDAG_TASK_RECORDS": str(records_path)}
        proc = process_host.start(
            command,
            cwd=cwd,
            env=env,
            capture_stdout=task.result_path is not None,
            pid_file=pid_file,
        )
        stdout_buf: io.BytesIO | None
        t_stdout: threading.Thread | None
        if task.result_path is not None:
            stdout_buf = io.BytesIO()
            if _should_use_line_reader(engine, command, task.annotations):
                events_path = self._events_path(uuid)

                def _on_event(event: dict, _uuid: str = uuid) -> None:
                    cb = getattr(self._hooks, "on_task_progress", None)
                    if cb is not None:
                        cb(_uuid, event)

                t_stdout = threading.Thread(
                    target=_stdout_line_reader_redacting,
                    args=(proc, stdout_buf, events_path, _on_event),
                    daemon=True,
                )
            else:
                t_stdout = threading.Thread(
                    target=_stdout_reader, args=(proc, stdout_buf), daemon=True
                )
            t_stdout.start()
        else:
            stdout_buf = None
            t_stdout = None

        stderr_buf = io.BytesIO()
        t_stderr = threading.Thread(target=_stderr_reader, args=(proc, stderr_buf), daemon=True)
        t_stderr.start()
        stall_tracker: StallTracker | None = None
        spec = ENGINE_SPECS.get(engine) if isinstance(engine, str) else None
        if (
            host is None
            and spec is not None
            and spec.stall_guard
            and isinstance(proc.pid, int)
        ):
            stall_tracker = StallTracker(
                proc.pid,
                stall_sec=STALL_GUARD_STALL_SEC,
                interval_sec=STALL_GUARD_INTERVAL_SEC,
                ps=read_ps,
            )
        rt = _RunningProcess(
            uuid=uuid,
            task=task,
            proc=proc,
            started_at=time.time(),
            started_at_mono=time.monotonic(),
            stderr_buf=stderr_buf,
            retry_depth=task.retry,
            stdout_buf=stdout_buf,
            stderr_thread=t_stderr,
            stdout_thread=t_stdout,
            stall_tracker=stall_tracker,
            host=host,
            node=node_name,
        )
        self._running[uuid] = rt
        return rt

    def _process_host_for(
        self, rt: _RunningProcess,
    ) -> LocalProcessHost | SshProcessHost:
        return rt.host or self._process_host

    def _placed_tasks(self) -> list[tuple[str | None, Task]]:
        placed: list[tuple[str | None, Task]] = [
            (rt.node, rt.task) for rt in self._running.values()
        ]
        placed.extend((at.node, at.task) for at in self._adopted.values())
        return placed

    def _report_gate_failure(self, uuid: str, task: Task, message: str) -> None:
        if task.result_path is not None:
            try:
                Path(task.result_path).write_text(
                    f"ghdag: {message}\n",
                    encoding="utf-8",
                )
            except OSError:
                logger.warning(
                    "Failed to write missing-node result for [%s]; "
                    "check queue directory permissions and free disk space",
                    uuid,
                    exc_info=True,
                )
        metrics = TaskMetrics(
            uuid=uuid,
            engine=task.engine,
            model=task.model,
            wall_time_sec=0,
            token_count=None,
            status="failure",
            started_at=time.time(),
            finished_at=time.time(),
            correlation_id=task.idempotency_key,
            failure_class=FailureClass.UNKNOWN_FAILURE,
            request_id=_task_request_id(task),
            cost_usd=None,
            cache_read_tokens=None,
            cache_creation_tokens=None,
        )
        call_task_failure(
            self._completion_services(), uuid, task, -1, message, metrics
        )

    def _restore_task_after_resume(self, task: Task, command_before_resume: str) -> None:
        if task.command != command_before_resume:
            task.command = command_before_resume
            task.annotations.pop("_command_without_resume", None)
            task.annotations.pop("resumed_session_id", None)

    def _task_cwd(self, task: Task) -> str | None:
        if task.cwd:
            return task.cwd
        return str(self._config.cwd) if self._config.cwd else None

    def launch(
        self,
        uuid: str,
        task: Task,
        deps: Sequence[Task] = (),
    ) -> bool:
        """Start a subprocess for the given task and register it in _running."""
        self.node_launch.refresh()
        cwd = self._task_cwd(task)
        launch_engine = task.engine
        if launch_engine is None:
            launch_engine, _ = parse_engine_model(task.command)
        plan = LaunchPlan(
            cwd=cwd,
            engine=launch_engine,
            busy_counts=self.node_launch.busy_counts(self._placed_tasks()),
        )
        verdict = run_gates(self._gates, uuid, task, plan)
        if verdict.outcome == "wait":
            if self._last_deferred.get(uuid) != verdict.reason:
                if verdict.reason is not None and verdict.log_level is not None:
                    logger.log(verdict.log_level, "%s", verdict.reason)
                self._last_deferred[uuid] = verdict.reason or ""
            return False
        if verdict.outcome == "fail":
            if verdict.reason is not None and verdict.log_level is not None:
                logger.log(verdict.log_level, "%s", verdict.reason)
            if verdict.done_code is not None:
                failure_message = verdict.failure_message
                state_mark_done_after(
                    self._config.exec_done_dir,
                    uuid,
                    verdict.done_code,
                    lambda: (
                        self._report_gate_failure(uuid, task, failure_message)
                        if failure_message is not None
                        else None
                    ),
                )
            elif verdict.failure_message is not None:
                self._report_gate_failure(uuid, task, verdict.failure_message)
            return False

        self._last_deferred.pop(uuid, None)
        launch_engine = plan.engine

        redo_info = self.redo.launch_info(uuid)
        if redo_info is not None:
            task.command = self.redo.redo_command(task.command, launch_engine, redo_info)

        logger.info("Launching [%s]: %s", uuid, task.command)

        command_before_resume = task.command
        resume_resolution = apply_resume(
            uuid,
            task,
            session_store=self._session_store,
            effective_cwd=cwd,
        )
        if (
            task.annotations.get("resume_required") == "true"
            and resume_resolution.status == "unavailable"
        ):
            self._quota_gate.finish_run(task_uuid=uuid)
            reason = resume_resolution.reason or "missing_session"
            done_code = f"{DONE_RESUME_UNAVAILABLE_PREFIX}{reason}"
            try:
                state_mark_done_after(
                    self._config.exec_done_dir,
                    uuid,
                    done_code,
                    lambda: self._report_gate_failure(uuid, task, done_code),
                )
            finally:
                self._restore_task_after_resume(task, command_before_resume)
            return False

        queue_dir = self._state_dir()
        counts = read_counts(queue_dir, uuid)
        previous_attempt = "interrupted" if counts.rerun_pending else None

        prep = self.node_launch.prepare(uuid, task, plan, deps, cwd, redo=redo_info)
        if prep.outcome != "proceed":
            self._quota_gate.finish_run(task_uuid=uuid)
            try:
                if prep.outcome == "fail":
                    state_mark_done_after(
                        self._config.exec_done_dir,
                        uuid,
                        DONE_UNKNOWN_FAILURE,
                        lambda: self._report_gate_failure(uuid, task, prep.message or ""),
                    )
            finally:
                self._restore_task_after_resume(task, command_before_resume)
            return False

        try:
            self._hooks.on_task_start(uuid, task)
        except AuditWriteError:
            self._quota_gate.finish_run(task_uuid=uuid)
            self.node_launch.abort(uuid, prep)
            self._restore_task_after_resume(task, command_before_resume)
            raise
        except Exception as exc:
            logger.exception("on_task_start hook failed for task [%s]: %s", uuid, exc)
            try:
                append_audit_record(
                    self._queue_audit_path(),
                    {
                        "schema_version": 3,
                        "event_type": "task_start_hook_failed",
                        "timestamp": now_ts(self._config.timezone),
                        "uuid": uuid,
                        "status": "running",
                        "component": "hooks.on_task_start",
                        "exception_type": type(exc).__name__,
                        "error_message": str(exc),
                        "correlation_id": task.idempotency_key,
                        "request_id": _task_request_id(task),
                    },
                )
            except Exception:
                logger.exception(
                    "Failed to write on_task_start hook failure audit for task [%s]",
                    uuid,
                )

        try:
            rt = self._spawn_recorded(
                uuid,
                task,
                prep.command,
                launch_engine,
                cwd,
                previous_attempt=previous_attempt,
                host=prep.host,
                node_name=prep.node,
                node=prep.node,
                redo_env=(
                    prep.redo_env
                    if prep.redo_env is not None
                    else (redo_info.env() if redo_info is not None else {})
                ),
            )
        except Exception as exc:
            self._quota_gate.finish_run(task_uuid=uuid)
            self.node_launch.abort(uuid, prep)
            self._restore_task_after_resume(task, command_before_resume)
            self._audit_spawn_failed(uuid, task, exc)
            raise

        if counts.rerun_pending:
            write_counts(queue_dir, uuid, replace(counts, rerun_pending=False))
        self.node_launch.started(uuid, task, prep, command_before_resume)
        self._audit_node_assigned(uuid, task, rt)
        return True

    def _audit_spawn_failed(self, uuid: str, task: Task, exc: BaseException) -> None:
        """Close the started record of a task whose process never started."""
        try:
            append_audit_record(
                self._queue_audit_path(),
                {
                    "schema_version": 1,
                    "event_type": "task_spawn_failed",
                    "timestamp": now_ts(self._config.timezone),
                    "uuid": uuid,
                    "status": "failure",
                    "exception_type": type(exc).__name__,
                    "error_message": str(exc),
                    "correlation_id": task.idempotency_key,
                    "request_id": _task_request_id(task),
                },
            )
        except Exception:
            logger.exception("Failed to write task_spawn_failed audit for task [%s]", uuid)

    def _audit_node_assigned(self, uuid: str, task: Task, rt: _RunningProcess) -> None:
        """Record where the spawned process runs; never fails the launch."""
        try:
            record: dict[str, object] = {
                "schema_version": 1,
                "event_type": "task_node_assigned",
                "timestamp": now_ts(self._config.timezone),
                "uuid": uuid,
                "node": records_node_name(rt.node, self._nodes),
            }
            if task.idempotency_key is not None:
                record["correlation_id"] = task.idempotency_key
            append_audit_record(self._audit_path, record)
        except Exception:
            logger.warning(
                "Failed to write task_node_assigned audit for task [%s]; check the audit file path and permissions",
                uuid,
                exc_info=True,
            )

    def request_cancel(self, uuid: str) -> None:
        """Apply a cancel request: SIGTERM now, SIGKILL after kill_grace via check_completions."""
        rt = self._running.get(uuid)
        if rt is None:
            return
        self._cancelled.add(uuid)
        if rt.term_sent_at is not None:
            return
        logger.info("Task [%s] cancel requested, sending SIGTERM", uuid)
        self._process_host_for(rt).terminate_tree(rt.proc)
        rt.term_sent_at = time.monotonic()

    def _poll_running(self, uuid: str, rt: _RunningProcess, now: float) -> bool:
        """Return True when the process has exited and exit handling should run."""
        if rt.term_sent_at is None:
            if rt.proc.poll() is None:
                task_timeout = _resolve_task_timeout(rt.task, self._config.task_timeout)
                if (
                    uuid not in self._cancelled
                    and task_timeout is not None
                    and (now - rt.started_at_mono) > task_timeout
                ):
                    logger.warning(
                        "Task [%s] exceeded timeout %.1fs, sending SIGTERM; "
                        "raise timeout_sec if the task needs more time",
                        uuid,
                        task_timeout,
                    )
                    self._process_host_for(rt).terminate_tree(rt.proc)
                    rt.term_sent_at = now
                else:
                    if rt.stall_tracker is not None:
                        for event in rt.stall_tracker.check(now):
                            logger.info(
                                "[stall-guard] task=%s sent SIGTERM to pid=%d after %.0fs: %s",
                                uuid,
                                event.pid,
                                event.stalled_sec,
                                event.parent_args_head,
                            )
                            try:
                                append_audit_record(
                                    self._queue_audit_path(),
                                    {
                                        "schema_version": 1,
                                        "event_type": "stall_guard",
                                        "timestamp": now_ts(self._config.timezone),
                                        "uuid": uuid,
                                        "pid": event.pid,
                                        "stalled_sec": event.stalled_sec,
                                        "parent_args_head": event.parent_args_head,
                                    },
                                )
                            except OSError as exc:
                                logger.warning(
                                    "[stall-guard] audit write failed: %s; check the audit file path and permissions",
                                    exc,
                                )
                    return False

        proc_host = self._process_host_for(rt)
        if rt.term_sent_at is not None:
            leader_exited = rt.proc.poll() is not None
            group_alive = (
                proc_host.group_exists(rt.proc.pid)
                if isinstance(rt.proc.pid, int)
                else (not leader_exited)
            )
            if group_alive:
                if (now - rt.term_sent_at) > self._config.kill_grace:
                    logger.info(
                        "Task [%s] still alive after grace period, sending SIGKILL",
                        uuid,
                    )
                    proc_host.kill_tree(rt.proc)
                    if rt.proc.poll() is None:
                        return False
                else:
                    return False
            elif not leader_exited:
                return False
        elif rt.proc.poll() is None:
            return False
        return True

    def _collect_process_exit(
        self, uuid: str, rt: _RunningProcess, cwd: str | None
    ) -> ExitContext | None:
        """Tear down a finished process; return None to continue the outer loop."""
        was_cancelled = uuid in self._cancelled
        was_interrupted = uuid in self._interrupting
        was_timeout = rt.term_sent_at is not None and not was_cancelled and not was_interrupted
        finished_at = time.time()
        del self._running[uuid]
        launch_ctx = self.node_launch.pop_launch_ctx(uuid)
        self._cancelled.discard(uuid)
        self._interrupting.discard(uuid)
        if isinstance(rt.host, SshProcessHost):
            rt.host.release_inputs(uuid)
        self._join_reader_threads(rt)
        stderr_bytes = rt.stderr_buf.getvalue()
        record_lines: list[bytes] = []
        if isinstance(rt.host, SshProcessHost):
            started, stderr_bytes = split_wrapper_marker(stderr_bytes)
            stderr_bytes, record_lines = split_task_records(stderr_bytes)
            stderr_bytes, report_lines = split_quota_reports(stderr_bytes)
            if report_lines:
                apply_task_reports(
                    self._quota_gate,
                    [line.decode("utf-8", errors="replace") for line in report_lines],
                    task_uuid=uuid,
                    audit_path=self._audit_path,
                )
        else:
            started = False
            record_lines = read_local_records(local_records_path(self._state_dir(), uuid))
        if record_lines:
            forward_task_records(
                record_lines,
                uuid=uuid,
                task=rt.task,
                node=records_node_name(rt.node, self._nodes),
                hooks=self._hooks,
                audit_path=self._audit_path,
                tz_name=self._config.timezone,
            )
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        returncode = rt.proc.returncode if rt.proc.returncode is not None else 1

        if (
            isinstance(rt.host, SshProcessHost)
            and not was_cancelled
            and not was_interrupted
            and rt.term_sent_at is None
            and returncode == 255
            and not started
            and rt.node is not None
        ):
            if launch_ctx is not None:
                command_before_resume, new_group = launch_ctx
                self._restore_task_after_resume(rt.task, command_before_resume)
                if new_group is not None:
                    self.node_launch.discard_group(new_group)
            try:
                self._quota_gate.finish_run(task_uuid=uuid)
            except ValueError:
                logger.exception("Failed to update running registry for [%s]", uuid)
            tail = _stderr_tail(stderr_bytes)
            self._node_state.mark_unreachable(
                rt.node,
                tail,
                task_uuid=uuid,
            )
            self._cleanup_control_files(uuid)
            return None

        task = rt.task
        engine = task.engine
        model = task.model
        if engine is None:
            engine, model = parse_engine_model(task.command)

        stdout_data = rt.stdout_buf.getvalue() if rt.stdout_buf else b""

        resume_fallback_relaunched = False
        try:
            if (
                not was_cancelled
                and not was_timeout
                and not was_interrupted
                and returncode != 0
                and self._is_resume_fallback_target(task, stderr_text)
            ):
                original_command = task.annotations.get("_command_without_resume")
                if task.annotations.get("resume_required") == "true":
                    task.annotations["_resume_runtime_failed"] = "true"
                elif original_command and self._circuit_breaker.tripped:
                    self._defer_relaunch(uuid, reason="resume fallback")
                    resume_fallback_relaunched = True
                    return None
                elif original_command:
                    logger.info(
                        "Retrying [%s] without --resume due to session-related failure",
                        uuid,
                    )
                    task.annotations["_resume_fallback_launched"] = "true"
                    task.command = original_command
                    fallback = self._spawn_recorded(
                        uuid, task, original_command, engine, cwd
                    )
                    self._audit_node_assigned(uuid, task, fallback)
                    resume_fallback_relaunched = True
        finally:
            if not resume_fallback_relaunched:
                # running/<uuid>.json stays until the terminal record is
                # written (see check_completions).
                self._remove_cancel_file(uuid)
                try:
                    self._quota_gate.finish_run(task_uuid=uuid)
                except ValueError:
                    logger.exception("Failed to update running registry for [%s]", uuid)

        if resume_fallback_relaunched or was_interrupted:
            return None

        return ExitContext(
            was_cancelled=was_cancelled,
            was_timeout=was_timeout,
            finished_at=finished_at,
            returncode=returncode,
            stderr_text=stderr_text,
            stdout_data=stdout_data,
            stderr_bytes=stderr_bytes,
            task=task,
            engine=engine,
            model=model,
            started_at=rt.started_at,
        )

    def _follow_repair_relaunch(
        self,
        uuid: str,
        exit_ctx: ExitContext,
        facts: CompletionFacts,
        relaunch: RepairRelaunch,
        *,
        effective_result_path: str | None,
        cwd: str | None,
        usage: TokenUsage | None,
    ) -> bool:
        if self._circuit_breaker.tripped:
            self._defer_relaunch(uuid, reason="repair turn")
            return True
        if self._relaunch_running_task(
            uuid, exit_ctx.task, relaunch.engine, relaunch.command, cwd
        ):
            return True
        try:
            self._quota_gate.finish_run(task_uuid=uuid)
        except ValueError:
            logger.exception("Failed to update running registry for [%s]", uuid)
        nested = apply_completion(
            self._completion_services(),
            uuid,
            exit_ctx,
            facts,
            relaunch.fallback,
            effective_result_path=effective_result_path,
            usage=usage,
        )
        if nested is not None:
            return self._follow_repair_relaunch(
                uuid,
                exit_ctx,
                facts,
                nested,
                effective_result_path=effective_result_path,
                cwd=cwd,
                usage=usage,
            )
        return False

    def _apply_completion_outcome(
        self,
        uuid: str,
        exit_ctx: ExitContext,
        facts: CompletionFacts,
        decision: CompletionDecision,
        *,
        effective_result_path: str | None,
        cwd: str | None,
        usage: TokenUsage | None,
    ) -> bool:
        relaunch = apply_completion(
            self._completion_services(),
            uuid,
            exit_ctx,
            facts,
            decision,
            effective_result_path=effective_result_path,
            usage=usage,
        )
        if relaunch is not None:
            return self._follow_repair_relaunch(
                uuid,
                exit_ctx,
                facts,
                relaunch,
                effective_result_path=effective_result_path,
                cwd=cwd,
                usage=usage,
            )
        return False

    def _handle_completed_process(
        self,
        uuid: str,
        exit_ctx: ExitContext,
        cwd: str | None,
    ) -> bool:
        """Read facts, decide, and apply. Return True to continue the outer loop."""
        observe_exit(
            uuid,
            exit_ctx,
            quota_gate=self._quota_gate,
            session_store=self._session_store,
            cwd=cwd,
        )
        facts, effective_result_path = read_completion_facts(exit_ctx)
        facts = replace(
            facts,
            retry=exit_ctx.task.retry
            + read_counts(self._state_dir(), uuid).engine_retries,
        )
        # Shell failure output is written only on the plain non-zero exit path.
        adapter = get_output_adapter(exit_ctx.engine)
        exit_spec = ENGINE_SPECS.get(exit_ctx.engine or "")
        if (
            exit_ctx.returncode != 0
            and exit_spec is not None
            and exit_spec.input_mode is InputMode.ARGV
            and not facts.cancelled
            and not facts.timed_out
            and facts.engine_error is None
        ):
            task = exit_ctx.task
            if task.result_path is not None:
                failure_output = adapter.extract_result_text(
                    exit_ctx.stdout_data, exit_ctx.stderr_bytes
                ).decode("utf-8", errors="replace")
                failure_output = redact_text(failure_output).text
                if failure_output and not failure_output.endswith("\n"):
                    failure_output += "\n"
                failure_output += f"EXIT_CODE: {exit_ctx.returncode}\n"
                try:
                    Path(task.result_path).write_text(failure_output, encoding="utf-8")
                except OSError:
                    logger.warning(
                        "Failed to write failure result for shell task [%s]; "
                        "check queue directory permissions and free disk space",
                        uuid,
                        exc_info=True,
                    )

        decision = decide_completion(
            facts,
            max_retry=self._config.max_retry,
            task_timeout=self._config.task_timeout,
            can_redo=facts.rejected and self.redo.can_redo(uuid, exit_ctx.task),
        )
        usage = extract_completion_usage(exit_ctx)

        repair_relaunched = self._apply_completion_outcome(
            uuid,
            exit_ctx,
            facts,
            decision,
            effective_result_path=effective_result_path,
            cwd=cwd,
            usage=usage,
        )
        return repair_relaunched

    def check_completions(self) -> None:
        """Inspect running processes and process any that have finished."""
        self._orphans.reap()

        for uuid in list(self._running):
            rt = self._running[uuid]
            cwd = self._task_cwd(rt.task)
            now = time.monotonic()
            if not self._poll_running(uuid, rt, now):
                continue

            exit_ctx = self._collect_process_exit(uuid, rt, cwd)
            if exit_ctx is None:
                continue

            task = exit_ctx.task
            engine = exit_ctx.engine
            model = exit_ctx.model
            try:
                if self._handle_completed_process(uuid, exit_ctx, cwd):
                    continue
                self._cleanup_control_files(uuid)
            except AuditWriteError:
                logger.error(
                    "Audit write failed handling completion for task [%s]; "
                    "keeping the running file so the close is retried",
                    uuid,
                    exc_info=True,
                )
                raise
            except Exception as exc:
                error_message = str(exc)
                logger.exception(
                    "Unexpected error handling completion for task [%s]: %s", uuid, exc
                )
                usage = extract_completion_usage(exit_ctx)
                metrics = TaskMetrics(
                    uuid=uuid,
                    engine=engine,
                    model=model,
                    wall_time_sec=round(exit_ctx.finished_at - exit_ctx.started_at, 3),
                    token_count=usage.token_count if usage else None,
                    status="failure",
                    started_at=exit_ctx.started_at,
                    finished_at=exit_ctx.finished_at,
                    correlation_id=task.idempotency_key,
                    failure_class=FailureClass.UNKNOWN_FAILURE,
                    request_id=_task_request_id(task),
                    cost_usd=usage.cost_usd if usage else None,
                    cache_read_tokens=usage.cache_read_tokens if usage else None,
                    cache_creation_tokens=(
                        usage.cache_creation_tokens if usage else None
                    ),
                    input_tokens=usage.input_tokens if usage else None,
                    output_tokens=usage.output_tokens if usage else None,
                    num_turns=usage.num_turns if usage else None,
                    token_count_version=usage.token_count_version if usage else None,
                )
                state_mark_done_after(
                    self._config.exec_done_dir,
                    uuid,
                    DONE_UNKNOWN_FAILURE,
                    lambda: call_task_failure(
                        self._completion_services(),
                        uuid,
                        task,
                        -1,
                        error_message,
                        metrics,
                    ),
                )
                self._cleanup_control_files(uuid)

    def _state_dir(self) -> Path:
        return _runner_state_dir(self._config)

    def _running_path(self, uuid: str) -> Path:
        return _running_path(self._config, uuid)

    def _pid_path(self, uuid: str) -> Path:
        return _pid_path(self._config, uuid)

    def restore_waiting(
        self, tasks: dict[str, Task], known_done: set[str]
    ) -> list[str]:
        """Reload WAIT_QUOTA engine lists from disk after restart."""
        return self._quota_waiting.restore(tasks, known_done)

    def _cancel_path(self, uuid: str) -> Path:
        return self._state_dir() / "cancel" / uuid

    def _events_path(self, uuid: str) -> Path:
        return self._state_dir() / "events" / f"{uuid}.jsonl"

    def mark_interrupted_all(self) -> list[str]:
        """Add interrupted_at to running files for all currently running tasks.

        Called from signal handler; no exceptions are raised.
        Returns list of uuids that were successfully recorded.
        """
        recorded: list[str] = []
        now_iso = record_now()
        for uuid in list(self._running):
            path = self._running_path(uuid)
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                data["interrupted_at"] = now_iso
                atomic_write_text(path, json.dumps(data))
                recorded.append(uuid)
            except Exception:
                logger.warning(
                    "mark_interrupted_all: failed to update running file for [%s]; "
                    "check permissions on the running directory",
                    uuid,
                    exc_info=True,
                )
        return recorded

    def terminate_all(self) -> None:
        """Send SIGTERM to all running task process groups (drain deadline exceeded)."""
        for uuid, rt in list(self._running.items()):
            self._interrupting.add(uuid)
            if rt.term_sent_at is None:
                self._process_host_for(rt).terminate_tree(rt.proc)
                rt.term_sent_at = time.monotonic()

    def _write_running_file(
        self,
        uuid: str,
        proc: subprocess.Popen,
        task: Task,
        engine: str | None,
        *,
        node: str | None = None,
    ) -> None:
        raw_pid = getattr(proc, "pid", None)
        if not isinstance(raw_pid, int):
            return
        path = self._running_path(uuid)
        path.parent.mkdir(parents=True, exist_ok=True)
        pgid = raw_pid
        actual_pgid = self._process_host.group_id(raw_pid)
        if actual_pgid is not None and actual_pgid != raw_pid:
            logger.warning(
                "Task [%s] process group mismatch: pid=%s getpgid=%s; "
                "check that the task command does not change its process group",
                uuid,
                raw_pid,
                actual_pgid,
            )
        payload: dict = {
            "pid": raw_pid,
            "pgid": pgid,
            "engine": engine if isinstance(engine, str) else "",
            "started_at": record_now(),
            "has_resume": "resumed_session_id" in task.annotations,
        }
        if node is not None:
            payload["node"] = node
        atomic_write_text(path, json.dumps(payload))

    def _complete_orphan_from_exit(
        self, uuid: str, task: Task, started_at: float, returncode: int
    ) -> bool:
        """Close a task whose process ended while no runner watched it.

        Only shell tasks whose outcome does not depend on the lost stdout are
        closed; return False to keep the relaunch / orphan behavior.
        """
        engine = task.engine
        if engine is None:
            engine, model = parse_engine_model(task.command)
        else:
            model = task.model
        if engine in ENGINE_SPECS and engine != "shell":
            logger.info(
                "adopt_orphans: engine task %s keeps restart behavior "
                "(recorded exit code %d not used)",
                uuid,
                returncode,
            )
            return False
        if returncode == 0 and task.result_path is not None:
            if task.result_finalize == "stdout_only":
                return False
            try:
                existing = Path(task.result_path).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                return False
            if is_empty_result_text(existing):
                return False
        exit_path = _exit_path(self._config, uuid)
        try:
            finished_at = exit_path.stat().st_mtime
        except OSError:
            finished_at = time.time()
        node: str | None = None
        try:
            data = json.loads(self._running_path(uuid).read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("node"), str):
                node = data["node"]
        except (OSError, ValueError):
            pass
        if node is None:
            record_lines = read_local_records(local_records_path(self._state_dir(), uuid))
            if record_lines:
                forward_task_records(
                    record_lines,
                    uuid=uuid,
                    task=task,
                    node=records_node_name(None, self._nodes),
                    hooks=self._hooks,
                    audit_path=self._audit_path,
                    tz_name=self._config.timezone,
                )
        exit_ctx = ExitContext(
            was_cancelled=False,
            was_timeout=False,
            finished_at=finished_at,
            returncode=returncode,
            stderr_text="",
            stdout_data=b"",
            stderr_bytes=b"",
            task=task,
            engine=engine,
            model=model,
            started_at=started_at,
        )
        try:
            self._quota_gate.finish_run(task_uuid=uuid)
        except ValueError:
            logger.exception("Failed to update running registry for [%s]", uuid)
        if self._handle_completed_process(uuid, exit_ctx, self._task_cwd(task)):
            return True
        self._cleanup_control_files(uuid)
        remove_counts(self._state_dir(), uuid)
        return True

    def _write_pending_running_file(
        self,
        uuid: str,
        task: Task,
        engine: str | None,
        *,
        node: str | None = None,
    ) -> None:
        path = self._running_path(uuid)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict = {
            "engine": engine if isinstance(engine, str) else "",
            "started_at": record_now(),
            "has_resume": "resumed_session_id" in task.annotations,
        }
        if node is not None:
            payload["node"] = node
        atomic_write_text(path, json.dumps(payload))

    def _spawn_recorded(
        self,
        uuid: str,
        task: Task,
        command: str,
        engine: str | None,
        cwd: str | None,
        *,
        node: str | None = None,
        **spawn_kwargs,
    ) -> _RunningProcess:
        # Record the launch before the process exists; the process writes its
        # own pid to running/<uuid>.pid before running the command. A runner
        # killed in between leaves a file the restart can resolve. Residual
        # window: a wrapper stalled between fork and its pid claim for longer
        # than a whole restart plus relaunch could still start next to its
        # replacement.
        pid_path = _pid_path(self._config, uuid)
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to remove stale pid file %s; remove it by hand", pid_path, exc_info=True)
        for stale in (_exit_path(self._config, uuid), _exit_path(self._config, uuid).with_suffix(".exit.tmp")):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to remove stale exit file %s; remove it by hand", stale, exc_info=True)
        self._write_pending_running_file(uuid, task, engine, node=node)
        try:
            rt = self._spawn(
                uuid, task, command, engine, cwd, pid_file=pid_path, **spawn_kwargs
            )
        except BaseException:
            for path in (self._running_path(uuid), pid_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Failed to remove %s; remove it by hand", path, exc_info=True)
            raise
        self._write_running_file(uuid, rt.proc, task, engine, node=node)
        return rt

    def _remove_cancel_file(self, uuid: str) -> None:
        path = self._cancel_path(uuid)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to remove control file %s; remove it by hand", path, exc_info=True)

    def _defer_relaunch(self, uuid: str, *, reason: str) -> None:
        """Leave the task for the next runner instead of spawning it now."""
        queue_dir = self._state_dir()
        counts = read_counts(queue_dir, uuid)
        write_counts(
            queue_dir, uuid, replace(counts, rerun_pending=True, repair_turns=0)
        )
        self._cleanup_control_files(uuid)
        try:
            self._quota_gate.finish_run(task_uuid=uuid)
        except ValueError:
            logger.exception("Failed to update running registry for [%s]", uuid)
        logger.info(
            "Circuit breaker tripped; deferring %s of [%s] to the next runner",
            reason,
            uuid,
        )

    def _cleanup_control_files(self, uuid: str) -> None:
        for path in (
            self._running_path(uuid),
            _pid_path(self._config, uuid),
            _exit_path(self._config, uuid),
            _exit_path(self._config, uuid).with_suffix(".exit.tmp"),
            self._cancel_path(uuid),
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Failed to remove control file %s; remove it by hand", path, exc_info=True)

    def _queue_audit_path(self) -> Path:
        return Path(self._config.audit_path or self._state_dir() / "audit.jsonl")

    def _relaunch_running_task(
        self,
        uuid: str,
        task: Task,
        engine: str | None,
        command: str,
        cwd: str | None,
    ) -> bool:
        try:
            rt = self._spawn_recorded(uuid, task, command, engine, cwd)
            self._audit_node_assigned(uuid, task, rt)
            return True
        except OSError:
            logger.warning(
                "Failed to relaunch task [%s] for repair turn; rerun the task with ghdag dag recover",
                uuid,
                exc_info=True,
            )
            return False

    def _is_resume_fallback_target(self, task: Task, stderr_text: str) -> bool:
        if task.annotations.get("_resume_fallback_launched"):
            return False
        if "resumed_session_id" not in task.annotations:
            return False
        if "_command_without_resume" not in task.annotations:
            return False
        return bool(_RESUME_ERROR_RE.search(stderr_text))

    def release_finished_groups(
        self,
        tasks: Mapping[str, Task],
        done: Collection[str],
    ) -> list[str]:
        """Release node-group holds using loaded tasks plus in-flight work."""
        merged = dict(tasks)
        for rt in self._running.values():
            merged.setdefault(rt.task.uuid, rt.task)
        for at in self._adopted.values():
            merged.setdefault(at.task.uuid, at.task)
        return self.node_launch.release_finished(merged, done)

    def is_running(self, uuid: str) -> bool:
        """Return True if the given task uuid is currently running or adopted."""
        return uuid in self._running or uuid in self._adopted

    @property
    def running_count(self) -> int:
        """Number of currently running and adopted tasks."""
        return len(self._running) + len(self._adopted)

    def _join_reader_threads(self, rt: _RunningProcess) -> None:
        for name, th in [("stderr", rt.stderr_thread), ("stdout", rt.stdout_thread)]:
            if th is None:
                continue
            th.join(timeout=2.0)
            if th.is_alive():
                logger.warning(
                    "Task [%s] %s reader thread did not terminate within 2.0s; "
                    "the task output may be incomplete, check the task result",
                    rt.uuid,
                    name,
                )

    def adopt_orphans(self, tasks: dict[str, Task]) -> list[str]:
        """Read jobs/running/*.json and adopt or immediately close orphaned tasks."""
        return self._orphans.adopt(tasks)
