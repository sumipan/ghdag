"""DagEngine — main loop, task launching, dependency resolution, append_task."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import IO

from ghdag.core.exceptions import ConfigError, RunnerLockedError
from ghdag.core.ports.contract import require_methods
from ghdag.core.vocabulary import (
    DONE_CANCELLED,
    DONE_DEP_FAILED,
    DONE_SKIPPED_BY_UPSTREAM,
)
from ghdag.io import exec_jsonl
from ghdag.io.atomic import atomic_write_text
from ghdag.io.audit import AuditContext, write_exec_line_skipped_audit
from ghdag.io.done import (
    load_done_from_dir,
    load_skipped_by_upstream_from_dir,
    load_succeeded_from_dir,
)
from ghdag.io.done import mark_done as state_mark_done
from ghdag.io.done import mark_done_after as state_mark_done_after
from ghdag.quota import QuotaGate
from ghdag.status import EXCLUSIVE_STATE_FILE, read_exclusive_gate

from ._util import _extract_tee_target, _runner_state_dir, skip_downstream_reason
from .circuit_breaker import CircuitBreakerPolicy
from .fanout_manager import FanOutManager
from .hooks import HOOKS_INCOMPLETE_HINT, DagHooks, DefaultHooks
from .models import DagConfig, Task
from .parser import validate_dependencies
from .task_launcher import TaskLauncher

logger = logging.getLogger(__name__)


class DagEngine:
    def __init__(self, config: DagConfig, hooks: DagHooks | None = None) -> None:
        if hooks is not None:
            require_methods(
                hooks,
                DagHooks,
                kind="hooks class",
                code="HOOKS_INCOMPLETE",
                hint=HOOKS_INCOMPLETE_HINT,
            )
        self._config = config
        if hooks is None:
            self._hooks: DagHooks = DefaultHooks()
        else:
            self._hooks = hooks
        self._tasks: dict[str, Task] = {}
        self._shutdown = False
        self._draining = False
        self._breaker_draining = False
        self._drain_deadline: float | None = None
        self._lock_fh: IO[str] | None = None
        self._adopt_done = False
        self._exclusive_state_written: str | None = None

        self._circuit_breaker = CircuitBreakerPolicy(
            failure_window_sec=config.failure_window_sec,
            max_consecutive_failures=config.max_consecutive_failures,
        )
        self._fanout_manager = FanOutManager(
            config, self._hooks, self._append_fanout_child, self._run_promote
        )
        quota_state_path = config.quota_state_path
        if quota_state_path is None:
            raise ConfigError(
                "DagConfig.quota_state_path must be set",
                code="DAG_QUOTA_STATE_PATH_MISSING",
                hint="Set quota_state_path on DagConfig",
            )
        self._launcher = TaskLauncher(
            config, self._hooks, self._circuit_breaker,
            self._fanout_manager, self._run_promote,
            quota_gate=QuotaGate(
                quota_state_path,
                audit_path=config.quota_audit_path,
                pause_ttl_seconds=config.quota_pause_ttl_seconds,
                limits=config.engine_limits or None,
            ),
        )
        self._quota_gate = self._launcher.quota_gate
        self._recorded_skips: set[tuple[str, str]] = set()
        self._skip_reasons: dict[str, str | None] = {}

    def run(self) -> None:
        """Main loop (blocking). Graceful shutdown on SIGINT/SIGTERM."""
        self._acquire_lock()
        self._install_signal_handlers()
        # A redo rewind cut short by a stop is finished before anything launches.
        self._launcher.redo.recover()
        self._launcher.redo.take_rewound()

        exec_jsonl_path = str(self._config.exec_jsonl_path)
        last_mtime = 0.0

        logger.info("DagEngine started — watching %s", exec_jsonl_path)

        while not self._shutdown:
            if self._draining:
                self._apply_pending_cancels()
                self._launcher.check_completions()
                if self._drain_only_exclusive_running():
                    break
                if self._drain_deadline is not None and time.monotonic() >= self._drain_deadline:
                    self._launcher.terminate_all()
                if self._launcher.running_count == 0:
                    break
                time.sleep(self._config.poll_interval)
                continue

            if self._breaker_draining:
                self._apply_pending_cancels()
                self._launcher.check_completions()
                if self._launcher.running_count == 0:
                    break
                time.sleep(self._config.poll_interval)
                continue

            mtime = self._exec_mtime()
            if mtime is None:
                time.sleep(self._config.poll_interval)
                continue

            if mtime != last_mtime:
                last_mtime = mtime
                text = exec_jsonl.read(Path(exec_jsonl_path))
                task_list, skipped = exec_jsonl.parse_with_skipped(text)
                audit_path = self._config.audit_path
                if audit_path is not None:
                    for s in skipped:
                        key = (s.code, s.text)
                        if key in self._recorded_skips:
                            continue
                        write_exec_line_skipped_audit(
                            audit_path,
                            file=exec_jsonl_path,
                            line=s.lineno,
                            code=s.code,
                            message=s.message,
                            head=s.text[:200],
                        )
                        self._recorded_skips.add(key)
                self._tasks = {t.uuid: t for t in task_list}
                logger.info("Loaded exec file (%d tasks)", len(self._tasks))
                if not self._adopt_done:
                    self._adopt_done = True
                    self._launcher.adopt_orphans(self._tasks)
                    known_done = load_done_from_dir(self._config.exec_done_dir)
                    self._fanout_manager.restore(self._tasks, known_done)
                    self._launcher.restore_waiting(self._tasks, known_done)

            self._apply_pending_cancels()
            self._launcher.check_completions()
            if self._launcher.redo.take_rewound():
                # A redo rewind removed done markers (and fan-out child lines):
                # reload exec.jsonl before deciding what to launch.
                last_mtime = 0.0
                continue
            try:
                self._quota_gate.refresh()
            except ValueError:
                logger.exception("Quota state is unreadable; skipping launches in this poll")
                time.sleep(self._config.poll_interval)
                continue

            if self._circuit_breaker.tripped:
                self._breaker_draining = True
                logger.info(
                    "Circuit breaker tripped; waiting for %d running task(s) before exit",
                    self._launcher.running_count,
                )
                continue

            known_done = load_done_from_dir(self._config.exec_done_dir)
            known_succeeded = load_succeeded_from_dir(self._config.exec_done_dir)
            known_skipped = load_skipped_by_upstream_from_dir(self._config.exec_done_dir)
            for cached in list(self._skip_reasons):
                if cached not in known_succeeded:
                    del self._skip_reasons[cached]

            # cleanup removes exec.jsonl lines before done markers; if the file
            # changed after we loaded the task list, reload before launching.
            if self._exec_mtime() != last_mtime:
                continue

            self._fanout_manager.check_completions(known_done, known_succeeded)

            invalid_tasks = validate_dependencies(
                list(self._tasks.values()), known_done
            )
            for inv_uuid, reason in invalid_tasks.items():
                if inv_uuid not in known_done and not self._launcher.is_running(inv_uuid):
                    state_mark_done_after(
                        self._config.exec_done_dir,
                        inv_uuid,
                        DONE_DEP_FAILED,
                        lambda: self._hooks.on_task_dep_failed(
                            inv_uuid, self._tasks[inv_uuid], reason
                        ),
                    )
                    known_done.add(inv_uuid)

            self._propagate_dep_failed(known_done, known_succeeded, known_skipped)
            self._propagate_skipped_by_upstream(known_done, known_succeeded, known_skipped)
            self._launcher.release_finished_groups(self._tasks, known_done)
            self._launcher.node_launch.update_startable(self._tasks, known_done)

            gate = self._exclusive_gate(known_done, known_succeeded)
            self._write_exclusive_state(gate)

            launched = 0
            for uuid, task in self._tasks.items():
                if (
                    uuid in known_done
                    or self._launcher.is_running(uuid)
                    or self._fanout_manager.is_pending(uuid)
                ):
                    continue
                deps = set(task.depends)
                dep_failed = None
                all_deps_done = True
                for dep in deps:
                    if dep not in known_done:
                        all_deps_done = False
                        break
                    if dep not in known_succeeded and dep not in known_skipped:
                        dep_failed = dep
                        break

                if dep_failed is not None:
                    state_mark_done_after(
                        self._config.exec_done_dir,
                        uuid,
                        DONE_DEP_FAILED,
                        lambda: self._hooks.on_task_dep_failed(uuid, task, dep_failed),
                    )
                    known_done.add(uuid)
                    continue

                if not all_deps_done:
                    continue

                if any(
                    dep in known_skipped or self._skip_reason(dep) is not None
                    for dep in deps
                ):
                    continue

                if gate is not None:
                    if uuid != gate:
                        continue
                    if (
                        self._launcher.running_count > 0
                        and not self._launcher.is_running(uuid)
                    ):
                        continue

                if (
                    self._config.max_concurrency is not None
                    and self._launcher.running_count >= self._config.max_concurrency
                ):
                    continue

                if self._config.serialize_mutating:
                    task_is_mutating = task.annotations.get("_mutates") == "true"
                    running_has_mutating = any(
                        rt.task.annotations.get("_mutates") == "true"
                        for rt in self._running.values()
                    )
                    if task_is_mutating and running_has_mutating:
                        continue

                if launched > 0:
                    time.sleep(self._config.launch_stagger)

                dep_tasks = [
                    self._tasks[d] for d in task.depends if d in self._tasks
                ]
                launched_ok = (
                    self._launcher.launch(uuid, task, deps=dep_tasks)
                    if dep_tasks
                    else self._launcher.launch(uuid, task)
                )
                if launched_ok:
                    launched += 1

            time.sleep(self._config.poll_interval)

        logger.info("DagEngine stopped")

    def append_task(self, line: str, audit_context: AuditContext | None = None) -> None:
        """Append a JSONL record to exec.jsonl with LOCK_EX + audit enqueue."""
        path = Path(self._config.exec_jsonl_path)
        record = json.loads(line if not line.endswith("\n") else line[:-1])
        audit_path = self._config.audit_path
        assert audit_path is not None
        exec_jsonl.append(
            path,
            [record],
            audit_context or AuditContext(source="dag"),
            audit_path=audit_path,
            done_dir=Path(self._config.exec_done_dir),
            quota_gate=self._quota_gate,
        )

    def _append_fanout_child(self, line: str, parent_uuid: str) -> None:
        """FanOutManager callback: build AuditContext and append child task."""
        self.append_task(
            line,
            AuditContext(source="fanout", correlation_id=parent_uuid),
        )

    def get_task(self, uuid: str) -> Task | None:
        """Return the loaded task for ``uuid`` (None before load or if unknown)."""
        return self._tasks.get(uuid)

    def mark_done(self, uuid: str, status: str | int) -> None:
        """Delegate to state.mark_done."""
        state_mark_done(self._config.exec_done_dir, uuid, status)

    @property
    def _running(self):
        return self._launcher._running

    # --- Internal ---

    def _apply_pending_cancels(self) -> None:
        """Detect jobs/cancel/<uuid> for running tasks and ask the launcher to cancel."""
        queue_dir = _runner_state_dir(self._config)
        cancel_dir = queue_dir / "cancel"
        if not cancel_dir.is_dir():
            return
        for uuid in list(self._launcher._running):
            if (cancel_dir / uuid).exists():
                self._launcher.request_cancel(uuid)
        gate = read_exclusive_gate(queue_dir)
        if gate is not None:
            gate_uuid, gate_state = gate
            if gate_state == "waiting" and (cancel_dir / gate_uuid).exists():
                task = self._tasks.get(gate_uuid)
                if task is not None and not self._launcher.is_running(gate_uuid):
                    state_mark_done_after(
                        self._config.exec_done_dir,
                        gate_uuid,
                        DONE_CANCELLED,
                        lambda: self._hooks.on_task_cancelled(gate_uuid, task),
                    )
                    (cancel_dir / gate_uuid).unlink(missing_ok=True)

    def _acquire_lock(self) -> None:
        """Prevent multiple DagEngine instances."""
        lock_fh = open(str(self._config.lock_file), "w")
        self._lock_fh = lock_fh
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            logger.error(
                "Another DagEngine is already running (lock: %s)", self._config.lock_file
            )
            lock_fh.close()
            self._lock_fh = None
            raise RunnerLockedError(
                f"queue lock is held by another runner: {self._config.lock_file}",
                hint="another ghdag run is using this queue; stop it or wait for it to exit",
            ) from exc

    def _install_signal_handlers(self) -> None:
        import threading

        if threading.current_thread() is not threading.main_thread():
            logger.debug("Skipping signal handler install (not main thread)")
            return

        def _handler(signum, frame):
            if self._draining:
                self._shutdown = True
                return
            self._launcher.mark_interrupted_all()
            self._draining = True
            # task_timeout is None: no drain; terminate right away (interrupt is recorded).
            self._drain_deadline = time.monotonic() + (self._config.task_timeout or 0)
            self._hooks.on_shutdown(signum)

        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)

    def _run_promote(self, result_path: str | None) -> None:
        if not result_path:
            return
        promote_target = self._hooks.check_promote_target(result_path)
        if not promote_target:
            return
        from ghdag.files.promote import md_promote
        try:
            md_promote(
                result_path,
                promote_target,
                repo_root=Path(self._config.exec_jsonl_path).parent,
            )
        except Exception:
            logger.warning(
                "Promote failed for %s → %s; fix target path or permissions",
                result_path,
                promote_target,
                exc_info=True,
            )

    def _exec_mtime(self) -> float | None:
        try:
            return os.path.getmtime(self._config.exec_jsonl_path)
        except FileNotFoundError:
            return None

    def _state_dir(self) -> Path:
        return _runner_state_dir(self._config)

    def _exclusive_gate(
        self,
        known_done: set[str],
        known_succeeded: set[str],
    ) -> str | None:
        for uuid, task in self._tasks.items():
            if task.annotations.get("_exclusive") != "true":
                continue
            if uuid in known_done:
                continue
            if self._fanout_manager.is_pending(uuid):
                continue
            if self._launcher.is_running(uuid):
                return uuid
            if all(dep in known_succeeded for dep in task.depends):
                return uuid
        return None

    def _write_exclusive_state(self, gate: str | None) -> None:
        path = self._state_dir() / EXCLUSIVE_STATE_FILE
        if gate is None:
            if path.exists():
                path.unlink(missing_ok=True)
            self._exclusive_state_written = None
            return
        state = "running" if self._launcher.is_running(gate) else "waiting"
        content = json.dumps({"uuid": gate, "state": state}, separators=(",", ":"))
        if content == self._exclusive_state_written and path.is_file():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, content)
        self._exclusive_state_written = content

    def _drain_only_exclusive_running(self) -> bool:
        if self._launcher.running_count == 0:
            return False
        uuids = list(self._launcher._running) + list(self._launcher._adopted)
        for uuid in uuids:
            task = self._tasks.get(uuid)
            if task is None or task.annotations.get("_exclusive") != "true":
                return False
        return True

    def _propagate_dep_failed(
        self,
        known_done: set[str],
        known_succeeded: set[str],
        known_skipped: set[str] | None = None,
    ) -> None:
        """Mark tasks whose dependencies have failed as DEP_FAILED."""
        skipped = known_skipped or set()
        changed = True
        while changed:
            changed = False
            for uuid, task in self._tasks.items():
                if uuid in known_done or self._launcher.is_running(uuid):
                    continue
                for dep in task.depends:
                    if dep in known_done and dep not in known_succeeded and dep not in skipped:
                        state_mark_done_after(
                            self._config.exec_done_dir,
                            uuid,
                            DONE_DEP_FAILED,
                            lambda: self._hooks.on_task_dep_failed(uuid, task, dep),
                        )
                        known_done.add(uuid)
                        changed = True
                        break

    def _skip_reason(self, uuid: str) -> str | None:
        """Return the skip_downstream reason of a task that finished with ``0``, cached per uuid."""
        if uuid in self._skip_reasons:
            return self._skip_reasons[uuid]
        task = self._tasks.get(uuid)
        if task is None:
            return None
        reason = skip_downstream_reason(
            task.result_path or _extract_tee_target(task.command)
        )
        self._skip_reasons[uuid] = reason
        return reason

    def _skip_origin(
        self,
        task: Task,
        known_succeeded: set[str],
        known_skipped: set[str],
        seen: set[str] | None = None,
    ) -> tuple[str, str] | None:
        """Find the signalling task (and its reason) that closes ``task`` by skip."""
        seen = set() if seen is None else seen
        for dep in task.depends:
            if dep in seen:
                continue
            seen.add(dep)
            if dep in known_skipped:
                dep_task = self._tasks.get(dep)
                if dep_task is None:
                    continue
                origin = self._skip_origin(dep_task, known_succeeded, known_skipped, seen)
                if origin is not None:
                    return origin
            elif dep in known_succeeded:
                reason = self._skip_reason(dep)
                if reason is not None:
                    return (dep, reason)
        return None

    def _propagate_skipped_by_upstream(
        self,
        known_done: set[str],
        known_succeeded: set[str],
        known_skipped: set[str],
    ) -> None:
        """Mark dependents of a skip_downstream signal as SKIPPED_BY_UPSTREAM."""
        changed = True
        while changed:
            changed = False
            for uuid, task in self._tasks.items():
                if (
                    uuid in known_done
                    or self._launcher.is_running(uuid)
                    or self._fanout_manager.is_pending(uuid)
                ):
                    continue
                if not task.depends:
                    continue
                if any(dep not in known_done for dep in task.depends):
                    continue
                if any(
                    dep not in known_succeeded and dep not in known_skipped
                    for dep in task.depends
                ):
                    continue
                origin = self._skip_origin(task, known_succeeded, known_skipped)
                if origin is None:
                    continue
                source_uuid, reason = origin
                state_mark_done_after(
                    self._config.exec_done_dir,
                    uuid,
                    DONE_SKIPPED_BY_UPSTREAM,
                    lambda: self._hooks.on_task_skipped_by_upstream(
                        uuid, task, source_uuid, reason
                    ),
                )
                known_done.add(uuid)
                known_skipped.add(uuid)
                changed = True
