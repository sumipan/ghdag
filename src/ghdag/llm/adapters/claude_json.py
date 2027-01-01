"""Extract the joined result text and TokenUsage from claude --output-format json / stream-json stdout."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from ghdag.core.exceptions import LLMParseError
from ghdag.core.models.metrics import FailureClass, QuotaWindow, TokenUsage
from ghdag.core.parsers import parse_token_usage_json
from ghdag.core.ports.output import EngineError, EngineErrorKind
from ghdag.llm.adapters.base import EngineOutputAdapterBase
from ghdag.llm.adapters.failure_classification import (
    QUOTA_DEFAULT_PAUSE_SECONDS,
    classify_common_failure,
    looks_like_question,
)

_UNIFIED_WINDOW_MINUTES: dict[str, int] = {
    "five_hour": 300,
    "seven_day": 10080,
}


def _result_events(text: str) -> list[dict]:
    """Return the ``{"type": "result"}`` events of a JSONL text, in printed order."""
    events: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            events.append(obj)
    return events


def _event_text(event: dict) -> str:
    result = event.get("result")
    if result is None:
        return ""
    return result if isinstance(result, str) else json.dumps(result)


def _join_result_texts(events: list[dict]) -> str:
    """Join the texts of result events with a blank line, leaving out empty ones.

    If every text is empty, the text of the last event is returned.
    """
    texts = [_event_text(e) for e in events]
    kept = [t for t in texts if t.strip()]
    if not kept:
        return texts[-1]
    return "\n\n".join(kept)


def extract_stream_result(stdout: str) -> str:
    """Extract the joined result text from stream-json JSONL output.

    All result events are joined in printed order (see ``_join_result_texts``).
    Shared by result-file writing on the DAG path and stream validation in call().
    """
    events = _result_events(stdout)
    if not events:
        raise LLMParseError(
            raw=stdout, reason="no result line in stream-json output"
        )
    return _join_result_texts(events)


def parse_claude_result_payload(stdout: bytes) -> dict | None:
    """Return the final result object (dict) from a single JSON or stream-json JSONL.

    For JSONL, the last ``{"type":"result"}`` line takes precedence. This is the
    payload used for usage, session id and error, not for the reply text.
    The legacy ``--output-format json`` single object (including without type) is also accepted.
    """
    if not stdout:
        return None
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None

    last_result: dict | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            last_result = obj
    if last_result is not None:
        return last_result

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


class ClaudeJsonAdapter(EngineOutputAdapterBase):
    """Process claude stdout in JSON / stream-json format and extract result text and usage.

    If JSON parsing fails, fall back to returning raw stdout with TokenUsage None.
    This acts as a safety valve so the result_path content is never corrupted.
    """

    def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
        if not stdout:
            return stdout
        try:
            text = stdout.decode("utf-8")
        except UnicodeDecodeError:
            return stdout
        events = _result_events(text)
        if events:
            return _join_result_texts(events).encode("utf-8")
        data = parse_claude_result_payload(stdout)
        if data is None:
            return stdout
        result = data.get("result") or ""
        if isinstance(result, str):
            return result.encode("utf-8")
        return json.dumps(result).encode("utf-8")

    def extract_result_event_count(self, stdout: bytes, stderr: bytes) -> int:
        """Number of result events in stdout (0 for empty, non-UTF-8 or legacy output)."""
        if not stdout:
            return 0
        try:
            text = stdout.decode("utf-8")
        except UnicodeDecodeError:
            return 0
        return len(_result_events(text))

    def extract_token_usage(self, stdout: bytes, stderr: bytes) -> TokenUsage | None:
        data = parse_claude_result_payload(stdout)
        if data is None:
            return None
        return parse_token_usage_json(data)

    def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple[QuotaWindow, ...]:
        if not stdout:
            return ()
        try:
            text = stdout.decode("utf-8")
        except UnicodeDecodeError:
            return ()
        last_event: dict | None = None
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "rate_limit_event":
                last_event = obj
        if last_event is None:
            return ()
        info = last_event.get("rate_limit_info")
        if not isinstance(info, dict):
            return ()
        unified = info.get("unifiedWindows")
        if not isinstance(unified, dict):
            return ()
        windows: list[QuotaWindow] = []
        for key, window_minutes in _UNIFIED_WINDOW_MINUTES.items():
            entry = unified.get(key)
            if not isinstance(entry, dict):
                continue
            utilization = entry.get("utilization")
            resets_at = entry.get("resetsAt")
            if not isinstance(utilization, (int, float)):
                continue
            if utilization < 0 or utilization > 1:
                continue
            if not isinstance(resets_at, int):
                continue
            windows.append(
                QuotaWindow(
                    window_minutes=window_minutes,
                    used_percent=float(utilization) * 100.0,
                    resets_at=datetime.fromtimestamp(resets_at, tz=timezone.utc),
                )
            )
        return tuple(windows)

    def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
        data = parse_claude_result_payload(stdout)
        if data is None:
            return None
        session_id = data.get("session_id")
        return session_id if isinstance(session_id, str) and session_id else None

    def extract_error(self, stdout: bytes, stderr: bytes) -> EngineError | None:
        data = parse_claude_result_payload(stdout)
        if data is None:
            return None

        subtype = data.get("subtype")
        is_error = bool(data.get("is_error"))
        if not is_error and subtype not in {"error_during_execution", "error"}:
            return None

        message = _extract_error_message(data)
        observed_at = datetime.now(timezone.utc)
        kind, retryable, resume_at = _classify_error(message, observed_at)
        return EngineError(kind=kind, message=message, retryable=retryable, resume_at=resume_at)

    def classify_failure(
        self,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
    ) -> FailureClass | None:
        classified = classify_common_failure("claude", stdout, stderr, returncode=returncode)
        if classified is not None:
            return classified
        if returncode != 0:
            text = self.extract_result_text(stdout, stderr).decode("utf-8", errors="replace")
            if looks_like_question(text):
                return FailureClass.INTERACTIVE_PROMPT
            engine_error = self.extract_error(stdout, stderr)
            if engine_error is not None and engine_error.kind is EngineErrorKind.CAPACITY:
                return FailureClass.ENGINE_ERROR
        return None

    def command_streams(self, command: str) -> bool:
        del command
        return True


def _extract_error_message(data: dict) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        message = err.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    if isinstance(err, str) and err.strip():
        return err.strip()
    errors = data.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, dict):
                msg = item.get("message")
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()
    message = data.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    result = data.get("result")
    if isinstance(result, str) and result.strip():
        return result.strip()
    subtype = data.get("subtype") or "unknown"
    return f"claude engine error ({subtype})"


_RESET_AT_RE = re.compile(
    r"(?:reset(?:s)?(?:\s+at)?|try again at)\s*[:\-]?\s*([0-9T:\-\+\.\s]{16,40}Z?)",
    re.IGNORECASE,
)


def _parse_reset_at(message: str) -> datetime | None:
    m = _RESET_AT_RE.search(message)
    if not m:
        return None
    candidate = m.group(1).strip()
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return None
    return parsed


def _classify_error(message: str, observed_at: datetime) -> tuple[EngineErrorKind, bool, datetime | None]:
    lower = message.lower()
    if "quota" in lower and "exhaust" in lower:
        resume_at = _parse_reset_at(message) or (
            observed_at + timedelta(seconds=QUOTA_DEFAULT_PAUSE_SECONDS)
        )
        return EngineErrorKind.QUOTA_EXHAUSTED, False, resume_at
    if "rate limit" in lower or "ratelimit" in lower:
        return EngineErrorKind.RATE_LIMIT, True, None
    if "overloaded" in lower or "capacity" in lower:
        return EngineErrorKind.CAPACITY, True, None
    if any(token in lower for token in ("auth", "unauthorized", "forbidden")):
        return EngineErrorKind.AUTH, False, None
    return EngineErrorKind.UNKNOWN, False, None
