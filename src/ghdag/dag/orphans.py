"""Adopt or close tasks left in running/ after a runner restart."""

from __future__ import annotations

import json
import logging
import os
import signal
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from ghdag.core.models.metrics import FailureClass, TaskMetrics
from ghdag.core.vocabulary import DONE_CANCELLED, DONE_ORPHANED_ON_RESTART
from ghdag.dag._process_host import LocalProcessHost, SshProcessHost
from ghdag.dag._util import (
    _exit_path,
    _pid_path,
    _runner_state_dir,
    _running_path,
    _task_request_id,
)
from ghdag.dag.models import DagConfig, Task
from ghdag.io.atomic import atomic_temp_target
from ghdag.io.done import (
    TaskOutcome,
    done_failure_class,
    interpret_done,
    load_done_from_dir,
    read_done_content,
)
from ghdag.io.done import mark_done_after as state_mark_done_after
from ghdag.io.task_counts import read_counts, remove_counts, remove_stale_counts, write_counts
from ghdag.quota import QuotaGate

logger = logging.getLogger(__name__)

_MAX_INTERRUPTED_RERUNS = 1


@dataclass
class AdoptedTask:
    uuid: str
    task: Task
    pgid: int
    started_at: float
    node: str | None = None


class OrphanAdopter:
    def __init__(
        self,
        *,
        config: DagConfig,
        process_host: LocalProcessHost,
        node_hosts: Mapping[str, SshProcessHost],
        adopted: dict[str, AdoptedTask],
        quota_gate_holder: list[QuotaGate],
        report_failure: Callable[[str, Task, int, str, TaskMetrics], None],
        cleanup_control_files: Callable[[str], None],
        report_success: Callable[[str, Task, TaskMetrics], None] | None = None,
        report_cancelled: Callable[[str, Task], None] | None = None,
        complete_from_exit: Callable[[str, Task, float, int], bool] | None = None,
    ) -> None:
        self._config = config
        self._process_host = process_host
        self._node_hosts = node_hosts
        self._adopted = adopted
        self._quota_gate_holder = quota_gate_holder
        self._report_failure = report_failure
        self._cleanup_control_files = cleanup_control_files
        self._report_success = report_success or (lambda *_a: None)
        self._report_cancelled = report_cancelled or (lambda *_a: None)
        self._complete_from_exit = complete_from_exit

    @property
    def _quota_gate(self) -> QuotaGate:
        return self._quota_gate_holder[0]

    def reap(self) -> None:
        for uuid in list(self._adopted):
            at = self._adopted[uuid]
            if not self._process_host.group_exists(at.pgid):
                del self._adopted[uuid]
                raw_marker = read_done_content(Path(self._config.exec_done_dir), uuid)
                if raw_marker is not None:
                    self._close_already_done(uuid, at.task, at.started_at, raw_marker)
                elif self._close_from_exit_code(uuid, at.task, at.started_at, at.node):
                    pass
                elif at.task.annotations.get("_exclusive") == "true":
                    self._finish_orphan(uuid, at.task, at.started_at)
                else:
                    self._rerun_or_orphan(
                        uuid,
                        at.task,
                        at.started_at,
                        _running_path(self._config, uuid),
                    )

    def _remove_leftover_temps(self, running_dir: Path) -> None:
        """Remove ``.<uuid>.json.<random>.tmp`` files left by a runner killed during a write."""
        try:
            entries = list(running_dir.iterdir())
        except OSError:
            logger.warning(
                "adopt_orphans: cannot list %s for leftover temp files; remove them by hand",
                running_dir,
                exc_info=True,
            )
            return
        for entry in entries:
            target = atomic_temp_target(entry.name)
            if target is None or target.startswith(".") or Path(target).suffix != ".json":
                continue
            try:
                if not entry.is_file():
                    continue
                entry.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "adopt_orphans: cannot remove leftover temp file %s; remove it by hand",
                    entry,
                    exc_info=True,
                )
                continue
            logger.info("adopt_orphans: removed leftover temp file %s", entry)

    def adopt(self, tasks: Mapping[str, Task]) -> list[str]:
        queue_dir = _runner_state_dir(self._config)
        done_uuids = {u.lower() for u in load_done_from_dir(self._config.exec_done_dir)}
        keep = [uuid for uuid in tasks if uuid.lower() not in done_uuids]
        remove_stale_counts(queue_dir, keep)

        running_dir = queue_dir / "running"
        if not running_dir.is_dir():
            return []
        self._remove_leftover_temps(running_dir)
        adopted_uuids: list[str] = []
        for path in running_dir.glob("*.json"):
            uuid = path.stem
            if uuid not in tasks:
                logger.warning(
                    "adopt_orphans: unknown uuid %s in running file — skipping"
                    "; remove its running file if the task is no longer in exec.jsonl",
                    uuid
                )
                continue
            task = tasks[uuid]
            raw_marker = read_done_content(Path(self._config.exec_done_dir), uuid)
            pgid: int | None = None
            pending = False
            started_at: float = time.time()
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("running file is not a JSON object")
                if "pgid" not in data:
                    pending = True
                else:
                    raw_pgid = data.get("pgid")
                    if not isinstance(raw_pgid, int) or isinstance(raw_pgid, bool):
                        raise ValueError(f"pgid is not int: {raw_pgid!r}")
                    pgid = raw_pgid
                raw_started = data.get("started_at")
                if raw_started:
                    try:
                        started_at = datetime.fromisoformat(raw_started).timestamp()
                    except (ValueError, TypeError):
                        logger.info(
                            "adopt_orphans: invalid started_at %r for %s; using now",
                            raw_started,
                            uuid,
                        )
            except Exception:
                logger.warning(
                    "adopt_orphans: corrupt running file for %s — treating as dead"
                    "; check the task result and rerun it with ghdag dag recover if needed",
                    uuid
                )
                if raw_marker is not None:
                    self._close_already_done(uuid, task, started_at, raw_marker)
                else:
                    self._finish_orphan(uuid, task, started_at)
                continue
            if pending:
                pgid = self._pending_pgid(uuid)
            if raw_marker is not None:
                if pgid is not None and self._process_host.group_exists(pgid):
                    logger.info(
                        "adopt_orphans: task %s has a done marker but is still alive "
                        "(pgid=%s) — terminating",
                        uuid,
                        pgid,
                    )
                    self._terminate(uuid, pgid, data.get("node"))
                self._close_already_done(uuid, task, started_at, raw_marker)
                continue
            interrupted_at = data.get("interrupted_at") if isinstance(data, dict) else None
            raw_node = data.get("node") if isinstance(data, dict) else None
            node_name = raw_node if isinstance(raw_node, str) else None
            alive = pgid is not None and self._process_host.group_exists(pgid)
            live_pgid = pgid if alive else None
            if interrupted_at is not None and task.annotations.get("_exclusive") == "true":
                if live_pgid is not None:
                    self._adopted[uuid] = AdoptedTask(
                        uuid=uuid,
                        task=task,
                        pgid=live_pgid,
                        started_at=started_at,
                        node=node_name,
                    )
                    adopted_uuids.append(uuid)
                    logger.info(
                        "adopt_orphans: adopted live exclusive task %s (pgid=%s)",
                        uuid,
                        pgid,
                    )
                else:
                    self._finish_orphan(
                        uuid,
                        task,
                        started_at,
                        detail="exclusive task is not rerun after interruption",
                    )
                continue
            if interrupted_at is not None:
                if live_pgid is not None:
                    logger.info(
                        "adopt_orphans: interrupted task %s still alive (pgid=%s) — killing",
                        uuid,
                        pgid,
                    )
                    self._terminate(uuid, live_pgid, node_name)

                self._rerun_or_orphan(uuid, task, started_at, path)
            elif live_pgid is not None:
                self._adopted[uuid] = AdoptedTask(
                    uuid=uuid,
                    task=task,
                    pgid=live_pgid,
                    started_at=started_at,
                    node=node_name,
                )
                adopted_uuids.append(uuid)
                logger.info("adopt_orphans: adopted live task %s (pgid=%s)", uuid, pgid)
            elif self._close_from_exit_code(uuid, task, started_at, node_name):
                continue
            elif task.annotations.get("_exclusive") == "true":
                logger.info(
                    "adopt_orphans: task %s already dead (pgid=%s) — closing as orphan",
                    uuid,
                    pgid,
                )
                self._finish_orphan(uuid, task, started_at)
            else:
                self._rerun_or_orphan(uuid, task, started_at, path)
        return adopted_uuids

    def _recorded_exit_code(self, uuid: str, node: str | None) -> int | None:
        """Return the exit code recorded by the task wrapper, if usable."""
        try:
            text = _exit_path(self._config, uuid).read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            return None
        if not (1 <= len(text) <= 3 and text.isascii() and text.isdigit()):
            return None
        code = int(text)
        if code > 255:
            return None
        if code == 141:
            return None
        if code == 255 and node is not None:
            return None
        return code

    def _close_from_exit_code(
        self, uuid: str, task: Task, started_at: float, node: str | None,
    ) -> bool:
        if self._complete_from_exit is None:
            return False
        code = self._recorded_exit_code(uuid, node)
        if code is None:
            return False
        closed = self._complete_from_exit(uuid, task, started_at, code)
        if closed:
            logger.info(
                "adopt_orphans: task %s closed from recorded exit code %d", uuid, code,
            )
        return closed

    def _pending_pgid(self, uuid: str) -> int | None:
        """Resolve the process group of a launch recorded before the process started.

        Claims running/<uuid>.pid with "-" when the process never wrote its own
        pid; from then on its exclusive redirect fails and it exits without
        running the command. Returns None when the process never started.
        """
        pid_path = _pid_path(self._config, uuid)
        try:
            fd = os.open(pid_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            pass
        except OSError:
            logger.warning("adopt_orphans: cannot claim %s; check permissions on the running directory",
                pid_path, exc_info=True)
            return None
        else:
            try:
                os.write(fd, b"-")
            finally:
                os.close(fd)
            return None
        deadline = time.monotonic() + self._config.kill_grace
        while True:
            try:
                text = pid_path.read_text(encoding="utf-8").strip()
            except OSError:
                return None
            if text == "-":
                return None
            if text:
                try:
                    return int(text)
                except ValueError:
                    return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    def _terminate(self, uuid: str, pgid: int, node_name: object) -> None:
        if isinstance(node_name, str):
            remote_host = self._node_hosts.get(node_name)
            if remote_host is not None:
                remote_host.signal_remote(uuid, signal.SIGTERM)
            else:
                logger.warning(
                    "adopt_orphans: task %s ran on unknown node %s — "
                    "stopping local ssh only"
                    "; stop the remote process on that node by hand",
                    uuid,
                    node_name,
                )
        self._process_host.terminate_group(pgid)
        deadline = time.monotonic() + self._config.kill_grace
        while time.monotonic() < deadline and self._process_host.group_exists(pgid):
            time.sleep(0.05)
        if self._process_host.group_exists(pgid):
            self._process_host.kill_group(pgid)

    def _close_already_done(
        self, uuid: str, task: Task, started_at: float, raw_marker: str,
    ) -> None:
        """Write the terminal record for a task whose done marker already exists."""
        try:
            finished_at = (Path(self._config.exec_done_dir) / uuid).stat().st_mtime
        except OSError:
            finished_at = time.time()
        outcome = interpret_done(raw_marker)
        first = (raw_marker.strip().splitlines() or [""])[0].strip()
        success = outcome == TaskOutcome.SUCCESS
        cancelled = first == DONE_CANCELLED
        failure_class = (
            None
            if success or cancelled
            else done_failure_class(raw_marker) or FailureClass.UNKNOWN_FAILURE
        )
        metrics = TaskMetrics(
            uuid=uuid,
            engine=task.engine,
            model=task.model,
            wall_time_sec=round(max(0.0, finished_at - started_at), 3),
            token_count=None,
            status="success" if success else "failure",
            started_at=started_at,
            finished_at=finished_at,
            correlation_id=task.idempotency_key,
            failure_class=failure_class,
            request_id=_task_request_id(task),
            cost_usd=None,
            cache_read_tokens=None,
            cache_creation_tokens=None,
            session_id=None,
        )
        logger.info(
            "adopt_orphans: task %s has done marker %r but no terminal record — "
            "writing it now",
            uuid,
            first,
        )
        if success:
            self._report_success(uuid, task, metrics)
        elif cancelled:
            self._report_cancelled(uuid, task)
        else:
            self._report_failure(
                uuid,
                task,
                -1,
                f"terminal record derived on restart from done marker {first}",
                metrics,
            )
        self._cleanup_control_files(uuid)
        remove_counts(_runner_state_dir(self._config), uuid)
        try:
            self._quota_gate.finish_run(task_uuid=uuid)
        except ValueError:
            logger.exception("Failed to update running registry for [%s]", uuid)

    def _rerun_or_orphan(
        self,
        uuid: str,
        task: Task,
        started_at: float,
        running_path: Path,
    ) -> bool:
        queue_dir = _runner_state_dir(self._config)
        counts = read_counts(queue_dir, uuid)
        reruns = counts.interrupted_reruns
        if reruns < _MAX_INTERRUPTED_RERUNS:
            write_counts(
                queue_dir,
                uuid,
                replace(
                    counts,
                    interrupted_reruns=reruns + 1,
                    rerun_pending=True,
                ),
            )
            running_path.unlink(missing_ok=True)
            running_path.with_suffix(".pid").unlink(missing_ok=True)
            running_path.with_suffix(".exit").unlink(missing_ok=True)
            running_path.with_suffix(".exit.tmp").unlink(missing_ok=True)
            try:
                self._quota_gate.finish_run(task_uuid=uuid)
            except ValueError:
                logger.warning(
                    "adopt_orphans: quota finish_run failed for %s; repair quota-gate state or permissions",
                    uuid, exc_info=True,
                )
            logger.info(
                "adopt_orphans: interrupted task %s queued for rerun "
                "(interrupted_reruns=%d)",
                uuid,
                reruns,
            )
            return True
        logger.warning(
            "adopt_orphans: interrupted task %s reached rerun limit — orphaning"
            "; check the task and rerun it with ghdag dag recover",
            uuid,
        )
        self._finish_orphan(
            uuid,
            task,
            started_at,
            detail="interrupted rerun limit reached",
        )
        return False

    def _finish_orphan(
        self, uuid: str, task: Task, started_at: float, detail: str | None = None,
    ) -> None:
        finished_at = time.time()
        if task.result_path is not None:
            message = (
                f"ORPHANED_ON_RESTART: {detail}"
                if detail is not None
                else "ORPHANED_ON_RESTART: runner restarted while task was running; "
                "exit code and stdout are unavailable"
            )
            try:
                Path(task.result_path).write_text(message, encoding="utf-8")
            except OSError:
                logger.warning("Failed to write orphan result for [%s]"
                    "; check queue directory permissions and free disk space",
                    uuid, exc_info=True)
        metrics = TaskMetrics(
            uuid=uuid,
            engine=task.engine,
            model=task.model,
            wall_time_sec=round(finished_at - started_at, 3),
            token_count=None,
            status="failure",
            started_at=started_at,
            finished_at=finished_at,
            correlation_id=task.idempotency_key,
            failure_class=FailureClass.UNKNOWN_FAILURE,
            request_id=_task_request_id(task),
            cost_usd=None,
            cache_read_tokens=None,
            cache_creation_tokens=None,
        )
        state_mark_done_after(
            self._config.exec_done_dir,
            uuid,
            DONE_ORPHANED_ON_RESTART,
            lambda: self._report_failure(uuid, task, -1, "orphaned_on_restart", metrics),
        )
        self._cleanup_control_files(uuid)
        remove_counts(_runner_state_dir(self._config), uuid)
        try:
            self._quota_gate.finish_run(task_uuid=uuid)
        except ValueError:
            logger.exception("Failed to update running registry for orphan [%s]", uuid)
