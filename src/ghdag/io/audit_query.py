"""ghdag.io.audit_query — audit.jsonl read-only API."""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

__all__ = [
    "RateLimitSnapshot",
    "detect_correlation_bursts",
    "get_correlation_top_n",
    "read_audit_records",
    "read_latest_rate_limit",
    "read_task_exit_events",
]


@dataclass(frozen=True)
class RateLimitSnapshot:
    """One ``github_rate_limit`` audit record.

    ``used`` and ``correlation_id`` are ``None`` when the record does not have
    them. A record without integer ``remaining``, ``limit`` or ``reset``, or
    without a readable ISO 8601 ``timestamp``, is skipped and never becomes a
    snapshot.
    """

    remaining: int
    limit: int
    reset: int
    used: int | None
    observed_at: datetime
    correlation_id: str | None


def _list_audit_files(audit_path: Path) -> list[Path]:
    """Return rotated files (name order == chronological order) + current."""
    directory = audit_path.parent
    rotated = sorted(directory.glob("audit.*.jsonl"))
    result = list(rotated)
    if audit_path.exists():
        result.append(audit_path)
    return result


def read_audit_records(
    audit_path: Path,
    *,
    event_type: str | None = None,
) -> list[dict]:
    """Return JSON-object audit lines in chronological order across rotated files."""
    files = _list_audit_files(Path(audit_path))
    if not files:
        return []

    results: list[dict] = []
    for path in files:
        with open(path, encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if event_type is not None:
                    row_type = rec.get("event_type")
                    if row_type is None:
                        row_type = rec.get("event")
                    if row_type != event_type:
                        continue
                results.append(rec)
    return results


def _parse_rate_limit_row(rec: dict) -> RateLimitSnapshot | None:
    remaining = rec.get("remaining")
    limit = rec.get("limit")
    reset = rec.get("reset")
    if not all(
        isinstance(v, int) and not isinstance(v, bool) for v in (remaining, limit, reset)
    ):
        return None
    ts_str = rec.get("timestamp")
    if not isinstance(ts_str, str):
        return None
    try:
        observed_at = datetime.fromisoformat(ts_str)
    except ValueError:
        return None
    used_raw = rec.get("used")
    used: int | None
    if used_raw is None:
        used = None
    elif isinstance(used_raw, int) and not isinstance(used_raw, bool):
        used = used_raw
    else:
        return None
    cid = rec.get("correlation_id")
    correlation_id = cid if isinstance(cid, str) else None
    return RateLimitSnapshot(
        remaining=cast(int, remaining),
        limit=cast(int, limit),
        reset=cast(int, reset),
        used=used,
        observed_at=observed_at,
        correlation_id=correlation_id,
    )


_TAIL_BLOCK_SIZE = 64 * 1024


def _iter_lines_reversed(path: Path):
    """Yield complete lines (bytes, no newline) from the end of ``path`` to its start."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        pos = f.tell()
        buf = b""
        while pos > 0:
            size = min(_TAIL_BLOCK_SIZE, pos)
            pos -= size
            f.seek(pos)
            chunk = f.read(size)
            parts = chunk.split(b"\n")
            if len(parts) == 1:
                buf = chunk + buf
                continue
            parts[-1] += buf
            yield from reversed(parts[1:])
            buf = parts[0]
        yield buf


def read_latest_rate_limit(audit_path: Path) -> RateLimitSnapshot | None:
    """Return the newest valid ``github_rate_limit`` row, or ``None``.

    Reads the current file first, then the rotated files newest first, each
    from its end, and stops at the first valid row. A row is valid when its
    event type (``event_type``, else ``event``) is ``github_rate_limit`` and
    ``_parse_rate_limit_row`` accepts it. Blank lines and lines that are not
    UTF-8, not JSON or not JSON objects are skipped, so a broken last line
    gives the previous readable record. A last line without a newline is read.
    A missing file, an empty file or a log without a valid row gives ``None``.
    """
    for path in reversed(_list_audit_files(Path(audit_path))):
        for raw in _iter_lines_reversed(path):
            if not raw.strip():
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            try:
                rec = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            row_type = rec.get("event_type")
            if row_type is None:
                row_type = rec.get("event")
            if row_type != "github_rate_limit":
                continue
            parsed = _parse_rate_limit_row(rec)
            if parsed is not None:
                return parsed
    return None


def read_task_exit_events(
    audit_path: Path,
    *,
    uuid: str | None = None,
    correlation_id: str | None = None,
    event_type: str | None = None,
    since: float | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Filter and return task_exit-family events from audit.jsonl.

    Reads rotated files (audit.*.jsonl) + current (audit.jsonl) concatenated in
    chronological order. Filters are ANDed. ``since`` is an ISO 8601 timestamp
    compared as epoch. ``limit`` slices from the tail (newest side) of the result
    list. Returns an empty list if no file exists. Lines that fail JSON parsing
    are skipped.
    """
    files = _list_audit_files(Path(audit_path))
    if not files:
        return []

    results = []
    for path in files:
        with open(path, encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    rec = json.loads(stripped)
                except json.JSONDecodeError:
                    continue

                if uuid is not None and rec.get("uuid") != uuid:
                    continue
                if correlation_id is not None and rec.get("correlation_id") != correlation_id:
                    continue
                if event_type is not None:
                    row_type = rec.get("event_type")
                    if row_type is None:
                        row_type = rec.get("event")
                    if row_type != event_type:
                        continue
                if since is not None:
                    ts_str = rec.get("timestamp")
                    if ts_str is None:
                        continue
                    try:
                        ts_epoch = datetime.fromisoformat(ts_str).timestamp()
                    except ValueError:
                        continue
                    if ts_epoch < since:
                        continue

                results.append(rec)

    if limit is not None:
        results = results[-limit:]

    return results


def _aggregate_correlation_counts(events: list[dict]) -> list[dict]:
    """Aggregate count and latest timestamp per correlation_id, sorted by count desc."""
    counts: Counter[str] = Counter()
    latest_ts: dict[str, str] = {}
    for ev in events:
        cid = ev.get("correlation_id")
        if cid is None:
            continue
        counts[cid] += 1
        ts = ev.get("timestamp")
        if ts is not None:
            latest_ts[cid] = ts

    return [
        {
            "correlation_id": cid,
            "count": count,
            "latest_timestamp": latest_ts.get(cid, ""),
        }
        for cid, count in counts.most_common()
    ]


def detect_correlation_bursts(
    audit_path: Path,
    *,
    window_sec: float = 600.0,
    threshold: int = 10,
) -> list[dict]:
    """Detect correlation_id bursts within the last window_sec seconds."""
    since = time.time() - window_sec
    events = read_task_exit_events(audit_path, since=since)
    aggregated = _aggregate_correlation_counts(events)
    return [entry for entry in aggregated if entry["count"] >= threshold]


def get_correlation_top_n(
    audit_path: Path,
    *,
    since_sec: float,
    top_n: int = 20,
) -> list[dict]:
    """Return the top_n correlation_ids within the last since_sec, by count desc."""
    since = time.time() - since_sec
    events = read_task_exit_events(audit_path, since=since)
    aggregated = _aggregate_correlation_counts(events)
    return aggregated[:top_n]
