"""ghdag.io._rotate — audit.jsonl size-based rotation."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ghdag.core.timefmt import FILE_STAMP_ROTATE, file_stamp

logger = logging.getLogger(__name__)

_MAX_AUDIT_BYTES = 64 * 1024 * 1024


_MAX_SAME_SECOND = 999


def _now() -> datetime:
    return datetime.now(ZoneInfo("UTC"))


def _rotated_path(audit_path: Path, ts: str) -> Path:
    """Return a rotated name that does not exist yet.

    ``audit.<ts>_NNN.jsonl`` sorts after ``audit.<ts>.jsonl`` and before the
    next second's name.
    """
    first = audit_path.with_name(f"audit.{ts}.jsonl")
    if not first.exists():
        return first
    for n in range(1, _MAX_SAME_SECOND + 1):
        cand = audit_path.with_name(f"audit.{ts}_{n:03d}.jsonl")
        if not cand.exists():
            return cand
    raise FileExistsError(f"no free rotated name for {ts}")


def _do_rotate(audit_path: Path) -> None:
    ts = file_stamp(_now(), FILE_STAMP_ROTATE)
    audit_path.rename(_rotated_path(audit_path, ts))


def _maybe_rotate(audit_path: Path) -> None:
    if not audit_path.exists():
        return
    try:
        if audit_path.stat().st_size > _MAX_AUDIT_BYTES:
            _do_rotate(audit_path)
    except OSError as e:
        logger.warning(
            "[audit] warning: rotation failed: %s; check the audit directory permissions and free disk space",
            e,
        )
