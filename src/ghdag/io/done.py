"""ghdag.io.done — unified done-marker I/O."""

from __future__ import annotations

import enum
import json
import logging
import os
from pathlib import Path
from typing import Callable, Optional

from ghdag.core.models.metrics import FailureClass
from ghdag.core.vocabulary import (
    DONE_CANCELLED,
    DONE_DEP_FAILED,
    DONE_EMPTY_RESULT,
    DONE_ENGINE_ENV_ERROR,
    DONE_ENGINE_ERROR,
    DONE_ENGINE_ERROR_FINAL,
    DONE_FANOUT_CHILD_FAILED,
    DONE_FANOUT_PARSE_FAILED,
    DONE_INTERACTIVE_PROMPT,
    DONE_ORPHAN_ARCHIVED,
    DONE_ORPHANED_ON_RESTART,
    DONE_PIPELINE_FAILED_PREFIX,
    DONE_REJECTED,
    DONE_REJECTED_FINAL,
    DONE_SKIPPED_BY_UPSTREAM,
    DONE_SKIPPED_MISSING_INPUT,
    DONE_SUCCESS,
    DONE_TIMEOUT,
    DONE_UNKNOWN_FAILURE,
)
from ghdag.io.atomic import file_lock

logger = logging.getLogger(__name__)

__all__ = [
    "TaskOutcome",
    "dep_succeeded",
    "done_failure_class",
    "interpret_done",
    "is_done",
    "load_done_from_dir",
    "load_skipped_by_upstream_from_dir",
    "load_succeeded_from_dir",
    "mark_done",
    "mark_done_after",
    "read_done_content",
]

class TaskOutcome(enum.StrEnum):
    """Coarse outcome of a finished task, derived from its done marker."""

    SUCCESS = "success"
    REJECTED = "rejected"
    EMPTY_RESULT = "empty_result"
    ENGINE_ERROR = "engine_error"
    FAILED_EXIT = "failed_exit"
    OTHER = "other"


_MARKER_FAILURE_CLASS: dict[str, FailureClass] = {
    DONE_REJECTED: FailureClass.REJECTED,
    DONE_REJECTED_FINAL: FailureClass.REJECTED,
    DONE_ENGINE_ERROR: FailureClass.ENGINE_ERROR,
    DONE_ENGINE_ERROR_FINAL: FailureClass.ENGINE_ERROR,
    DONE_ENGINE_ENV_ERROR: FailureClass.ENGINE_ENVIRONMENT_ERROR,
    DONE_INTERACTIVE_PROMPT: FailureClass.INTERACTIVE_PROMPT,
    DONE_TIMEOUT: FailureClass.TIMEOUT,
    DONE_EMPTY_RESULT: FailureClass.EMPTY_RESULT,
    DONE_FANOUT_CHILD_FAILED: FailureClass.FANOUT_CHILD_FAILED,
    DONE_FANOUT_PARSE_FAILED: FailureClass.FANOUT_PARSE_FAILED,
    DONE_DEP_FAILED: FailureClass.DEP_FAILED,
    DONE_UNKNOWN_FAILURE: FailureClass.UNKNOWN_FAILURE,
}

_STATE_MARKERS_WITHOUT_FAILURE_CLASS = frozenset(
    {
        DONE_CANCELLED,
        DONE_SKIPPED_MISSING_INPUT,
        DONE_SKIPPED_BY_UPSTREAM,
        DONE_ORPHAN_ARCHIVED,
        DONE_ORPHANED_ON_RESTART,
    }
)


def is_done(exec_done_dir: str | Path, uuid: str) -> bool:
    """Return True if the task has a completion marker."""
    return os.path.exists(os.path.join(str(exec_done_dir), uuid))


def _format_done_body(status: str | int) -> str:
    """Serialize a done-marker body (success → ``0``, other statuses unchanged)."""
    if status == 0 or str(status) == DONE_SUCCESS:
        return DONE_SUCCESS
    return str(status)


def mark_done(exec_done_dir: str | Path, uuid: str, status: str | int) -> None:
    """Write a completion marker for the given task."""
    d = str(exec_done_dir)
    os.makedirs(d, exist_ok=True)
    body = _format_done_body(status)
    marker_path = os.path.join(d, uuid)
    with file_lock(marker_path):
        with open(marker_path, "w", encoding="utf-8") as f:
            f.write(body)


def mark_done_after(
    exec_done_dir: str | Path,
    uuid: str,
    status: str | int,
    record: Callable[[], None],
) -> None:
    """Run ``record`` (the terminal audit record), then write the done marker.

    If ``record`` raises ``AuditWriteError``, no marker is written, so the task
    stays open and the close is retried instead of leaving a closed task without
    a record. Any other exception still writes the marker, then propagates.
    """
    from ghdag.io.audit import AuditWriteError

    try:
        record()
    except AuditWriteError:
        raise
    except Exception:
        mark_done(exec_done_dir, uuid, status)
        raise
    mark_done(exec_done_dir, uuid, status)


def load_done_from_dir(exec_done_dir: str | Path) -> set[str]:
    """Return all completed UUIDs (regardless of success/failure)."""
    d = str(exec_done_dir)
    if not os.path.isdir(d):
        return set()
    return set(os.listdir(d))


def load_succeeded_from_dir(exec_done_dir: str | Path) -> set[str]:
    """Return UUIDs whose done marker interprets as success."""
    d = str(exec_done_dir)
    if not os.path.isdir(d):
        return set()
    succeeded = set()
    for uuid in os.listdir(d):
        marker = os.path.join(d, uuid)
        try:
            content = open(marker).read().strip()
            if interpret_done(content) == TaskOutcome.SUCCESS:
                succeeded.add(uuid)
        except OSError as exc:
            logger.warning(
                "load_succeeded_from_dir: cannot read done marker %s: %s; repair or remove the marker",
                marker, exc,
            )
    return succeeded


def load_skipped_by_upstream_from_dir(exec_done_dir: str | Path) -> set[str]:
    """Return UUIDs whose done marker is ``SKIPPED_BY_UPSTREAM``."""
    d = str(exec_done_dir)
    if not os.path.isdir(d):
        return set()
    skipped = set()
    for uuid in os.listdir(d):
        try:
            content = open(os.path.join(d, uuid)).read().strip()
        except OSError:
            continue
        lines = content.splitlines()
        if lines and lines[0].strip() == DONE_SKIPPED_BY_UPSTREAM:
            skipped.add(uuid)
    return skipped


def interpret_done(raw: Optional[str]) -> TaskOutcome | None:
    """Interpret a done-marker body as a coarse :class:`TaskOutcome`."""
    if raw is None:
        return None
    first = raw.strip().splitlines()
    c = first[0].strip() if first else ""
    if c == "":
        return TaskOutcome.OTHER
    if c == DONE_SUCCESS:
        return TaskOutcome.SUCCESS
    if c.startswith("{"):
        try:
            obj = json.loads(c)
        except json.JSONDecodeError:
            pass  # not JSON: fall through to the plain-marker checks, which return TaskOutcome.OTHER
        else:
            if isinstance(obj, dict) and obj.get("status") == "ok":
                exit_code = obj.get("exit_code", obj.get("exitCode"))
                if exit_code in (0, None):
                    return TaskOutcome.SUCCESS
            return TaskOutcome.OTHER
    if c in (DONE_REJECTED, DONE_REJECTED_FINAL):
        return TaskOutcome.REJECTED
    if c == DONE_EMPTY_RESULT:
        return TaskOutcome.EMPTY_RESULT
    if c in (DONE_ENGINE_ERROR, DONE_ENGINE_ERROR_FINAL, DONE_ENGINE_ENV_ERROR):
        return TaskOutcome.ENGINE_ERROR
    try:
        n = int(c)
        return TaskOutcome.SUCCESS if n == 0 else TaskOutcome.FAILED_EXIT
    except ValueError:
        return TaskOutcome.OTHER


def read_done_content(exec_done_dir: Path, uuid: str) -> Optional[str]:
    """Read the contents of jobs/done/<uuid>. None if it does not exist."""
    p = Path(exec_done_dir) / uuid
    if not p.is_file():
        return None
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


def done_failure_class(raw: str | None) -> FailureClass | None:
    """Map a done-marker body to :class:`FailureClass`, if applicable."""
    if raw is None:
        return None
    lines = raw.strip().splitlines()
    first = lines[0].strip() if lines else ""
    if first == "":
        return FailureClass.UNKNOWN_FAILURE
    if first == DONE_SUCCESS:
        return None
    if first.startswith("{"):
        try:
            obj = json.loads(first)
        except json.JSONDecodeError:
            return FailureClass.UNKNOWN_FAILURE
        if isinstance(obj, dict) and obj.get("status") == "ok":
            exit_code = obj.get("exit_code", obj.get("exitCode"))
            if exit_code in (0, None):
                return None
        return FailureClass.UNKNOWN_FAILURE
    if first in _STATE_MARKERS_WITHOUT_FAILURE_CLASS:
        return None
    if first.startswith(DONE_PIPELINE_FAILED_PREFIX):
        return FailureClass.PIPELINE_FAILED
    marker = _MARKER_FAILURE_CLASS.get(first)
    if marker is not None:
        return marker
    try:
        exit_code = int(first)
    except ValueError:
        return FailureClass.UNKNOWN_FAILURE
    if exit_code == 0:
        return None
    return FailureClass.PROCESS_ERROR


def dep_succeeded(exec_done_dir: Path, dep_uuid: str) -> bool:
    """Whether the dependency task has completed successfully.

    Equivalent to the success check in ``interpret_done`` (self-contained in the io layer).
    """
    return interpret_done(read_done_content(exec_done_dir, dep_uuid)) == TaskOutcome.SUCCESS
