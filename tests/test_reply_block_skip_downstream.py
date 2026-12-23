"""Reply-block parsing of the skip_downstream signal."""

from __future__ import annotations

import pytest

from ghdag.core.reply_block import ReplyBlock, ReplyBlockError, parse_reply_block


def _fenced(body: str) -> str:
    return f"Some prose before the block.\n\n```ghdag\n{body}\n```\n"


def test_ok_with_skip_downstream_and_reason() -> None:
    block = parse_reply_block(
        _fenced("status: ok\nskip_downstream: true\nreason: no new items to process")
    )
    assert block == ReplyBlock(
        status="ok", reason="no new items to process", skip_downstream=True
    )


def test_skip_downstream_defaults_to_false() -> None:
    block = parse_reply_block(_fenced("status: ok"))
    assert block is not None
    assert block.skip_downstream is False


def test_skip_downstream_false_is_same_as_absent() -> None:
    block = parse_reply_block(_fenced("status: ok\nskip_downstream: false"))
    assert block == ReplyBlock(status="ok")


def test_leading_non_key_lines_are_stripped_before_skip_downstream() -> None:
    block = parse_reply_block(
        _fenced("note line\nskip_downstream: true\nstatus: ok\nreason: idle")
    )
    assert block is not None
    assert block.skip_downstream is True
    assert block.reason == "idle"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            "status: ok\nskip_downstream: true",
            "status ok with skip_downstream requires non-empty reason",
        ),
        (
            "status: ok\nskip_downstream: true\nreason: '   '",
            "status ok with skip_downstream requires non-empty reason",
        ),
        (
            "status: ok\nskip_downstream: true\nreason: idle\nchildren:\n  - id: a\n    prompt: do a",
            "skip_downstream cannot be combined with children",
        ),
        (
            "status: ok\nskip_downstream: true\nreason: idle\ncode: IMPL_DONE",
            "skip_downstream cannot be combined with code",
        ),
        (
            "status: ok\nskip_downstream: yes please\nreason: idle",
            "skip_downstream must be true or false",
        ),
        (
            "status: ok\nskip_downstream: 1\nreason: idle",
            "skip_downstream must be true or false",
        ),
        (
            "status: rejected\nskip_downstream: true\nreason: idle",
            "skip_downstream is only allowed when status is ok",
        ),
        (
            "status: wait_quota\nskip_downstream: true\nengines: [claude]",
            "skip_downstream is only allowed when status is ok",
        ),
        (
            "status: wait_slot\nskip_downstream: true\nengines: [codex]",
            "skip_downstream is only allowed when status is ok",
        ),
        (
            "status: failed\nskip_downstream: true\ncode: SCHEMA",
            "skip_downstream is only allowed when status is ok",
        ),
    ],
)
def test_invalid_skip_downstream_combinations(body: str, message: str) -> None:
    with pytest.raises(ReplyBlockError) as ei:
        parse_reply_block(_fenced(body))
    assert ei.value.message == message
    assert ei.value.hint


@pytest.mark.parametrize(
    "body",
    [
        "status: ok\nreason: idle",
        "status: ok\nskip_downstream: false\nreason: idle",
    ],
)
def test_ok_with_reason_without_signal_still_rejected(body: str) -> None:
    with pytest.raises(ReplyBlockError) as ei:
        parse_reply_block(_fenced(body))
    assert ei.value.message == "status ok must not include reason"
    assert ei.value.hint == "remove reason"
