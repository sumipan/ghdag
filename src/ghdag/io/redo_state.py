"""ghdag.io.redo_state — redo state files, attempt numbers and protected uuids.

A check step whose exec.jsonl record carries ``annotations.redo`` may run the
steps listed in ``annotations.redo.steps`` again. Each such check step owns one
state file ``<jobs>/redo/<check uuid>.json`` holding ``{"attempts": {uuid: n}}``.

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


def _load_attempts(path: Path) -> dict[str, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    attempts = data.get("attempts") if isinstance(data, dict) else None
    if not isinstance(attempts, dict):
        return {}
    return {
        str(uuid).lower(): n
        for uuid, n in attempts.items()
        if isinstance(n, int) and not isinstance(n, bool)
    }


def read_state(state_dir: Path, check_uuid: str) -> dict[str, int]:
    """Return ``{step uuid: attempt number}`` for a check step ({} when absent)."""
    return _load_attempts(state_path(state_dir, check_uuid))


def write_state(state_dir: Path, check_uuid: str, attempts: dict[str, int]) -> Path:
    """Atomically write the state file of a check step and return its path."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_path(state_dir, check_uuid)
    payload = json.dumps(
        {"attempts": {uuid.lower(): n for uuid, n in attempts.items()}},
        sort_keys=True,
    )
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
    return sorted(
        p
        for p in state_dir.iterdir()
        if p.is_file() and p.suffix == _SUFFIX and not p.name.startswith(".")
    )


def attempt_number(state_dir: Path, uuid: str, retry: int) -> int:
    """Return the attempt number of ``uuid``.

    The largest count recorded for ``uuid`` across all state files wins; when no
    state file mentions it, the attempt is ``retry + 1``.
    """
    key = uuid.lower()
    counts = [
        attempts[key] for p in _state_files(state_dir) if key in (attempts := _load_attempts(p))
    ]
    return max(counts) if counts else retry + 1


def redo_steps(record: dict) -> list[str]:
    """Return the lower-cased uuids in ``annotations.redo.steps`` of an exec record."""
    annotations = record.get("annotations")
    if not isinstance(annotations, dict):
        return []
    redo = annotations.get("redo")
    if not isinstance(redo, dict):
        return []
    steps = redo.get("steps")
    if not isinstance(steps, list):
        return []
    return [s.lower() for s in steps if isinstance(s, str) and s]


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
        protected.update(redo_steps(record))
    return protected


def remove_stale_states(
    state_dir: Path, live_uuids: set[str], dry_run: bool = False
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
            print(f"[dry] remove redo state: {path.name}")
        else:
            path.unlink(missing_ok=True)
        removed.append(path)
    return removed
