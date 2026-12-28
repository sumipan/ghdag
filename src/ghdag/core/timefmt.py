"""ghdag.core.timefmt — the one place that turns a time into a string.

Record form (ISO-8601), file name form and display form.
"""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo

__all__ = [
    "FILE_STAMP_COMPACT",
    "FILE_STAMP_ROTATE",
    "FILE_STAMP_UTC_MICRO",
    "FILE_STAMP_UTC_Z",
    "display_ts",
    "file_stamp",
    "record_epoch",
    "record_now",
    "record_ts",
    "record_utc",
    "resolve_tz",
]

FILE_STAMP_COMPACT = "%Y%m%d%H%M%S"
FILE_STAMP_UTC_Z = "%Y%m%dT%H%M%SZ"
FILE_STAMP_UTC_MICRO = "%Y%m%dT%H%M%S.%fZ"
FILE_STAMP_ROTATE = "%Y-%m-%dT%H-%M-%S"

_FILE_STAMP_PATTERNS = frozenset({FILE_STAMP_COMPACT, FILE_STAMP_UTC_Z, FILE_STAMP_UTC_MICRO, FILE_STAMP_ROTATE})


def resolve_tz(tz_name: str | None) -> tzinfo:
    """Resolve an IANA name to tzinfo, or machine local time when tz_name is None."""
    if tz_name is None:
        return datetime.now().astimezone().tzinfo  # type: ignore[return-value]
    return ZoneInfo(tz_name)


def record_ts(dt: datetime) -> str:
    """ISO-8601 of dt, keeping the offset it already carries."""
    return dt.isoformat()


def record_now(tz: tzinfo = timezone.utc) -> str:
    """Current time in tz as ISO-8601 (UTC by default)."""
    return datetime.now(tz).isoformat()


def record_epoch(epoch: float, tz: tzinfo = timezone.utc) -> str:
    """Epoch seconds in tz as ISO-8601 (UTC by default)."""
    return datetime.fromtimestamp(epoch, tz=tz).isoformat()


def record_utc(dt: datetime) -> str:
    """ISO-8601 of an aware instant converted to UTC."""
    return dt.astimezone(timezone.utc).isoformat()


def file_stamp(dt: datetime, pattern: str = FILE_STAMP_COMPACT) -> str:
    """Format dt (without converting it) with one of the FILE_STAMP_* patterns."""
    if pattern not in _FILE_STAMP_PATTERNS:
        raise ValueError(f"unknown file stamp pattern: {pattern!r}")
    return dt.strftime(pattern)


def display_ts(dt: datetime) -> str:
    """Time shown to people: YYYY-MM-DD HH:MM."""
    return dt.strftime("%Y-%m-%d %H:%M")
