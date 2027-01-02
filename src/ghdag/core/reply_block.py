"""Parse engine reply blocks from fenced YAML (info string REPLY_BLOCK_INFO) in result bodies."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, NamedTuple

import yaml

from ghdag.core.exceptions import ConfigError
from ghdag.core.timefmt import record_date, record_ts
from ghdag.core.vocabulary import REPLY_BLOCK_INFO, REPLY_STATUS_VALUES

_FENCE_LINE_RE = re.compile(r"^```(\S*)?\s*$")
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ALLOWED_KEYS = frozenset(
    {
        "status",
        "reason",
        "code",
        "engines",
        "after",
        "children",
        "problems",
        "skip_downstream",
    }
)
_ALLOWED_KEY_LINE_RE = re.compile(
    r"^(" + "|".join(sorted(_ALLOWED_KEYS)) + r"):",
)


class ReplyBlockError(ConfigError):
    """Invalid reply-block YAML or field combination inside an engine result fence."""

    code = "REPLY_BLOCK_INVALID"

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        remainder: str | None = None,
    ) -> None:
        super().__init__(message, code=self.code, hint=hint)
        self.remainder = remainder


@dataclass(frozen=True)
class ReplyBlock:
    status: str
    reason: str | None = None
    code: str | None = None
    engines: tuple[str, ...] = ()
    after: str | None = None
    children: tuple[dict[str, Any], ...] = ()
    problems: tuple[str, ...] = ()
    skip_downstream: bool = False


class _ClosedGhdagFence(NamedTuple):
    start: int
    end: int
    body: str


def _last_closed_ghdag_fence(lines: list[str]) -> tuple[_ClosedGhdagFence | None, bool]:
    """Return the last closed top-level ghdag fence and whether a trailing fence is open.

    Fences quoted inside a generic fence are examples. The balanced scan treats an
    info-string fence line inside a generic fence as a nested opener. If that leaves
    a generic fence unclosed at the end, the inner line was not an opener and the
    flat scan is used instead.
    """
    closed, open_, depth = _scan_fences(lines, balanced=True)
    if depth == 0:
        return closed, open_
    closed, open_, _ = _scan_fences(lines, balanced=False)
    return closed, open_


def _scan_fences(
    lines: list[str], *, balanced: bool
) -> tuple[_ClosedGhdagFence | None, bool, int]:
    """Scan fences; return (last closed ghdag fence, trailing open, generic depth at end)."""
    generic_depth = 0
    in_ghdag = False
    ghdag_start = 0
    body_lines: list[str] = []
    last_closed: _ClosedGhdagFence | None = None

    for index, line in enumerate(lines):
        if in_ghdag and line.startswith("```"):
            in_ghdag = False
            last_closed = _ClosedGhdagFence(
                ghdag_start, index, "\n".join(body_lines)
            )
            body_lines = []
            continue

        m = _FENCE_LINE_RE.match(line)
        if m is None:
            if in_ghdag:
                body_lines.append(line)
            continue

        info = m.group(1) or ""
        if in_ghdag:
            in_ghdag = False
            last_closed = _ClosedGhdagFence(
                ghdag_start, index, "\n".join(body_lines)
            )
            body_lines = []
            continue

        if generic_depth > 0:
            if info == "":
                generic_depth -= 1
            elif balanced:
                generic_depth += 1
            continue

        if info == REPLY_BLOCK_INFO:
            in_ghdag = True
            ghdag_start = index
            body_lines = []
        else:
            generic_depth += 1

    return last_closed, in_ghdag, generic_depth


def _reply_fence(lines: list[str]) -> _ClosedGhdagFence | None:
    """Return the last closed top-level ghdag fence; raise when the last one is open."""
    closed, open_ = _last_closed_ghdag_fence(lines)
    if open_:
        raise ReplyBlockError(
            "reply block is not closed",
            hint="end the reply block with a line of three backticks",
        )
    return closed


def find_reply_block(text: str) -> str | None:
    """Return YAML body of the last top-level REPLY_BLOCK_INFO fence, or None.

    Raises :class:`ReplyBlockError` when the last such fence is not closed.
    """
    closed = _reply_fence(text.splitlines())
    return closed.body if closed is not None else None


def split_reply_fence(text: str) -> tuple[str, str | None]:
    """Return the text without the last top-level ghdag fence, and the fence body.

    Without a fence returns ``(text, None)``. An open last fence raises
    :class:`ReplyBlockError` whose ``remainder`` is the unchanged text.
    """
    lines = text.splitlines()
    try:
        closed = _reply_fence(lines)
    except ReplyBlockError as exc:
        exc.remainder = text
        raise
    if closed is None:
        return (text, None)
    kept = text.splitlines(keepends=True)
    remainder = "".join(kept[: closed.start] + kept[closed.end + 1 :])
    return (remainder, closed.body)


def split_reply_block(text: str) -> tuple[str, ReplyBlock | None]:
    """Split the last top-level ghdag fence from surrounding prose.

    Returns the text with that fence removed (whitespace preserved) and the parsed
    block, the same block :func:`parse_reply_block` returns. Without a fence
    returns ``(text, None)``. An open last fence raises :class:`ReplyBlockError`
    whose ``remainder`` equals the input; an invalid block raises it with
    ``remainder`` set to the text without the block.
    """
    remainder, fence_body = split_reply_fence(text)
    if fence_body is None:
        return (text, None)
    try:
        block = parse_reply_block(text)
    except ReplyBlockError as exc:
        exc.remainder = remainder
        raise
    return (remainder, block)


def parse_reply_block(text: str) -> ReplyBlock | None:
    """Parse the last top-level reply block; None if absent.

    Raises :class:`ReplyBlockError` when the last ghdag fence is not closed.
    """
    body = find_reply_block(text)
    if body is None:
        return None
    body = _strip_leading_non_key_lines(body)
    return _parse_reply_body(body)


def _strip_leading_non_key_lines(body: str) -> str:
    """Drop lines before the first top-level allowed reply-block key."""
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if _ALLOWED_KEY_LINE_RE.match(line):
            return "\n".join(lines[index:])
    return body


def is_rejected_reply(text: str) -> bool:
    """Return True when the last top-level reply block in text has status: rejected."""
    try:
        block = parse_reply_block(text)
    except ReplyBlockError:
        return False
    if block is None:
        return False
    return block.status == "rejected"


def _parse_reply_body(body: str) -> ReplyBlock:
    try:
        data = yaml.safe_load(body)
    except (yaml.YAMLError, ValueError) as exc:
        raise ReplyBlockError(
            f"invalid YAML in reply block: {exc}",
            hint="use a real date and time, or quote the value",
        ) from exc

    if not isinstance(data, dict):
        raise ReplyBlockError(
            "reply block must be a YAML mapping",
            hint="use keys such as status, reason, code, engines, after, children, problems",
        )

    unknown = sorted(
        k if isinstance(k, str) else repr(k)
        for k in data
        if not (isinstance(k, str) and k in _ALLOWED_KEYS)
    )
    if unknown:
        raise ReplyBlockError(
            f"unknown key(s) in reply block: {', '.join(unknown)}",
            hint=f"remove {unknown[0]}; allowed keys are: {', '.join(sorted(_ALLOWED_KEYS))}",
        )

    if "status" not in data:
        raise ReplyBlockError(
            "missing required key: status",
            hint=(
                f"add status: one of {', '.join(REPLY_STATUS_VALUES)} "
                "(example: status: ok)"
            ),
        )

    status = data["status"]
    if not isinstance(status, str) or status not in REPLY_STATUS_VALUES:
        valid = ", ".join(REPLY_STATUS_VALUES)
        raise ReplyBlockError(
            f"invalid status: {status!r}",
            hint=f"use one of: {valid} (example: status: wait_quota)",
        )

    reason = _optional_str(data.get("reason"))
    code = _optional_str(data.get("code"))
    after = _after_str(data.get("after"))
    engines = _parse_engines(data.get("engines"))
    children = _parse_children(data.get("children"))
    problems = _parse_problems(data.get("problems"))
    skip_downstream = _optional_bool(data.get("skip_downstream"))

    if problems and status != "failed":
        raise ReplyBlockError(
            "problems is only allowed when status is failed",
            hint="problems is allowed only with status: failed; remove problems",
        )

    if skip_downstream and status != "ok":
        raise ReplyBlockError(
            "skip_downstream is only allowed when status is ok",
            hint="remove skip_downstream",
        )

    if status == "ok":
        if skip_downstream:
            if reason is None or not reason.strip():
                raise ReplyBlockError(
                    "status ok with skip_downstream requires non-empty reason",
                    hint="add reason: <one sentence>",
                )
            if children:
                raise ReplyBlockError(
                    "skip_downstream cannot be combined with children",
                    hint="remove children or skip_downstream",
                )
            if code is not None:
                raise ReplyBlockError(
                    "skip_downstream cannot be combined with code",
                    hint="remove code or skip_downstream",
                )
        elif reason is not None:
            raise ReplyBlockError("status ok must not include reason", hint="remove reason")
        if code is not None:
            if not code or not _CODE_RE.match(code):
                raise ReplyBlockError(
                    "status ok code must match SCREAMING_SNAKE",
                    hint="use code: IMPL_DONE (uppercase letters, digits, underscores)",
                )
            if code.endswith("_FAILED"):
                raise ReplyBlockError(
                    "status ok code must not end with _FAILED",
                    hint="use a success marker such as IMPL_DONE",
                )
        if engines:
            raise ReplyBlockError("status ok must not include engines", hint="remove engines")
        if after is not None:
            raise ReplyBlockError("status ok must not include after", hint="remove after")
        if code is not None and children:
            raise ReplyBlockError(
                "status ok must not include both code and children",
                hint="use children alone for fan-out, or code alone for a success marker",
            )
    elif status == "rejected":
        if not reason:
            raise ReplyBlockError(
                "status rejected requires non-empty reason",
                hint="add reason: <short explanation>",
            )
        if code is not None:
            raise ReplyBlockError("status rejected must not include code", hint="remove code")
        if engines:
            raise ReplyBlockError("status rejected must not include engines", hint="remove engines")
        if after is not None:
            raise ReplyBlockError("status rejected must not include after", hint="remove after")
        if children:
            raise ReplyBlockError("status rejected must not include children", hint="remove children")
    elif status == "wait_quota":
        if not engines:
            raise ReplyBlockError(
                "status wait_quota requires non-empty engines",
                hint="add engines: [claude] (or other known engine names)",
            )
        if reason is not None and not reason.strip():
            raise ReplyBlockError(
                "status wait_quota reason must be non-empty when present",
                hint="remove reason or add a short explanation",
            )
        if code is not None:
            raise ReplyBlockError("status wait_quota must not include code", hint="remove code")
        if children:
            raise ReplyBlockError("status wait_quota must not include children", hint="remove children")
        if after is not None:
            _validate_after_tz(after)
    elif status == "wait_slot":
        if not engines:
            raise ReplyBlockError(
                "status wait_slot requires non-empty engines",
                hint="add engines: [codex] (or other known engine names)",
            )
        if reason is not None and not reason.strip():
            raise ReplyBlockError(
                "status wait_slot reason must be non-empty when present",
                hint="remove reason or add a short explanation",
            )
        if code is not None:
            raise ReplyBlockError("status wait_slot must not include code", hint="remove code")
        if children:
            raise ReplyBlockError("status wait_slot must not include children", hint="remove children")
        if after is not None:
            raise ReplyBlockError("status wait_slot must not include after", hint="remove after")
    else:  # failed
        if not code or not _CODE_RE.match(code):
            raise ReplyBlockError(
                "status failed requires code matching SCREAMING_SNAKE",
                hint="add code: SCHEMA (uppercase letters, digits, underscores)",
            )
        if engines:
            raise ReplyBlockError("status failed must not include engines", hint="remove engines")
        if after is not None:
            raise ReplyBlockError("status failed must not include after", hint="remove after")
        if children:
            raise ReplyBlockError("status failed must not include children", hint="remove children")

    return ReplyBlock(
        status=status,
        reason=reason,
        code=code,
        engines=engines,
        after=after,
        children=children,
        problems=problems,
        skip_downstream=skip_downstream,
    )


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReplyBlockError(f"expected string, got {type(value).__name__}")
    return value


def _optional_bool(value: object) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ReplyBlockError(
            "skip_downstream must be true or false",
            hint="use skip_downstream: true",
        )
    return value


def _after_str(value: object) -> str | None:
    # Unquoted ISO 8601 is loaded by yaml.safe_load as datetime/date; keep it as text.
    if isinstance(value, datetime):
        return record_ts(value)
    if isinstance(value, date):
        return record_date(value)
    return _optional_str(value)


def _parse_engines(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ReplyBlockError("engines must be a list of engine names")
    names: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ReplyBlockError("engines entries must be non-empty strings")
        name = item.strip()
        if name not in seen:
            seen.add(name)
            names.append(name)
    return tuple(names)


def _parse_problems(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ReplyBlockError("problems must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ReplyBlockError("problems entries must be strings")
        if not item or not item.strip():
            raise ReplyBlockError("problems entries must be non-empty strings")
        out.append(item)
    return tuple(out)


def _parse_children(value: object) -> tuple[dict[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ReplyBlockError("children must be a list of mappings")
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ReplyBlockError("each child must be a mapping")
        out.append(dict(item))
    return tuple(out)


def _validate_after_tz(after: str) -> None:
    try:
        parsed = datetime.fromisoformat(after)
    except ValueError as exc:
        raise ReplyBlockError(f"invalid after datetime: {after}") from exc
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        raise ReplyBlockError(
            "after must be timezone-aware ISO 8601",
            hint="use after: 2026-01-01T00:00:00+00:00",
        )
