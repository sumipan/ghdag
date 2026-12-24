"""ghdag.io.redo_state — redo state files, attempt numbers and protected uuids.

A check step whose exec.jsonl record carries ``annotations.redo``
(``{"max": int, "range": [uuid, ...]}``) may run the steps in its range again.
Each such check step owns one state file ``<jobs>/redo/<check uuid>.json``::

    {"check": uuid, "used": int, "reason_path": str, "rewinding": bool,
     "steps": {uuid: {"attempt": int, "previous_result": str,
                      "launch_pending": bool}}}

The writer (the runner) owns ``check``/``used``/``reason_path``/``rewinding``
and ``steps.<uuid>.launch_pending`` (true from a rewind until the step's next
launch takes the redo inputs; missing means already taken);
this module reads ``steps.<uuid>.attempt`` for the attempt number.

This module is the single owner of:

- reading/writing state files,
- the attempt number of a step,
- which uuids ``ghdag cleanup`` must leave alone (the redo range of check
  steps that have no done marker yet).
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path

STATE_DIRNAME = "redo"
_SUFFIX = ".json"


def state_dir(queue_dir: Path) -> Path:
    """Return the directory holding redo state files for ``queue_dir``."""
    return queue_dir / STATE_DIRNAME


def state_path(state_dir: Path, check_uuid: str) -> Path:
    return state_dir / f"{check_uuid.lower()}{_SUFFIX}"


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _step_attempt(state: dict, uuid: str) -> int | None:
    steps = state.get("steps")
    if not isinstance(steps, dict):
        return None
    for key, entry in steps.items():
        if str(key).lower() != uuid or not isinstance(entry, dict):
            continue
        n = entry.get("attempt")
        if isinstance(n, int) and not isinstance(n, bool):
            return n
    return None


def read_state(state_dir: Path, check_uuid: str) -> dict:
    """Return the state of a check step ({} when absent or unreadable)."""
    return _load_state(state_path(state_dir, check_uuid))


def write_state(state_dir: Path, check_uuid: str, state: dict) -> Path:
    """Atomically write the state file of a check step and return its path."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_path(state_dir, check_uuid)
    payload = json.dumps(state, sort_keys=True, ensure_ascii=False)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def _state_files(state_dir: Path) -> list[Path]:
    if not state_dir.is_dir():
        return []
    return sorted(p for p in state_dir.iterdir() if p.is_file() and p.suffix == _SUFFIX and not p.name.startswith("."))


def attempt_number(state_dir: Path, uuid: str, retry: int) -> int:
    """Return the attempt number of ``uuid``.

    The largest ``steps.<uuid>.attempt`` across all state files wins (with
    nested ranges the same uuid appears in several files and the largest is the
    latest); when no state file mentions it, the attempt is ``retry + 1``.
    """
    key = uuid.lower()
    counts = [n for p in _state_files(state_dir) if (n := _step_attempt(_load_state(p), key)) is not None]
    return max(counts) if counts else retry + 1


def range_uuids(record: dict) -> list[str]:
    """Return the lower-cased uuids in ``annotations.redo.range`` of an exec record."""
    annotations = record.get("annotations")
    if not isinstance(annotations, dict):
        return []
    redo = annotations.get("redo")
    if not isinstance(redo, dict):
        return []
    uuids = redo.get("range")
    if not isinstance(uuids, list):
        return []
    return [u.lower() for u in uuids if isinstance(u, str) and u]


def protected_uuids(exec_lines: Iterable[str], done_uuids: set[str]) -> set[str]:
    """Return uuids ``ghdag cleanup`` must not touch.

    These are the redo-range steps of every check step (exec.jsonl line with
    ``annotations.redo``) that has no done marker yet. Unparsable lines are
    ignored. ``done_uuids`` must be lower-cased.
    """
    protected: set[str] = set()
    for line in exec_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        check_uuid = record.get("uuid")
        if not isinstance(check_uuid, str) or check_uuid.lower() in done_uuids:
            continue
        protected.update(range_uuids(record))
    return protected


def remove_stale_states(
    state_dir: Path,
    live_uuids: set[str],
    dry_run: bool = False,
    *,
    actions: list[str] | None = None,
) -> list[Path]:
    """Remove state files whose check step has no exec.jsonl line.

    ``live_uuids`` are the (lower-cased) uuids still present in exec.jsonl.
    Returns the paths removed (or that would be removed under ``dry_run``).
    """
    removed: list[Path] = []
    for path in _state_files(state_dir):
        if path.stem.lower() in live_uuids:
            continue
        if dry_run:
            if actions is not None:
                actions.append(f"[dry] remove redo state: {path.name}")
        else:
            path.unlink(missing_ok=True)
        removed.append(path)
    return removed
