"""Reply-block parsing: fence selection, rejected field combinations, value types."""

from __future__ import annotations

import pytest

from ghdag.core.reply_block import (
    ReplyBlockError,
    find_reply_block,
    parse_reply_block,
    split_reply_block,
)
from ghdag.core.vocabulary import REPLY_BLOCK_INFO, REPLY_STATUS_VALUES

TICKS = "`" * 3


def _fenced(body: str, info: str = REPLY_BLOCK_INFO) -> str:
    return f"{TICKS}{info}\n{body}\n{TICKS}\n"


# 1. Which fence is read ----------------------------------------------------


def test_last_of_two_closed_fences_is_read_and_removed() -> None:
    first = _fenced("status: ok\ncode: FIRST_DONE")
    second = _fenced("status: ok\ncode: SECOND_DONE")
    text = f"intro\n{first}middle\n{second}tail\n"
    block = parse_reply_block(text)
    assert block is not None and block.code == "SECOND_DONE"
    remainder, split = split_reply_block(text)
    assert split == block
    assert remainder == f"intro\n{first}middle\ntail\n"


def test_reply_fence_inside_generic_fence_is_ignored() -> None:
    text = _fenced(_fenced("status: ok"), info="markdown")
    assert find_reply_block(text) is None
    assert parse_reply_block(text) is None


def test_reply_fence_after_generic_text_fence_is_read() -> None:
    text = _fenced("just text", info="text") + _fenced("status: ok")
    block = parse_reply_block(text)
    assert block is not None and block.status == "ok"


def test_top_level_reply_fence_after_nested_one_is_read() -> None:
    text = _fenced(_fenced("status: failed\ncode: NESTED"), info="markdown") + _fenced(
        "status: ok"
    )
    block = parse_reply_block(text)
    assert block is not None and block.status == "ok"


def test_reply_fence_after_generic_fence_with_unclosed_inner_opener_is_read() -> None:
    text = (
        TICKS + "markdown\n" + TICKS + "python\nx = 1\n" + TICKS + "\n"
    ) + _fenced("status: ok\ncode: AFTER")
    block = parse_reply_block(text)
    assert block is not None and block.code == "AFTER"
    remainder, split = split_reply_block(text)
    assert split is not None and split.code == "AFTER"
    assert REPLY_BLOCK_INFO not in remainder


def test_split_remainder_keeps_generic_fence_with_nested_reply() -> None:
    outer = _fenced(_fenced("status: failed\ncode: NESTED"), info="markdown")
    text = outer + _fenced("status: ok")
    remainder, block = split_reply_block(text)
    assert remainder == outer
    assert block is not None and block.status == "ok"


# 2. Body-level errors ------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "status: [unclosed",
        "- status\n- ok",
        "just a string",
        "status: ok\nbogus: 1",
        "code: SOMETHING",
        "status: bogus",
        "status: 1",
        "status: [ok]",
    ],
    ids=[
        "bad-yaml",
        "list",
        "string",
        "unknown-key",
        "no-status",
        "unknown-status",
        "numeric-status",
        "list-status",
    ],
)
def test_body_level_errors(body: str) -> None:
    with pytest.raises(ReplyBlockError) as info:
        parse_reply_block(_fenced(body))
    assert info.value.code == ReplyBlockError.code


def test_non_string_key_is_reported() -> None:
    with pytest.raises(ReplyBlockError, match="unknown key"):
        parse_reply_block(_fenced("status: ok\n1: x"))


def test_non_string_key_mixed_with_unknown_string_key() -> None:
    with pytest.raises(ReplyBlockError) as info:
        parse_reply_block(_fenced("status: ok\non: x\nbogus: y"))
    assert "True" in str(info.value) and "bogus" in str(info.value)


def test_impossible_date_is_reported() -> None:
    with pytest.raises(ReplyBlockError, match="invalid YAML"):
        parse_reply_block(_fenced("status: wait_quota\nengines: [a]\nafter: 2026-13-45"))


def test_open_fence_inside_never_closed_generic_fence_is_ignored() -> None:
    text = f"{TICKS}markdown\n{TICKS}{REPLY_BLOCK_INFO}\nstatus: ok\n"
    assert parse_reply_block(text) is None
    assert split_reply_block(text) == (text, None)


# 3. Field rules per status -------------------------------------------------

_RULES = [
    ("ok", "engines: [a]"),
    ("ok", "after: '2026-01-01T00:00:00+00:00'"),
    ("ok", "code: DONE\nchildren:\n  - {a: 1}"),
    ("ok", "code: lower_case"),
    ("ok", "code: 1BAD"),
    ("ok", "code: IMPL_FAILED"),
    ("rejected", ""),
    ("rejected", "reason: ''"),
    ("rejected", "reason: r\ncode: X"),
    ("rejected", "reason: r\nengines: [a]"),
    ("rejected", "reason: r\nafter: '2026-01-01T00:00:00+00:00'"),
    ("rejected", "reason: r\nchildren:\n  - {a: 1}"),
    ("wait_quota", ""),
    ("wait_quota", "engines: [a]\nreason: '  '"),
    ("wait_quota", "engines: [a]\ncode: X"),
    ("wait_quota", "engines: [a]\nchildren:\n  - {a: 1}"),
    ("wait_quota", "engines: [a]\nafter: 2026-01-01T00:00:00"),
    ("wait_slot", ""),
    ("wait_slot", "engines: [a]\nreason: '  '"),
    ("wait_slot", "engines: [a]\ncode: X"),
    ("wait_slot", "engines: [a]\nchildren:\n  - {a: 1}"),
    ("wait_slot", "engines: [a]\nafter: '2026-01-01T00:00:00+00:00'"),
    ("failed", ""),
    ("failed", "code: lower"),
    ("failed", "code: X\nengines: [a]"),
    ("failed", "code: X\nafter: '2026-01-01T00:00:00+00:00'"),
    ("failed", "code: X\nchildren:\n  - {a: 1}"),
    ("ok", "problems: [p]"),
    ("rejected", "reason: r\nproblems: [p]"),
    ("wait_quota", "engines: [a]\nproblems: [p]"),
    ("wait_slot", "engines: [a]\nproblems: [p]"),
]


def test_every_status_has_rejection_cases() -> None:
    assert {status for status, _ in _RULES} == set(REPLY_STATUS_VALUES)


@pytest.mark.parametrize("status,extra", _RULES)
def test_field_rules_per_status(status: str, extra: str) -> None:
    body = f"status: {status}" + (f"\n{extra}" if extra else "")
    with pytest.raises(ReplyBlockError) as info:
        parse_reply_block(_fenced(body))
    assert info.value.code == ReplyBlockError.code


def test_failed_accepts_problems() -> None:
    block = parse_reply_block(_fenced("status: failed\ncode: X\nproblems: [p]"))
    assert block is not None and block.problems == ("p",)


# 4. Value types ------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "status: rejected\nreason: 5",
        "status: wait_slot\nengines: claude",
        "status: wait_slot\nengines: [1]",
        "status: wait_slot\nengines: ['']",
        "status: wait_slot\nengines: ['  ']",
        "status: failed\ncode: X\nproblems: oops",
        "status: failed\ncode: X\nproblems: [1]",
        "status: failed\ncode: X\nproblems: ['']",
        "status: failed\ncode: X\nproblems: ['  ']",
        "status: ok\nchildren: {a: 1}",
        "status: ok\nchildren: [plain]",
    ],
)
def test_value_types_refused(body: str) -> None:
    with pytest.raises(ReplyBlockError) as info:
        parse_reply_block(_fenced(body))
    assert info.value.code == ReplyBlockError.code


def test_lists_come_back_as_ordered_tuples() -> None:
    failed = parse_reply_block(_fenced("status: failed\ncode: X\nproblems: [z, a, m]"))
    assert failed is not None and failed.problems == ("z", "a", "m")

    wait = parse_reply_block(_fenced("status: wait_slot\nengines: [b, a, b]"))
    assert wait is not None and wait.engines == ("b", "a")

    ok = parse_reply_block(_fenced("status: ok\nchildren:\n  - {n: 2}\n  - {n: 1}"))
    assert ok is not None and ok.children == ({"n": 2}, {"n": 1})
