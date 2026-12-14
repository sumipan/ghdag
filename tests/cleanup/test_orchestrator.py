"""Tests for ghdag.cleanup — AC1–AC10 and Issue-856 fix coverage."""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
from ghdag_cleanup_conftest_helpers import (
    TS,
    UUID_A,
    UUID_B,
    UUID_C,
    _make_done_flag,
    _make_exec_jsonl,
    _make_queue_files,
    _set_mtime,
    _setup_dirs,
)

from ghdag.cleanup.orchestrator import cleanup_queue


class TestDryRun:
    def test_dry_run_outputs_to_stdout(self, tmp_path, capsys):
        queue_dir, archive_dir, done_dir, exec_md = _setup_dirs(tmp_path)
        order, _ = _make_queue_files(queue_dir, UUID_A)
        _set_mtime(order, days_ago=2)
        _make_done_flag(done_dir, UUID_A)
        _make_exec_jsonl(exec_md, [UUID_A])

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_md,
            cutoff_days=1,
            dry_run=True,
        )

        out = capsys.readouterr().out
        assert "[dry]" in out


class TestQueueDirMissing:
    def test_missing_queue_dir_exits_1(self, tmp_path, capsys):
        queue_dir = tmp_path / "nonexistent_queue"
        archive_dir = tmp_path / "jobs" / "archive"
        done_dir = tmp_path / "jobs" / "done"
        exec_md = tmp_path / "exec.jsonl"
        archive_dir.mkdir(parents=True)
        done_dir.mkdir(parents=True)

        with pytest.raises(SystemExit) as exc:
            cleanup_queue(
                queue_dir=queue_dir,
                archive_dir=archive_dir,
                done_dir=done_dir,
                exec_jsonl=exec_md,
            )
        assert exc.value.code == 1
        assert capsys.readouterr().err != ""


# ---------------------------------------------------------------------------
# AC7: zero matching files
# ---------------------------------------------------------------------------


class TestAutoRepairFalse:
    def test_case_d_no_done_marker_created(self, tmp_path):
        """auto_repair=False: Case D → done marker is not created"""
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        order, _ = _make_queue_files(queue_dir, UUID_A)
        _set_mtime(order, days_ago=10)
        _make_exec_jsonl(exec_jsonl, [UUID_A])

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            orphan_days=7,
            auto_repair=False,
        )

        assert not (done_dir / UUID_A).exists()

    def test_case_f_no_prune_detected_dead(self, tmp_path, capsys):
        """auto_repair=False: Case F dead entry is detect-only, no exec line delete, detected_dead=1"""
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        _make_exec_jsonl(exec_jsonl, [UUID_B])

        res = cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            auto_repair=False,
        )

        assert res.detected_dead == 1
        assert res.pruned_exec == 0
        assert UUID_B in exec_jsonl.read_text()

    def test_auto_repair_true_case_f_prunes(self, tmp_path):
        """auto_repair=True: Case F → exec line deleted as before"""
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        _make_exec_jsonl(exec_jsonl, [UUID_B])

        res = cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            auto_repair=True,
        )

        assert res.pruned_exec == 1
        assert res.detected_dead == 0
        assert UUID_B not in exec_jsonl.read_text()


# ---------------------------------------------------------------------------
# #9993: steps in the redo range of an unfinished check step are kept
# ---------------------------------------------------------------------------


def _write_exec_records(exec_jsonl, records: list[dict]) -> None:
    import json

    exec_jsonl.write_text(
        "".join(json.dumps({"command": "true", **rec}) + "\n" for rec in records),
        encoding="utf-8",
    )


def _exec_uuids(exec_jsonl) -> set[str]:
    import json

    return {json.loads(line)["uuid"] for line in exec_jsonl.read_text().splitlines() if line}


def _redo_records(step_uuid: str, check_uuid: str) -> list[dict]:
    return [
        {"uuid": step_uuid, "annotations": {}},
        {"uuid": check_uuid, "annotations": {"redo": {"max": 2, "range": [step_uuid, check_uuid]}}},
    ]


class TestRedoRangeProtection:
    def test_redo_step_kept_until_check_step_done(self, tmp_path):
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        order_a, result_a = _make_queue_files(queue_dir, UUID_A)
        _set_mtime(order_a, days_ago=2)
        _set_mtime(result_a, days_ago=2)
        _make_queue_files(queue_dir, UUID_B, make_result=False)
        _make_done_flag(done_dir, UUID_A)
        _write_exec_records(exec_jsonl, _redo_records(UUID_A, UUID_B))
        kwargs = dict(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            cutoff_days=1,
        )

        cleanup_queue(**kwargs)

        assert UUID_A in _exec_uuids(exec_jsonl)
        assert order_a.exists()
        assert result_a.exists()

        _make_done_flag(done_dir, UUID_B)
        cleanup_queue(**kwargs)

        assert UUID_A not in _exec_uuids(exec_jsonl)
        assert not order_a.exists()
        assert not result_a.exists()

    def test_old_order_and_prev_result_survive_all_phases(self, tmp_path):
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        order_a, result_a = _make_queue_files(queue_dir, UUID_A, make_result=False)
        prev = queue_dir / f"{TS}-claude-result-{UUID_A}.md.prev-20260101000000"
        prev.write_text("previous result")
        _set_mtime(order_a, days_ago=8)
        _set_mtime(prev, days_ago=8)
        _make_queue_files(queue_dir, UUID_B, make_result=False)
        _write_exec_records(exec_jsonl, _redo_records(UUID_A, UUID_B))

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            orphan_days=7,
            auto_repair=True,
        )

        assert order_a.exists()
        assert prev.exists()
        assert UUID_A in _exec_uuids(exec_jsonl)
        assert not (done_dir / UUID_A).exists()

    def test_redo_step_without_exec_line_is_not_swept(self, tmp_path):
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        order_a, _ = _make_queue_files(queue_dir, UUID_A, make_result=False)
        _set_mtime(order_a, days_ago=8)
        _make_queue_files(queue_dir, UUID_B, make_result=False)
        _write_exec_records(
            exec_jsonl, [{"uuid": UUID_B, "annotations": {"redo": {"max": 2, "range": [UUID_A, UUID_B]}}}]
        )

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            orphan_days=7,
        )

        assert order_a.exists()
        assert not (done_dir / UUID_A).exists()


class TestRedoStateCleanup:
    def test_state_of_check_step_without_exec_line_is_removed(self, tmp_path):
        from ghdag.io import redo_state

        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        _make_queue_files(queue_dir, UUID_B, make_result=False)
        _write_exec_records(exec_jsonl, _redo_records(UUID_A, UUID_B)[1:])
        state_dir = redo_state.state_dir(queue_dir)
        redo_state.write_state(state_dir, UUID_B, {"check": UUID_B, "steps": {UUID_A: {"attempt": 2}}})
        redo_state.write_state(state_dir, UUID_C, {"check": UUID_C, "steps": {UUID_A: {"attempt": 1}}})

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
        )

        assert redo_state.read_state(state_dir, UUID_B)["steps"] == {UUID_A: {"attempt": 2}}
        assert not any(UUID_C in p.name for p in state_dir.iterdir())

    def test_dry_run_keeps_stale_state(self, tmp_path):
        from ghdag.io import redo_state

        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        _write_exec_records(exec_jsonl, [])
        state_dir = redo_state.state_dir(queue_dir)
        redo_state.write_state(state_dir, UUID_C, {"check": UUID_C, "steps": {UUID_A: {"attempt": 1}}})

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            dry_run=True,
        )

        assert redo_state.read_state(state_dir, UUID_C)["steps"] == {UUID_A: {"attempt": 1}}
