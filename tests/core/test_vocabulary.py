"""Snapshot tests for ghdag.core.vocabulary shared markers and regexes."""

from __future__ import annotations

from ghdag.core.vocabulary import (
    DONE_DEP_FAILED,
    DONE_EMPTY_RESULT,
    DONE_ENGINE_ENV_ERROR,
    DONE_FANOUT_CHILD_FAILED,
    DONE_FANOUT_PARSE_FAILED,
    DONE_ORPHAN_ARCHIVED,
    DONE_ORPHANED_ON_RESTART,
    DONE_PIPELINE_FAILED_PREFIX,
    DONE_REJECTED,
    DONE_REJECTED_FINAL,
    DONE_SKIPPED_MISSING_INPUT,
    DONE_SUCCESS,
    DONE_TIMEOUT,
    DONE_UNKNOWN_FAILURE,
    FANOUT_SEPARATOR,
    PIPELINE_REPLY_BLOCK_FAILED,
    QUEUE_FILE_RE,
    REPLY_BLOCK_INFO,
    REPLY_STATUS_VALUES,
)


class TestDoneMarkers:
    def test_done_success(self) -> None:
        assert DONE_SUCCESS == "0"

    def test_done_rejected(self) -> None:
        assert DONE_REJECTED == "REJECTED"

    def test_done_rejected_final(self) -> None:
        assert DONE_REJECTED_FINAL == "REJECTED_FINAL"

    def test_done_timeout(self) -> None:
        assert DONE_TIMEOUT == "TIMEOUT"

    def test_done_dep_failed(self) -> None:
        assert DONE_DEP_FAILED == "DEP_FAILED"

    def test_done_empty_result(self) -> None:
        assert DONE_EMPTY_RESULT == "EMPTY_RESULT"

    def test_done_engine_environment_error(self) -> None:
        assert DONE_ENGINE_ENV_ERROR == "ENGINE_ENVIRONMENT_ERROR"

    def test_done_pipeline_failed_prefix(self) -> None:
        assert DONE_PIPELINE_FAILED_PREFIX == "PIPELINE_FAILED:"

    def test_done_fanout_child_failed(self) -> None:
        assert DONE_FANOUT_CHILD_FAILED == "FANOUT_CHILD_FAILED"

    def test_done_fanout_parse_failed(self) -> None:
        assert DONE_FANOUT_PARSE_FAILED == "FANOUT_PARSE_FAILED"

    def test_done_skipped_missing_input(self) -> None:
        assert DONE_SKIPPED_MISSING_INPUT == "SKIPPED_MISSING_INPUT"

    def test_done_unknown_failure(self) -> None:
        assert DONE_UNKNOWN_FAILURE == "UNKNOWN_FAILURE"

    def test_done_orphan_archived(self) -> None:
        assert DONE_ORPHAN_ARCHIVED == "ORPHAN_ARCHIVED"

    def test_done_orphaned_on_restart(self) -> None:
        assert DONE_ORPHANED_ON_RESTART == "ORPHANED_ON_RESTART"


class TestQueueFileRe:
    def test_matches_canonical_name(self) -> None:
        name = "20260831120000-claude-order-12345678-1234-1234-1234-123456789abc.md"
        m = QUEUE_FILE_RE.match(name)
        assert m is not None
        assert m.group(1) == "20260831120000"
        assert m.group(2) == "claude"
        assert m.group(3) == "order"
        assert m.group(4) == "12345678-1234-1234-1234-123456789abc"

    def test_matches_result_stderr_and_final(self) -> None:
        for kind in ("result", "final", "stderr"):
            name = f"20260831120000-gemini-{kind}-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.md"
            assert QUEUE_FILE_RE.match(name) is not None

    def test_canonical_final_path_for_result(self) -> None:
        from pathlib import Path

        from ghdag.core.vocabulary import canonical_final_path_for_result

        result = Path(
            "jobs/20260831120000-cursor-result-12345678-1234-1234-1234-123456789abc.md"
        )
        final_path = canonical_final_path_for_result(result)
        assert final_path == Path(
            "jobs/20260831120000-cursor-final-12345678-1234-1234-1234-123456789abc.md"
        )

    def test_rejects_invalid_names(self) -> None:
        assert QUEUE_FILE_RE.match("not-a-queue-file.md") is None
        assert QUEUE_FILE_RE.match("20260831120000-claude-order-not-a-uuid.md") is None
        assert QUEUE_FILE_RE.match("short-claude-order-12345678-1234-1234-1234-123456789abc.md") is None


class TestReplyBlockVocabulary:
    def test_reply_block_info(self) -> None:
        assert REPLY_BLOCK_INFO == "ghdag"

    def test_pipeline_reply_block_failed(self) -> None:
        assert PIPELINE_REPLY_BLOCK_FAILED == "REPLY_BLOCK_FAILED"

    def test_reply_status_values(self) -> None:
        assert REPLY_STATUS_VALUES == (
            "ok",
            "rejected",
            "wait_quota",
            "wait_slot",
            "failed",
        )

    def test_pipeline_wait_slot_statuses(self) -> None:
        from ghdag.core.vocabulary import PIPELINE_WAIT_SLOT, PIPELINE_WAIT_SLOT_INVALID

        assert PIPELINE_WAIT_SLOT == "WAIT_SLOT"
        assert PIPELINE_WAIT_SLOT_INVALID == "WAIT_SLOT_INVALID"


class TestFanoutVocabulary:
    def test_fanout_separator(self) -> None:
        assert FANOUT_SEPARATOR == "--fo--"
