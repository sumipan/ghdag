"""Tests for ghdag.dag.pipeline_status_from_reply_block and related exports."""

from __future__ import annotations

import ghdag.dag
from ghdag.core.reply_block import ReplyBlock
from ghdag.core.vocabulary import PIPELINE_WAIT_QUOTA, PIPELINE_WAIT_SLOT
from ghdag.dag import pipeline_status_from_reply_block


def test_pipeline_status_from_reply_block_mapping() -> None:
    assert pipeline_status_from_reply_block(
        ReplyBlock(status="ok", code="DESIGN_DONE"),
    ) == "DESIGN_DONE"
    assert pipeline_status_from_reply_block(ReplyBlock(status="ok")) is None
    assert (
        pipeline_status_from_reply_block(ReplyBlock(status="rejected", reason="x"))
        is None
    )
    assert (
        pipeline_status_from_reply_block(ReplyBlock(status="wait_quota"))
        == PIPELINE_WAIT_QUOTA
    )
    assert (
        pipeline_status_from_reply_block(ReplyBlock(status="wait_slot"))
        == PIPELINE_WAIT_SLOT
    )
    assert (
        pipeline_status_from_reply_block(
            ReplyBlock(status="failed", code="VERIFY_FAILED"),
        )
        == "VERIFY_FAILED"
    )
    assert (
        pipeline_status_from_reply_block(ReplyBlock(status="failed", code="VERIFY"))
        == "VERIFY_FAILED"
    )
    assert (
        pipeline_status_from_reply_block(ReplyBlock(status="failed")) == "REPLY_FAILED"
    )


def test_exports_and_alias() -> None:
    assert "pipeline_status_from_reply_block" in ghdag.dag.__all__
    assert "PIPELINE_WAIT_SLOT" in ghdag.dag.__all__
    assert ghdag.dag.PIPELINE_WAIT_SLOT is PIPELINE_WAIT_SLOT
    from ghdag.dag import PIPELINE_WAIT_SLOT as exported_wait_slot

    assert exported_wait_slot is PIPELINE_WAIT_SLOT
    assert (
        ghdag.dag.pipeline_status_from_reply_block
        is ghdag.dag._util._pipeline_status_from_block
    )