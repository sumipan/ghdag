"""Write the cancel marker that asks the runner to cancel a task."""

from __future__ import annotations

import os
from pathlib import Path

from ghdag.core.exceptions import GhdagError
from ghdag.status import read_exclusive_gate

__all__ = ["request_cancel"]


def request_cancel(
    queue_dir: str | os.PathLike[str],
    uuid: str,
    *,
    require_running: bool = False,
) -> Path:
    """Write the empty queue_dir/cancel/<uuid> marker and return its path.

    With ``require_running=True`` the task must have ``running/<uuid>.json`` or be
    the waiting exclusive gate, otherwise ``GhdagError`` (``TASK_NOT_RUNNING``) is
    raised and nothing is written. The process is never signalled here; the runner
    reads the marker.
    """
    queue_dir = Path(queue_dir)
    if require_running:
        running_path = queue_dir / "running" / f"{uuid}.json"
        if not running_path.is_file() and read_exclusive_gate(queue_dir) != (
            uuid,
            "waiting",
        ):
            raise GhdagError(
                f"not running: {uuid}",
                code="TASK_NOT_RUNNING",
                hint="list running tasks with: ghdag status --running",
            )
    cancel_dir = queue_dir / "cancel"
    cancel_dir.mkdir(parents=True, exist_ok=True)
    cancel_path = cancel_dir / uuid
    cancel_path.write_text("", encoding="utf-8")
    return cancel_path
