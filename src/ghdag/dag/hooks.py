"""DagHooks Protocol and DefaultHooks implementation."""

from __future__ import annotations

import logging

from ghdag.core.models.metrics import TaskMetrics
from ghdag.core.ports.dag_hooks import DagHooks

from .models import Task

logger = logging.getLogger(__name__)

__all__ = ["DagHooks", "DefaultHooks", "HOOKS_INCOMPLETE_HINT"]

HOOKS_INCOMPLETE_HINT = (
    "inherit ghdag.dag.AuditHooks (writes audit.jsonl) or "
    "ghdag.dag.hooks.DefaultHooks (logging only); override only the methods you need"
)


class DefaultHooks:
    """Default implementation of DagHooks — logging only."""

    def on_task_start(self, uuid: str, task: Task) -> None:
        logger.info("Task started: %s", uuid)

    def on_task_success(self, uuid: str, task: Task, metrics: TaskMetrics) -> None:
        logger.info("Task succeeded: %s", uuid)

    def on_task_failure(self, uuid: str, task: Task, returncode: int, stderr_text: str, metrics: TaskMetrics) -> None:
        logger.error("Task failed: %s (returncode=%d)", uuid, returncode)

    def on_task_rejected(self, uuid: str, task: Task, retry_depth: int, is_final: bool, metrics: TaskMetrics) -> None:
        logger.warning("Task rejected: %s (retry_depth=%d, is_final=%s); read the task result for the reason", uuid, retry_depth, is_final)

    def on_task_dep_failed(self, uuid: str, task: Task, failed_dep: str) -> None:
        logger.info("Task dep-failed: %s (failed_dep=%s)", uuid, failed_dep)

    def on_task_empty_result(self, uuid: str, task: Task, stderr_text: str, metrics: TaskMetrics) -> None:
        logger.error("Task empty result: %s", uuid)

    def on_task_cancelled(self, uuid: str, task: Task) -> None:
        logger.info("Task cancelled: %s", uuid)

    def on_task_skipped_by_upstream(self, uuid: str, task: Task, source_uuid: str, reason: str) -> None:
        logger.info("Task skipped by upstream: %s (source=%s)", uuid, source_uuid)

    def on_task_progress(self, uuid: str, event: dict) -> None:
        """stream-json progress event (per line). No-op by default."""
        return None

    def on_task_records(self, uuid: str, task: Task, node: str, records: list[dict]) -> None:
        """Receive the valid records a task wrote; the default does nothing."""
        return None

    def on_shutdown(self, signum: int) -> None:
        logger.info("Shutdown signal received: %d", signum)

    def check_promote_target(self, result_path: str) -> "str | None":
        """Return the target path to promote result_path to, or None to skip.

        Opt-in: only returns a non-None value when a hook subclass overrides this.
        Callers must never auto-promote without an explicit non-None return value.
        """
        return None

    def set_engine(self, engine: object) -> None:
        """Receive the DagEngine before it runs; the default does nothing."""
        return None
