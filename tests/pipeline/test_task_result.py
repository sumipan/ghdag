"""Structured task result reading — Issue #9704."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from ghdag.core.vocabulary import PIPELINE_REPLY_BLOCK_FAILED
from ghdag.pipeline.task_result import OUTPUT_TAIL_MAX_LEN, read_result, wait_result

UUID = "14036ae7-f47f-4669-8a80-679a5e87c147"
TS = "20260510194041"
ENGINE = "claude"


def _result_name(ts: str, engine: str, uuid: str) -> str:
    return f"{ts}-{engine}-result-{uuid}.md"


def _final_name(ts: str, engine: str, uuid: str) -> str:
    return f"{ts}-{engine}-final-{uuid}.md"


@pytest.fixture
def job_dirs(tmp_path: Path) -> tuple[Path, Path]:
    jobs_dir = tmp_path / "jobs"
    exec_done_dir = jobs_dir / "done"
    jobs_dir.mkdir()
    exec_done_dir.mkdir()
    return exec_done_dir, jobs_dir


def _write_done(exec_done_dir: Path, uuid: str, first_line: str) -> None:
    (exec_done_dir / uuid).write_text(f"{first_line}\n", encoding="utf-8")


def _write_result(jobs_dir: Path, content: str) -> None:
    (jobs_dir / _result_name(TS, ENGINE, UUID)).write_text(content, encoding="utf-8")


def _stderr_dir(exec_done_dir: Path) -> Path:
    path = exec_done_dir.parent / "stderr" / UUID
    path.mkdir(parents=True)
    return path


class TestReadResultSuccess:
    def test_success_with_reply_block(self, job_dirs: tuple[Path, Path]) -> None:
        """Issue #9704 AC5."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "0")
        _write_result(jobs_dir, "body\n\n```ghdag\nstatus: ok\n```\n")
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.outcome == "success"
        assert result.done == "0"
        assert result.body == "body"
        assert result.reply is not None
        assert result.reply.status == "ok"
        assert result.output_tail == ""
        assert result.stderr_path is None
        assert result.final_body == "body"


class TestReadResultFinalBody:
    def test_success_uses_final_artifact_when_present(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Refs #10278 — success with canonical final artifact."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "0")
        _write_result(
            jobs_dir,
            "intro\n\nclosing\n\n```ghdag\nstatus: ok\n```\n",
        )
        (jobs_dir / _final_name(TS, ENGINE, UUID)).write_text(
            "closing\n\n```ghdag\nstatus: ok\n```\n",
            encoding="utf-8",
        )
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.body == "intro\n\nclosing"
        assert result.final_body == "closing"
        assert result.reply is not None
        assert result.reply.status == "ok"

    def test_success_falls_back_to_body_without_final_artifact(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Refs #10278 — missing final artifact."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "0")
        _write_result(jobs_dir, "only-body")
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.final_body == result.body == "only-body"

    def test_non_success_ignores_final_artifact(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Refs #10278 — failure outcome must not read final artifact."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "1")
        _write_result(jobs_dir, "fail-body")
        (jobs_dir / _final_name(TS, ENGINE, UUID)).write_text(
            "final-only",
            encoding="utf-8",
        )
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.outcome == "failed_exit"
        assert result.final_body == "fail-body"


class TestReadResultPending:
    def test_without_done_marker_returns_none(self, job_dirs: tuple[Path, Path]) -> None:
        """Issue #9704 AC6."""
        exec_done_dir, jobs_dir = job_dirs
        assert read_result(exec_done_dir, jobs_dir, UUID) is None


class TestReadResultFailedExit:
    def test_failed_exit_tail_from_result_body(self, job_dirs: tuple[Path, Path]) -> None:
        """Issue #9704 AC7."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "2")
        _write_result(jobs_dir, "boom\nEXIT_CODE: 2\n")
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.outcome == "failed_exit"
        assert result.done == "2"
        assert result.output_tail.endswith("EXIT_CODE: 2")

    def test_output_tail_is_suffix_when_body_exceeds_limit(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Issue #9704 AC8."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "1")
        payload = "x" * (OUTPUT_TAIL_MAX_LEN + 50)
        _write_result(jobs_dir, payload)
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert len(result.output_tail) == OUTPUT_TAIL_MAX_LEN
        assert result.output_tail == payload[-OUTPUT_TAIL_MAX_LEN:]


class TestReadResultStderr:
    def test_stderr_path_prefers_newest_log_file(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Issue #9704 AC9."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "1")
        _write_result(jobs_dir, "fail")
        stderr_dir = _stderr_dir(exec_done_dir)
        older = stderr_dir / "20260101000000-r1.log"
        newer = stderr_dir / "20260102000000-r2.log"
        tmp = stderr_dir / ".tmp-partial.log"
        older.write_text("old", encoding="utf-8")
        newer.write_text("new", encoding="utf-8")
        tmp.write_text("tmp", encoding="utf-8")
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.stderr_path == str(newer)

    def test_output_tail_from_stderr_when_result_missing(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Issue #9704 AC10."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "1")
        stderr_dir = _stderr_dir(exec_done_dir)
        log = stderr_dir / "20260101000000-r1.log"
        log.write_text("stderr-line\n", encoding="utf-8")
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.body == ""
        assert result.output_tail.endswith("stderr-line")


class TestReadResultInvalidReply:
    def test_invalid_reply_block_strips_fence_from_body(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Issue #9796 AC1."""
        exec_done_dir, jobs_dir = job_dirs
        marker = f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"
        _write_done(exec_done_dir, UUID, marker)
        _write_result(
            jobs_dir,
            "summary\n\n```ghdag\nstatus: [broken\n```\n",
        )
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.outcome == "other"
        assert result.reply is None
        assert result.body == "summary"
        assert result.output_tail == "summary"

    def test_unclosed_reply_fence_leaves_full_body(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Issue #9796 AC3."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "0")
        _write_result(jobs_dir, "summary\n```ghdag\nstatus: ok\n")
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.body == "summary\n```ghdag\nstatus: ok"
        assert result.reply is None

    def test_invalid_reply_only_uses_stderr_for_output_tail(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Issue #9796 AC4."""
        exec_done_dir, jobs_dir = job_dirs
        marker = f"PIPELINE_FAILED:{PIPELINE_REPLY_BLOCK_FAILED}"
        _write_done(exec_done_dir, UUID, marker)
        _write_result(jobs_dir, "```ghdag\nstatus: nope\n```\n")
        stderr_dir = _stderr_dir(exec_done_dir)
        (stderr_dir / "20260101000000-r1.log").write_text(
            "stderr-line\n", encoding="utf-8"
        )
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.body == ""
        assert result.reply is None
        assert result.output_tail == "stderr-line"


class TestWaitResult:
    def test_matches_read_result_when_done_exists(
        self, job_dirs: tuple[Path, Path]
    ) -> None:
        """Issue #9704 AC12."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "0")
        _write_result(jobs_dir, "done-body")
        expected = read_result(exec_done_dir, jobs_dir, UUID)
        actual = wait_result(exec_done_dir, jobs_dir, UUID, timeout=0)
        assert actual == expected

    def test_polls_until_done_marker_appears(self, job_dirs: tuple[Path, Path]) -> None:
        """Issue #9720 AC7 — wait_result returns once the done marker appears."""
        exec_done_dir, jobs_dir = job_dirs
        done_path = exec_done_dir / UUID
        _write_result(jobs_dir, "done-body")

        def create_done_on_poll(_seconds: float) -> None:
            done_path.write_text("0\n", encoding="utf-8")

        with patch("ghdag.pipeline.task_result.time.sleep", side_effect=create_done_on_poll):
            result = wait_result(exec_done_dir, jobs_dir, UUID, timeout=2.0)
        assert result.done == "0"
        assert result.outcome == "success"

    def test_resumed_success_is_reported(self, job_dirs: tuple[Path, Path]) -> None:
        """Refs #10306 AC1 — successful resume is visible on TaskResult."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "0")
        _write_result(jobs_dir, "ok")
        sessions = jobs_dir / ".sessions"
        sessions.mkdir()
        (sessions / f"{UUID}.json").write_text(
            '{"engine":"claude","session_id":"s","resumed":true}',
            encoding="utf-8",
        )
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.resumed is True

    def test_fresh_success_reports_not_resumed(self, job_dirs: tuple[Path, Path]) -> None:
        """Refs #10306 AC2 — fresh session success leaves resumed false."""
        exec_done_dir, jobs_dir = job_dirs
        _write_done(exec_done_dir, UUID, "0")
        _write_result(jobs_dir, "ok")
        sessions = jobs_dir / ".sessions"
        sessions.mkdir()
        (sessions / f"{UUID}.json").write_text(
            '{"engine":"claude","session_id":"s","resumed":false}',
            encoding="utf-8",
        )
        result = read_result(exec_done_dir, jobs_dir, UUID)
        assert result is not None
        assert result.resumed is False

    def test_timeout_when_done_missing(self, job_dirs: tuple[Path, Path]) -> None:
        """Issue #9704 AC13 / #9720 AC8."""
        exec_done_dir, jobs_dir = job_dirs
        monotonic_values = iter([0.0, 1.0])
        with (
            patch(
                "ghdag.pipeline.task_result.time.monotonic",
                side_effect=lambda: next(monotonic_values),
            ),
            patch("ghdag.pipeline.task_result.time.sleep"),
            pytest.raises(TimeoutError, match=UUID),
        ):
            wait_result(exec_done_dir, jobs_dir, UUID, timeout=0.5)
