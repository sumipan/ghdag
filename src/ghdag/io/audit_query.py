"""ghdag.io.audit_query — audit.jsonl read-only API."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, cast

from ghdag.core.timefmt import record_epoch
from ghdag.io.done import read_done_content

logger = logging.getLogger(__name__)

_UNREADABLE_HINT = (
    "fix or delete the broken line(s) in that file; the readable records were returned"
)
_REPORTED_MAX = 1024
_REPORTED_LOCK = threading.Lock()
_REPORTED: dict[tuple[str, int, int], tuple[int, str]] = {}


@dataclass
class _UnreadableLines:
    """Tally of unreadable lines skipped while reading one JSONL file."""

    path: Path
    count: int = 0
    first: str | None = None
    tail: str | None = None

    def skip(self, lineno: int, reason: str, line: str) -> None:
        if not line.endswith("\n"):
            self.tail = f"line {lineno}: {reason}"
            return
        self.count += 1
        if self.first is None:
            self.first = f"line {lineno}: {reason}"


def _report_unreadable(tally: _UnreadableLines, log: logging.Logger) -> None:
    """Log skipped lines of one file: one warning per new damage, debug otherwise."""
    path = tally.path
    if tally.tail is not None:
        log.debug(
            "%s: skipped an unfinished last line (%s); "
            "another process may still be appending it",
            path,
            tally.tail,
        )
    try:
        st = os.stat(path)
        key = (str(path), st.st_dev, st.st_ino)
    except OSError:
        key = (str(path), 0, 0)
    with _REPORTED_LOCK:
        if tally.count == 0 or tally.first is None:
            _REPORTED.pop(key, None)
            return
        signature = (tally.count, tally.first)
        if _REPORTED.get(key) == signature:
            log.debug(
                "skipped %d unreadable line(s) in %s; first: %s; hint: %s",
                tally.count, path, tally.first, _UNREADABLE_HINT,
            )
            return
        if key not in _REPORTED and len(_REPORTED) >= _REPORTED_MAX:
            _REPORTED.pop(next(iter(_REPORTED)))
        _REPORTED[key] = signature
    log.warning(
        "skipped %d unreadable line(s) in %s; first: %s; hint: %s",
        tally.count, path, tally.first, _UNREADABLE_HINT,
    )


def _iter_json_objects(
    path: Path, tally: _UnreadableLines,
) -> Iterator[tuple[int, str, dict[str, Any]]]:
    """Yield ``(lineno, line, object)`` for each JSON-object line of ``path``.

    Each line is decoded as strict UTF-8 on its own. Lines that are not UTF-8,
    not JSON or not objects are counted in ``tally`` and skipped; blank lines
    are ignored. ``line`` is the decoded text, for ``tally.skip`` by a caller.
    """
    with open(path, "rb") as f:
        for lineno, raw in enumerate(f, start=1):
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                tally.skip(lineno, "not UTF-8", raw.decode("utf-8", "replace"))
                continue
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                tally.skip(lineno, "not JSON", line)
                continue
            if not isinstance(rec, dict):
                tally.skip(lineno, "not an object", line)
                continue
            yield lineno, line, rec

__all__ = [
    "RateLimitSnapshot",
    "detect_correlation_bursts",
    "find_audit_gaps",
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
    """Return JSON-object audit lines in chronological order across rotated files.

    Blank lines are ignored. Lines that are not valid UTF-8, not JSON or not
    JSON objects are skipped; each file with skipped lines logs one warning with the path, the
    count, the first reason and a hint, and the same damage in the same file is
    warned about only once per process. An unfinished last line (no trailing
    newline) is logged at debug only.
    """
    files = _list_audit_files(Path(audit_path))
    if not files:
        return []

    results: list[dict] = []
    for path in files:
        tally = _UnreadableLines(path)
        for _lineno, _line, rec in _iter_json_objects(path, tally):
            if event_type is not None:
                row_type = rec.get("event_type")
                if row_type is None:
                    row_type = rec.get("event")
                if row_type != event_type:
                    continue
            results.append(rec)
        _report_unreadable(tally, logger)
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
    list. Returns an empty list if no file exists. When ``since`` is given, a
    record without ``timestamp`` is left out silently, and a ``timestamp`` that
    is not an ISO 8601 string is counted as an unreadable line and left out.
    Lines that are not valid UTF-8, not JSON or not JSON objects are skipped;
    each file with skipped lines logs one warning with the path, the count, the
    first reason and a hint, and the same damage in the same file is warned
    about only once per process. An unfinished last line (no trailing newline)
    is logged at debug only.
    """
    files = _list_audit_files(Path(audit_path))
    if not files:
        return []

    results = []
    for path in files:
        tally = _UnreadableLines(path)
        for lineno, line, rec in _iter_json_objects(path, tally):
            if since is not None:
                ts_str = rec.get("timestamp")
                if ts_str is None:
                    continue
                if not isinstance(ts_str, str):
                    tally.skip(lineno, "timestamp is not an ISO 8601 string", line)
                    continue
                try:
                    ts_epoch = datetime.fromisoformat(ts_str).timestamp()
                except ValueError:
                    tally.skip(lineno, "timestamp is not an ISO 8601 string", line)
                    continue
                if ts_epoch < since:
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
            results.append(rec)
        _report_unreadable(tally, logger)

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


_TERMINAL_EVENTS = frozenset(
    {
        "task_complete",
        "task_failed",
        "task_rejected",
        "task_dep_failed",
        "task_empty_result",
        "task_cancelled",
        "task_skipped_by_upstream",
    }
)


# Events that end one run without necessarily ending the task.
_RUN_END_EVENTS = _TERMINAL_EVENTS | {
    "task_waiting",
    "task_retry",
    "task_redo",
    "task_spawn_failed",
}
_MARKER_SETTLE_SEC = 60
_EXCLUDED_MARKER_BODIES = frozenset({"ORPHAN_ARCHIVED", "SKIPPED_MISSING_INPUT"})


def _record_epoch(rec: dict) -> float | None:
    ts = rec.get("timestamp")
    if ts is None:
        ts = rec.get("observed_at")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


@dataclass
class _GapScan:
    terminals: set[str]
    open_runs: dict[str, str | None]  # uuid -> timestamp of last start (open run)
    oldest: float | None
    starts: dict[str, int] = field(default_factory=dict)  # uuid -> task_started count


def _scan_audit_for_gaps(audit_path: Path) -> _GapScan:
    terminals: set[str] = set()
    open_runs: dict[str, str | None] = {}
    oldest: float | None = None
    starts: dict[str, int] = {}
    for rec in read_audit_records(audit_path):
        epoch = _record_epoch(rec)
        if epoch is not None and (oldest is None or epoch < oldest):
            oldest = epoch
        row_type = rec.get("event_type")
        if row_type is None:
            row_type = rec.get("event")
        uuid = rec.get("uuid")
        if not isinstance(uuid, str) or not uuid:
            continue
        uuid = uuid.lower()
        if row_type == "task_started":
            ts = rec.get("timestamp")
            open_runs[uuid] = ts if isinstance(ts, str) else None
            starts[uuid] = starts.get(uuid, 0) + 1
        elif row_type in _RUN_END_EVENTS:
            open_runs.pop(uuid, None)
        if row_type in _TERMINAL_EVENTS:
            terminals.add(uuid)
    return _GapScan(terminals, open_runs, oldest, starts)


def _list_state_stems(directory: Path) -> set[str]:
    try:
        return {p.stem.lower() for p in directory.glob("*.json")}
    except OSError:
        return set()


def find_audit_gaps(
    audit_path: Path,
    *,
    state_dir: Path,
    since: float | None = None,
    now: float | None = None,
) -> list[dict]:
    """Return tasks whose audit records are incomplete. Read-only.

    Each entry has ``uuid`` (lower-cased), ``kind`` and ``observed_at``:

    * ``started_without_terminal``: no marker, and after the task's last
      ``task_started`` there is no terminal, ``task_waiting``, ``task_retry``,
      ``task_redo`` or ``task_spawn_failed`` record, the start is older than
      60 seconds, and the task is not in ``running/``,
      ``fanout-pending/`` or ``quota-waiting/``. ``observed_at`` is the
      ``timestamp`` of that last start.
    * ``done_without_terminal``: a marker in ``done/`` and no terminal record
      for the UUID in any audit file. ``observed_at`` is the marker mtime
      (ISO 8601 UTC) and ``done`` is the marker body. A task with a marker and
      an open run is reported only as this kind.

    Never reported: tasks in ``running/``, ``fanout-pending/`` or
    ``quota-waiting/``; a missing marker on its own (``ghdag cleanup``
    unlinks markers); markers older than the oldest record read (every marker
    when no record was read); markers within 60 seconds of ``now``; markers
    whose body is ``ORPHAN_ARCHIVED`` or ``SKIPPED_MISSING_INPUT``, which have
    no record by design. Markers written by ``maintenance.repair_jobs_done``
    (``0``, ``REJECTED_FINAL``, ``EMPTY_RESULT``) have no record and cannot be
    told from real markers, so they are reported as ``done_without_terminal``.

    ``since`` (epoch seconds) keeps kind 1 only if its last start is at or
    after it, and kind 2 only if the marker mtime is at or after it.

    Read order, because the runner may be working during the check:
    (1) list ``done/``; (2) read the log (rotated files, then current) for
    open-run candidates; (3) list ``running/``, then ``fanout-pending/`` and
    ``quota-waiting/``; (4) read the log again, re-listing files because of
    rotation, and drop candidates that now have the closing record or a newer start (a relaunch). This is
    safe because ``running/<uuid>.json`` is written before ``task_started``
    and removed only after the completion is applied, i.e. after the terminal
    or waiting record (and the fan-out pending file) was written. So a
    candidate from (2) either has a running file at (3) or its closing record
    was written before (3) and is seen in (4). A fan-out parent's pending file
    is listed after ``running/`` and is removed only after the join writes its
    record. Markers written on the runner thread without a running file get
    their record right after the marker in the same step; the 60 second settle
    window covers that gap.
    """
    audit_path = Path(audit_path)
    state_dir = Path(state_dir)
    if now is None:
        now = time.time()

    # 1. done/ names and mtimes
    markers: dict[str, tuple[str, float]] = {}
    done_dir = state_dir / "done"
    if done_dir.is_dir():
        for p in done_dir.iterdir():
            try:
                if not p.is_file():
                    continue
                markers[p.name] = (p.name.lower(), p.stat().st_mtime)
            except OSError:
                continue

    # 2. first log read
    first = _scan_audit_for_gaps(audit_path)
    candidates = set(first.open_runs)

    # 3. state directories (running first)
    active = _list_state_stems(state_dir / "running")
    active |= _list_state_stems(state_dir / "fanout-pending")
    active |= _list_state_stems(state_dir / "quota-waiting")

    # 4. second log read
    second = _scan_audit_for_gaps(audit_path)

    gaps: list[dict] = []
    marker_uuids = {lower for lower, _ in markers.values()}

    for uuid in candidates:
        if uuid in marker_uuids or uuid in active:
            continue
        if uuid not in second.open_runs:
            continue
        # A newer start means the run seen in step 2 was closed and relaunched.
        if second.starts.get(uuid, 0) != first.starts.get(uuid, 0):
            continue
        ts = second.open_runs[uuid]
        if ts is None:
            ts = first.open_runs.get(uuid)
        try:
            epoch = datetime.fromisoformat(ts).timestamp() if ts else None
        except ValueError:
            epoch = None
        # task_started is written before the process spawns and the running file
        # appears, so a fresh start is not yet a gap.
        if epoch is not None and now - epoch <= _MARKER_SETTLE_SEC:
            continue
        if since is not None and (epoch is None or epoch < since):
            continue
        gaps.append(
            {
                "uuid": uuid,
                "kind": "started_without_terminal",
                "observed_at": ts or "",
            }
        )

    if second.oldest is not None:
        seen: set[str] = set()
        for name, (lower, mtime) in sorted(markers.items()):
            if lower in seen or lower in active or lower in second.terminals:
                continue
            if mtime < second.oldest or now - mtime <= _MARKER_SETTLE_SEC:
                continue
            if since is not None and mtime < since:
                continue
            body = read_done_content(done_dir, name)
            if body is None:
                continue
            lines = body.strip().splitlines()
            if (lines[0].strip() if lines else "") in _EXCLUDED_MARKER_BODIES:
                continue
            seen.add(lower)
            gaps.append(
                {
                    "uuid": lower,
                    "kind": "done_without_terminal",
                    "observed_at": record_epoch(mtime),
                    "done": body,
                }
            )

    gaps.sort(key=lambda g: (g["observed_at"], g["uuid"]))
    return gaps
