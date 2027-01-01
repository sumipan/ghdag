"""Per-task repair and interrupted-rerun counters in ``task-counts/<uuid>.json``."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from ghdag.io.atomic import atomic_write_text

logger = logging.getLogger(__name__)

STATE_DIRNAME = "task-counts"
_SUFFIX = ".json"
_VERSION = 1

__all__ = [
    "TaskCounts",
    "read_counts",
    "write_counts",
    "remove_counts",
    "remove_stale_counts",
]


@dataclass(frozen=True)
class TaskCounts:
    repair_turns: int = 0
    interrupted_reruns: int = 0
    rerun_pending: bool = False
    engine_retries: int = 0


def _counts_dir(queue_dir: Path) -> Path:
    return queue_dir / STATE_DIRNAME


def _counts_path(queue_dir: Path, uuid: str) -> Path:
    return _counts_dir(queue_dir) / f"{uuid}{_SUFFIX}"


def _is_default(counts: TaskCounts) -> bool:
    return (
        counts.repair_turns == 0
        and counts.interrupted_reruns == 0
        and not counts.rerun_pending
        and counts.engine_retries == 0
    )


def _parse_counts(data: object) -> TaskCounts | None:
    if not isinstance(data, dict):
        return None
    version = data.get("version")
    if version != _VERSION:
        return None
    repair = data.get("repair_turns", 0)
    interrupted = data.get("interrupted_reruns", 0)
    pending = data.get("rerun_pending", False)
    engine_retries = data.get("engine_retries", 0)
    if not isinstance(engine_retries, int) or isinstance(engine_retries, bool):
        return None
    if not isinstance(repair, int) or isinstance(repair, bool):
        return None
    if not isinstance(interrupted, int) or isinstance(interrupted, bool):
        return None
    if not isinstance(pending, bool):
        return None
    return TaskCounts(
        repair_turns=repair,
        interrupted_reruns=interrupted,
        rerun_pending=pending,
        engine_retries=engine_retries,
    )


def read_counts(queue_dir: Path, uuid: str) -> TaskCounts:
    path = _counts_path(queue_dir, uuid)
    if not path.is_file():
        return TaskCounts()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Unreadable task counts for %s: %s; repair or remove the counts file of that task", uuid, exc)
        return TaskCounts()
    parsed = _parse_counts(data)
    if parsed is None:
        logger.warning("Ignoring task counts with unsupported schema for %s; remove the counts file of that task", uuid)
        return TaskCounts()
    return parsed


def write_counts(queue_dir: Path, uuid: str, counts: TaskCounts) -> None:
    path = _counts_path(queue_dir, uuid)
    if _is_default(counts):
        path.unlink(missing_ok=True)
        return
    state_dir = _counts_dir(queue_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": _VERSION,
        "repair_turns": counts.repair_turns,
        "interrupted_reruns": counts.interrupted_reruns,
        "rerun_pending": counts.rerun_pending,
    }
    if counts.engine_retries != 0:
        payload["engine_retries"] = counts.engine_retries
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_text(path, body)


def remove_counts(queue_dir: Path, uuid: str) -> None:
    _counts_path(queue_dir, uuid).unlink(missing_ok=True)


def _count_files(queue_dir: Path) -> list[Path]:
    state_dir = _counts_dir(queue_dir)
    if not state_dir.is_dir():
        return []
    return sorted(
        p
        for p in state_dir.iterdir()
        if p.is_file() and p.suffix == _SUFFIX and not p.name.startswith(".")
    )


def remove_stale_counts(queue_dir: Path, keep: Collection[str]) -> list[str]:
    """Remove count files whose uuid is not in ``keep``. Returns removed uuids."""
    keep_lower = {u.lower() for u in keep}
    removed: list[str] = []
    for path in _count_files(queue_dir):
        if path.stem.lower() in keep_lower:
            continue
        path.unlink(missing_ok=True)
        removed.append(path.stem)
    return removed
