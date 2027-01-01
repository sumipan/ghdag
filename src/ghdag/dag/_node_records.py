"""Task record forwarding from node and local runs to controller hooks."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from pathlib import Path

from ghdag.io.audit import append_audit_record, now_ts

from ._nodes import NodeSpec
from .hooks import DagHooks
from .models import Task

logger = logging.getLogger(__name__)


def local_records_path(state_dir: Path, uuid: str) -> Path:
    """Path where a local task appends JSONL records for *uuid*."""
    return state_dir / "task-records" / f"{uuid}.jsonl"


def read_local_records(path: Path) -> list[bytes]:
    """Read non-empty lines from *path* and remove the file when present."""
    if not path.is_file():
        return []
    try:
        data = path.read_bytes()
    except OSError:
        logger.warning(
            "Failed to read local task records at %s; check read permissions on the file", path, exc_info=True
        )
        return []
    try:
        path.unlink()
    except OSError:
        logger.warning(
            "Failed to remove local task records at %s; remove it by hand so its records are not read again",
            path,
            exc_info=True,
        )
    return [line for line in data.splitlines() if line.strip()]


def records_node_name(rt_node: str | None, nodes: Sequence[NodeSpec]) -> str:
    """Resolve the ``node`` field for forwarded task records."""
    if rt_node:
        return rt_node
    for spec in nodes:
        if spec.local:
            return spec.name
    return "local"


def forward_task_records(
    lines: Sequence[bytes],
    *,
    uuid: str,
    task: Task,
    node: str,
    hooks: DagHooks,
    audit_path: Path | None,
    tz_name: str | None = None,
) -> int:
    """Validate *lines*, attach *node*, and call ``on_task_records`` when present."""
    valid: list[dict] = []
    invalid_count = 0
    for raw in lines:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            invalid_count += 1
            continue
        if not isinstance(parsed, dict):
            invalid_count += 1
            continue
        record = dict(parsed)
        if "node" not in record:
            record["node"] = node
        valid.append(record)

    if invalid_count and audit_path is not None:
        try:
            append_audit_record(
                audit_path,
                {
                    "schema_version": 3,
                    "event_type": "node_records_invalid",
                    "timestamp": now_ts(tz_name),
                    "uuid": uuid,
                    "status": "running",
                    "count": invalid_count,
                    "node": node,
                    "task_uuid": uuid,
                },
            )
        except Exception:
            logger.exception(
                "Failed to write node_records_invalid audit for task [%s]",
                uuid,
            )

    if not valid:
        return 0

    callback = getattr(hooks, "on_task_records", None)
    if not callable(callback):
        return len(valid)

    try:
        callback(uuid, task, node, valid)
    except Exception as exc:
        logger.exception(
            "on_task_records hook failed for task [%s]: %s",
            uuid,
            exc,
        )
    return len(valid)
