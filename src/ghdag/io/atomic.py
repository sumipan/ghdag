"""Atomic file writes, advisory locks, and JSONL helpers."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from ghdag.core.exceptions import ConfigError, FileLockTimeoutError

logger = logging.getLogger(__name__)

__all__ = [
    "append_jsonl",
    "atomic_temp_target",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "file_lock",
    "read_jsonl",
]

_TEMP_SUFFIX = ".tmp"
_TEMP_NAME_RE = re.compile(r"\.(?P<target>[^/]+)\.(?P<random>[^./]+)\.tmp\Z")


def _temp_prefix(target_name: str) -> str:
    return f".{target_name}."


def atomic_temp_target(name: str) -> str | None:
    """Return the target file name a leftover atomic-write temp file was made for.

    ``name`` is a bare file name. A writer killed between creating its temp file and
    the rename leaves ``.<target>.<random>.tmp`` next to the target. Returns
    ``<target>`` for such a name and ``None`` for any other name.
    """
    match = _TEMP_NAME_RE.fullmatch(name)
    return match.group("target") if match else None


def atomic_write_bytes(path: str | os.PathLike[str], data: bytes) -> None:
    target = Path(path)
    fd, tmp = tempfile.mkstemp(
        dir=target.parent,
        prefix=_temp_prefix(target.name),
        suffix=_TEMP_SUFFIX,
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass  # the original exception is re-raised below; a cleanup failure must not hide it
        raise


def atomic_write_text(
    path: str | os.PathLike[str],
    text: str,
    encoding: str = "utf-8",
) -> None:
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: str | os.PathLike[str], payload: object) -> None:
    atomic_write_text(path, json.dumps(payload))


@contextlib.contextmanager
def file_lock(
    path: str | os.PathLike[str],
    *,
    exclusive: bool = True,
    timeout: float | None = None,
) -> Iterator[None]:
    """Hold an advisory ``flock`` on ``path``.

    ``timeout=None`` waits without limit. ``timeout=0`` tries once; a positive
    value retries until the deadline. On expiry ``FileLockTimeoutError`` is
    raised. The lock file is never removed.
    """
    if timeout is not None and timeout < 0:
        raise ConfigError(
            f"timeout must not be negative, got {timeout}",
            code="FILE_LOCK_TIMEOUT_NEGATIVE",
            hint="pass timeout=None to wait without limit, 0 to try once, or a positive number of seconds",
        )
    lock_path = os.fspath(path)
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if timeout is None:
            fcntl.flock(fd, mode)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise FileLockTimeoutError(
                            f"timed out after {timeout} seconds waiting for file lock at {lock_path}",
                            hint=(
                                f"another process holds the lock on {lock_path}; "
                                "retry later or pass a larger timeout"
                            ),
                        ) from None
                    time.sleep(min(0.01, remaining))
    except BaseException:
        os.close(fd)
        raise
    try:
        yield None
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def append_jsonl(path: str | os.PathLike[str], record: dict) -> None:
    with open(path, "a", encoding="utf-8") as f:
        fd = f.fileno()
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def read_jsonl(path: str | os.PathLike[str]) -> tuple[list[dict], int]:
    file_path = Path(path)
    if not file_path.is_file():
        return [], 0

    records: list[dict] = []
    skipped = 0
    with open(file_path, encoding="utf-8") as f:
        fd = f.fileno()
        fcntl.flock(fd, fcntl.LOCK_SH)
        try:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                if not isinstance(parsed, dict):
                    skipped += 1
                    continue
                records.append(parsed)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)

    if skipped > 0:
        logger.warning("skipped %d broken line(s) in %s; repair or remove those lines", skipped, file_path)
    return records, skipped
