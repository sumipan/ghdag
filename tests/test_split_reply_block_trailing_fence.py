import pytest

from ghdag.core.reply_block import ReplyBlockError, parse_reply_block, split_reply_block

OPEN = "```ghdag\nstatus: ok\n"
VALID = "```ghdag\nstatus: ok\n```\n"
INVALID = "```ghdag\nbogus_key: 1\n```\n"


@pytest.mark.parametrize(
    "text",
    [
        "intro\n" + VALID + "middle\n" + OPEN,
        "intro\n" + INVALID + "tail\n" + OPEN,
        OPEN,
    ],
    ids=["closed-then-open", "invalid-then-open", "only-open"],
)
def test_open_trailing_fence_raises(text):
    with pytest.raises(ReplyBlockError) as ei:
        split_reply_block(text)
    assert ei.value.remainder == text
    with pytest.raises(ReplyBlockError):
        parse_reply_block(text)


def test_invalid_closed_alone():
    with pytest.raises(ReplyBlockError) as ei:
        split_reply_block("intro\n" + INVALID)
    assert ei.value.remainder == "intro\n"


def test_closed_alone():
    rest, block = split_reply_block("intro\n" + VALID)
    assert rest == "intro\n"
    assert block is not None and block.status == "ok"


def test_remainder_default_none():
    assert ReplyBlockError("x").remainder is None
