"""Internal helper utilities for the DAG engine."""

from __future__ import annotations

import io
import json
import logging
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from ghdag.core.reply_block import (
    ReplyBlock,
    ReplyBlockError,
    find_reply_block,
    is_rejected_reply,
    parse_reply_block,
)
from ghdag.core.vocabulary import (
    PIPELINE_REPLY_BLOCK_FAILED,
    PIPELINE_WAIT_QUOTA,
    PIPELINE_WAIT_SLOT,
)

logger = logging.getLogger(__name__)

# Matches: tee [-a] "quoted path" or tee [-a] unquoted-path (any extension)
_TEE_RE = re.compile(r'\btee\s+(?:-a\s+)?(?:"([^"]+)"|(\S+))')


@dataclass(frozen=True)
class WaitQuotaSignal:
    after: datetime | None
    engines: tuple[str, ...]


@dataclass(frozen=True)
class WaitQuotaParseError:
    reason: str


@dataclass(frozen=True)
class WaitReplySignal:
    kind: Literal["quota", "slot"]
    engines: tuple[str, ...]
    after: datetime | None = None
    reason: str | None = None


@dataclass(frozen=True)
class WaitReplyParseError:
    reason: str


def _parse_reply(content: str) -> ReplyBlock | ReplyBlockError | None:
    """Parse a reply block when present in the result body."""
    if find_reply_block(content) is None:
        return None
    try:
        return parse_reply_block(content)
    except ReplyBlockError as exc:
        return exc


def pipeline_status_from_reply_block(block: ReplyBlock) -> str | None:
    """Map a parsed reply block to the pipeline status value.

    ``ok`` -> ``block.code`` (may be ``None``); ``rejected`` -> ``None``;
    ``wait_quota`` -> ``PIPELINE_WAIT_QUOTA``; ``wait_slot`` -> ``PIPELINE_WAIT_SLOT``;
    any other status -> ``block.code`` or ``REPLY`` when ``code`` is ``None``,
    with ``_FAILED`` appended unless the code already ends in ``_FAILED``.
    """
    if block.status == "ok":
        return block.code
    if block.status == "rejected":
        return None
    if block.status == "wait_quota":
        return PIPELINE_WAIT_QUOTA
    if block.status == "wait_slot":
        return PIPELINE_WAIT_SLOT
    code = block.code or "REPLY"
    if code.endswith("_FAILED"):
        return code
    return f"{code}_FAILED"


_pipeline_status_from_block = pipeline_status_from_reply_block


def check_pipeline_status(result_path: str) -> str | None:
    """Read result file; return status derived from a reply block when present."""
    try:
        content = Path(result_path).read_text(encoding="utf-8", errors="replace")
    except (OSError, FileNotFoundError):
        return None
    parsed = _parse_reply(content)
    if isinstance(parsed, ReplyBlockError):
        return PIPELINE_REPLY_BLOCK_FAILED
    if isinstance(parsed, ReplyBlock):
        return pipeline_status_from_reply_block(parsed)
    return None


def skip_downstream_reason(result_path: str | None) -> str | None:
    """Return the skip reason when the result ends with ``status: ok`` + ``skip_downstream: true``."""
    if not result_path:
        return None
    try:
        content = Path(result_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    parsed = _parse_reply(content)
    if not isinstance(parsed, ReplyBlock):
        return None
    if parsed.status != "ok" or not parsed.skip_downstream or parsed.reason is None:
        return None
    return parsed.reason.strip()


def _wait_reply_from_block(
    block: ReplyBlock,
    *,
    known_engines: frozenset[str],
) -> WaitReplySignal | WaitReplyParseError:
    if block.status not in ("wait_quota", "wait_slot"):
        return WaitReplyParseError("reply block status is not a wait reply")
    unknown = [name for name in block.engines if name not in known_engines]
    if unknown:
        return WaitReplyParseError(f"unknown engine(s): {', '.join(unknown)}")
    after = None
    if block.status == "wait_quota" and block.after is not None:
        try:
            after = datetime.fromisoformat(block.after.replace("Z", "+00:00"))
        except ValueError:
            return WaitReplyParseError(f"invalid after datetime: {block.after}")
        if after.tzinfo is None or after.tzinfo.utcoffset(after) is None:
            return WaitReplyParseError("after must be timezone-aware")
    kind: Literal["quota", "slot"] = (
        "quota" if block.status == "wait_quota" else "slot"
    )
    reason = block.reason.strip() if block.reason else None
    return WaitReplySignal(
        kind=kind,
        engines=block.engines,
        after=after,
        reason=reason,
    )


def _wait_quota_from_block(
    block: ReplyBlock,
    *,
    known_engines: frozenset[str],
) -> WaitQuotaSignal | WaitQuotaParseError:
    parsed = _wait_reply_from_block(block, known_engines=known_engines)
    if isinstance(parsed, WaitReplyParseError):
        return WaitQuotaParseError(parsed.reason)
    if parsed.kind != "quota":
        return WaitQuotaParseError("reply block status is not wait_quota")
    return WaitQuotaSignal(after=parsed.after, engines=parsed.engines)


def parse_wait_reply_signal(
    content: str,
    *,
    known_engines: frozenset[str],
) -> WaitReplySignal | WaitReplyParseError:
    """Parse wait_quota or wait_slot from a result file body."""
    parsed = _parse_reply(content)
    if isinstance(parsed, ReplyBlock):
        return _wait_reply_from_block(parsed, known_engines=known_engines)
    if isinstance(parsed, ReplyBlockError):
        return WaitReplyParseError(parsed.message)
    return WaitReplyParseError("missing reply block status: wait_quota or wait_slot")


def parse_wait_reply_result_path(
    result_path: str,
    *,
    known_engines: frozenset[str],
) -> WaitReplySignal | WaitReplyParseError:
    try:
        content = Path(result_path).read_text(encoding="utf-8", errors="replace")
    except (OSError, FileNotFoundError) as exc:
        return WaitReplyParseError(f"cannot read result: {exc}")
    return parse_wait_reply_signal(content, known_engines=known_engines)


def parse_wait_quota_signal(
    content: str,
    *,
    known_engines: frozenset[str],
) -> WaitQuotaSignal | WaitQuotaParseError:
    """Parse WAIT_QUOTA protocol from a result file body."""
    parsed = _parse_reply(content)
    if isinstance(parsed, ReplyBlock):
        return _wait_quota_from_block(parsed, known_engines=known_engines)
    if isinstance(parsed, ReplyBlockError):
        return WaitQuotaParseError(parsed.message)

    return WaitQuotaParseError("missing reply block status: wait_quota")


def parse_wait_quota_result_path(
    result_path: str,
    *,
    known_engines: frozenset[str],
) -> WaitQuotaSignal | WaitQuotaParseError:
    try:
        content = Path(result_path).read_text(encoding="utf-8", errors="replace")
    except (OSError, FileNotFoundError) as exc:
        return WaitQuotaParseError(f"cannot read result: {exc}")
    return parse_wait_quota_signal(content, known_engines=known_engines)


def _stderr_reader(proc: subprocess.Popen, buf: io.BytesIO) -> None:
    """Read stderr from proc into buf in a daemon thread."""
    stderr = proc.stderr
    if stderr is None:
        return
    try:
        for chunk in iter(lambda: stderr.read(4096), b""):
            buf.write(chunk)
    except (OSError, ValueError):
        logger.warning("stderr read failed for pid %s", proc.pid, exc_info=True)
    finally:
        try:
            stderr.close()
        except (OSError, ValueError):
            pass  # pipe already closed or broken; nothing left to release


def _stdout_reader(proc: subprocess.Popen, buf: io.BytesIO) -> None:
    """Read stdout from proc into buf in a daemon thread."""
    stdout = proc.stdout
    if stdout is None:
        return
    try:
        for chunk in iter(lambda: stdout.read(4096), b""):
            buf.write(chunk)
    except (OSError, ValueError):
        logger.warning("stdout read failed for pid %s", proc.pid, exc_info=True)
    finally:
        try:
            stdout.close()
        except (OSError, ValueError):
            pass  # pipe already closed or broken; nothing left to release


def _stdout_line_reader(
    proc: subprocess.Popen,
    buf: io.BytesIO,
    events_path: Path,
    on_event: Callable[[dict], None] | None = None,
) -> None:
    """Read stdout line-by-line into buf, appending each line to events_path.

    Used for stream-json engines (claude). Non-stream engines keep `_stdout_reader`.
    No fsync needed (append-only). on_event is called only for lines that parse as JSON.
    """
    try:
        stdout = proc.stdout
        if stdout is None:
            return
        events_path.parent.mkdir(parents=True, exist_ok=True)
        with open(events_path, "ab") as events_f:
            while True:
                line = stdout.readline()
                if not line:
                    break
                buf.write(line)
                events_f.write(line)
                events_f.flush()
                if on_event is None:
                    continue
                try:
                    text = line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    obj = json.loads(text)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(obj, dict):
                    try:
                        on_event(obj)
                    except Exception:
                        logger.warning(
                            "on_event callback failed for %s", events_path, exc_info=True,
                        )
    except (OSError, ValueError):
        logger.warning(
            "stream reader failed for %s (pid %s)", events_path, proc.pid, exc_info=True,
        )
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except (OSError, ValueError):
            pass  # pipe already closed or broken; nothing left to release


def _extract_tee_target(command: str, result_path: str | None = None) -> str | None:
    """Extract the tee output path from a command string.

    Args:
        command: The task command string
        result_path: Task.result_path (when explicitly specified in JSONL format)

    Returns:
        The result file path, or None if it cannot be determined
    """
    if result_path is not None:
        return result_path
    m = _TEE_RE.search(command)
    if not m:
        return None
    # group(1) = quoted path content, group(2) = unquoted path
    return m.group(1) if m.group(1) is not None else m.group(2)


def default_check_rejected(result_path: str) -> bool:
    """Return True when the result contains a reply block with status: rejected."""
    try:
        content = Path(result_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return is_rejected_reply(content)
