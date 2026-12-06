"""Extract body text and metrics from agy --output-format stream-json NDJSON."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from typing import Any

from ghdag.core.models.metrics import FailureClass, QuotaWindow, TokenUsage
from ghdag.core.ports.output import EngineError, EngineErrorKind
from ghdag.llm.adapters.failure_classification import classify_common_failure

_EPOCH_RESET = "1970-01-01T00:00:00Z"
_GROUP_PREFIX = "Models within this group: "


def _iter_ndjson_events(stdout: bytes) -> Iterator[dict[str, Any]]:
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        return
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj


def _last_result_block(stdout: bytes) -> dict[str, Any] | None:
    last: dict[str, Any] | None = None
    for obj in _iter_ndjson_events(stdout):
        if obj.get("event") == "result":
            block = obj.get("result")
            if isinstance(block, dict):
                last = block
    return last


def _parse_usage_payload(stdout: bytes) -> dict[str, Any] | None:
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        return None
    return payload


def _display_names_from_group(description: str) -> tuple[str, ...]:
    if _GROUP_PREFIX not in description:
        return ()
    tail = description.split(_GROUP_PREFIX, 1)[1]
    return tuple(part.strip() for part in tail.split(", ") if part.strip())


def _normalize_model_prefix(display_name: str) -> str:
    return display_name.strip().lower().replace(" ", "-")


def _model_in_group(model: str, description: str) -> bool:
    for display in _display_names_from_group(description):
        prefix = _normalize_model_prefix(display)
        if model.startswith(prefix):
            return True
    return False


def _window_minutes(window: str) -> int | None:
    if window == "weekly":
        return 10080
    if window == "5h":
        return 300
    return None


def _parse_reset_time(value: str) -> datetime | None:
    if value == _EPOCH_RESET:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except ValueError:
        return None


def agy_quota_windows(
    payload: Mapping[str, Any], model: str | None
) -> tuple[QuotaWindow, ...]:
    command = payload.get("command")
    if not isinstance(command, dict):
        return ()
    data = command.get("data")
    if not isinstance(data, dict):
        return ()
    groups = data.get("groups")
    if not isinstance(groups, list):
        return ()

    windows: list[QuotaWindow] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        description = group.get("description")
        if not isinstance(description, str):
            continue
        if model is not None and not _model_in_group(model, description):
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            window_key = bucket.get("window")
            if not isinstance(window_key, str):
                continue
            window_minutes = _window_minutes(window_key)
            if window_minutes is None:
                continue
            reset_raw = bucket.get("reset_time")
            if not isinstance(reset_raw, str):
                continue
            resets_at = _parse_reset_time(reset_raw)
            if resets_at is None:
                continue
            remaining = bucket.get("remaining_fraction")
            if not isinstance(remaining, (int, float)):
                continue
            used_percent = (1.0 - float(remaining)) * 100.0
            windows.append(
                QuotaWindow(
                    window_minutes=window_minutes,
                    used_percent=used_percent,
                    resets_at=resets_at,
                )
            )
    return tuple(windows)


class AgyStreamAdapter:
    """Adapter for agy stream-json NDJSON and /usage JSON output."""

    def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
        del stderr
        result = _last_result_block(stdout)
        if result is not None:
            response = result.get("response")
            if isinstance(response, str):
                return response.encode("utf-8")
        pieces: list[str] = []
        for obj in _iter_ndjson_events(stdout):
            if obj.get("event") != "step_update":
                continue
            step = obj.get("step_update")
            if not isinstance(step, dict):
                continue
            delta = step.get("text_delta")
            if isinstance(delta, str):
                pieces.append(delta)
        return "".join(pieces).encode("utf-8")

    def extract_token_usage(self, stdout: bytes, stderr: bytes) -> TokenUsage | None:
        del stderr
        result = _last_result_block(stdout)
        if result is None:
            return None
        usage = result.get("usage")
        if not isinstance(usage, dict):
            return None
        total = usage.get("total_tokens")
        cache_read = usage.get("cache_read_tokens")
        if not isinstance(total, int):
            return None
        cache_val = cache_read if isinstance(cache_read, int) else None
        return TokenUsage(token_count=total, cache_read_tokens=cache_val)

    def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple[QuotaWindow, ...]:
        del stderr
        payload = _parse_usage_payload(stdout)
        if payload is None:
            return ()
        return agy_quota_windows(payload, None)

    def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
        del stderr
        result = _last_result_block(stdout)
        if result is not None:
            conversation_id = result.get("conversation_id")
            if isinstance(conversation_id, str) and conversation_id:
                return conversation_id
        for obj in _iter_ndjson_events(stdout):
            if obj.get("event") != "init":
                continue
            init_id = obj.get("conversation_id")
            if isinstance(init_id, str) and init_id:
                return init_id
        return None

    def extract_error(self, stdout: bytes, stderr: bytes) -> EngineError | None:
        del stderr
        result = _last_result_block(stdout)
        if result is None:
            return None
        if result.get("status") != "ERROR":
            return None
        message = result.get("error")
        if not isinstance(message, str):
            message = "agy engine error"
        return EngineError(
            kind=EngineErrorKind.UNKNOWN,
            message=message,
            retryable=False,
        )

    def classify_failure(
        self,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
    ) -> FailureClass | None:
        result = _last_result_block(stdout)
        if result is not None:
            denied = result.get("denied_actions")
            if isinstance(denied, list) and denied:
                return FailureClass.REJECTED
            status = result.get("status")
            error = result.get("error")
            if (
                status == "ERROR"
                and isinstance(error, str)
                and error.startswith("invalid model selection")
            ):
                return FailureClass.ENGINE_ENVIRONMENT_ERROR
            common = classify_common_failure(
                "agy", stdout, stderr, returncode=returncode
            )
            if common is not None:
                return common
            response = result.get("response")
            if status == "SUCCESS" and (not isinstance(response, str) or response == ""):
                return FailureClass.EMPTY_RESULT
            return None
        return classify_common_failure("agy", stdout, stderr, returncode=returncode)

    def is_terminal_result_event(self, event: dict[str, Any]) -> bool:
        return event.get("event") == "result"

    def usage_probe_argv(self) -> list[str]:
        return ["agy", "-p=/usage", "--output-format", "json"]

    def quota_windows_from_usage(self, stdout: str, model: str) -> tuple[QuotaWindow, ...]:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            return ()
        return agy_quota_windows(payload, model)
