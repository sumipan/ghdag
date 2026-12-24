import pytest

from ghdag.core.reply_block import ReplyBlockError, parse_reply_block, split_reply_block

OPEN = "```ghdag\nstatus: ok\n"
VALID = "```ghdag\nstatus: ok\n```\n"
INVALID = "```ghdag\nbogus_key: 1\n```\n"


def test_closed_then_unclosed():
    text = "intro\n" + VALID + "middle\n" + OPEN
    rest, block = split_reply_block(text)
    assert block is not None and block.status == "ok"
    assert rest == "intro\nmiddle\n" + OPEN
    assert block == parse_reply_block(text)


def test_invalid_closed_then_unclosed():
    text = "intro\n" + INVALID + "tail\n" + OPEN
    with pytest.raises(ReplyBlockError) as ei:
        split_reply_block(text)
    assert ei.value.remainder == "intro\ntail\n" + OPEN


def test_invalid_closed_alone():
    with pytest.raises(ReplyBlockError) as ei:
        split_reply_block("intro\n" + INVALID)
    assert ei.value.remainder == "intro\n"


def test_only_unclosed():
    assert split_reply_block(OPEN) == (OPEN, None)


def test_closed_alone():
    rest, block = split_reply_block("intro\n" + VALID)
    assert rest == "intro\n"
    assert block is not None and block.status == "ok"


def test_remainder_default_none():
    assert ReplyBlockError("x").remainder is None
