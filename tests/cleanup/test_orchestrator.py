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
from ghdag.core.vocabulary import DONE_DEP_FAILED

UUID_M1 = "11111111-1111-1111-1111-111111111111"
UUID_RELEASE = "22222222-2222-2222-2222-222222222222"
UUID_P1 = "33333333-3333-3333-3333-333333333333"


def _failed_dag_exec_records(m1_uuid: str = UUID_M1, release_uuid: str = UUID_RELEASE) -> list[dict]:
    return [
        {
            "uuid": m1_uuid,
            "annotations": {"node_group": "issue-10112-example"},
        },
        {
            "uuid": release_uuid,
            "depends": [m1_uuid],
        },
    ]


def _write_failed_group_jobs(
    queue_dir,
    done_dir,
    exec_jsonl,
    *,
    days_ago: float,
    m1_uuid: str = UUID_M1,
    release_uuid: str = UUID_RELEASE,
):
    """m1 (exit 1) + release (DEP_FAILED), all queue files backdated."""
    order_m1, result_m1 = _make_queue_files(queue_dir, m1_uuid)
    order_rel, result_rel = _make_queue_files(queue_dir, release_uuid)
    for path in (order_m1, result_m1, order_rel, result_rel):
        assert path is not None
        _set_mtime(path, days_ago=days_ago)
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / m1_uuid).write_text("1", encoding="utf-8")
    (done_dir / release_uuid).write_text(DONE_DEP_FAILED, encoding="utf-8")
    _write_exec_records(exec_jsonl, _failed_dag_exec_records(m1_uuid, release_uuid))
    return order_m1, result_m1, order_rel, result_rel


def _write_unfinished_group_jobs(
    queue_dir,
    done_dir,
    exec_jsonl,
    *,
    days_ago: float,
    m1_uuid: str = UUID_M1,
    p1_uuid: str = UUID_P1,
):
    """M1 succeeded (done marker) + P1 depends on M1 with order only (no done marker)."""
    order_m1, result_m1 = _make_queue_files(queue_dir, m1_uuid)
    order_p1, _ = _make_queue_files(queue_dir, p1_uuid, make_result=False)
    for path in (order_m1, result_m1, order_p1):
        assert path is not None
        _set_mtime(path, days_ago=days_ago)
    _make_done_flag(done_dir, m1_uuid)
    _write_exec_records(
        exec_jsonl,
        [
            {"uuid": m1_uuid, "annotations": {"node_group": "issue-10289"}},
            {"uuid": p1_uuid, "depends": [m1_uuid]},
        ],
    )
    return order_m1, result_m1, order_p1


class TestStoppedGroupKept:
    def test_failed_group_kept_at_2_days(self, tmp_path):
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        order_m1, result_m1, order_rel, result_rel = _write_failed_group_jobs(
            queue_dir, done_dir, exec_jsonl, days_ago=2
        )

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            cutoff_days=1,
            orphan_days=7,
        )

        text = exec_jsonl.read_text()
        assert UUID_M1 in text
        assert UUID_RELEASE in text
        for path in (order_m1, result_m1, order_rel, result_rel):
            assert path.exists()

    def test_failed_group_cleaned_at_8_days(self, tmp_path):
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        _write_failed_group_jobs(queue_dir, done_dir, exec_jsonl, days_ago=8)

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            cutoff_days=1,
            orphan_days=7,
        )

        assert UUID_M1 not in exec_jsonl.read_text()
        assert UUID_RELEASE not in exec_jsonl.read_text()
        archived = list(archive_dir.rglob("*.md"))
        assert len(archived) == 4

    def test_succeeded_group_cleaned_at_2_days(self, tmp_path):
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        order_m1, result_m1 = _make_queue_files(queue_dir, UUID_M1)
        order_rel, result_rel = _make_queue_files(queue_dir, UUID_RELEASE)
        for path in (order_m1, result_m1, order_rel, result_rel):
            assert path is not None
            _set_mtime(path, days_ago=2)
        _make_done_flag(done_dir, UUID_M1)
        _make_done_flag(done_dir, UUID_RELEASE)
        _write_exec_records(
            exec_jsonl,
            [
                {"uuid": UUID_M1, "annotations": {"node_group": "g"}},
                {"uuid": UUID_RELEASE, "depends": [UUID_M1]},
            ],
        )

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            cutoff_days=1,
            orphan_days=7,
        )

        assert UUID_M1 not in exec_jsonl.read_text()
        assert UUID_RELEASE not in exec_jsonl.read_text()

    def test_unfinished_group_success_row_kept_at_2_days(self, tmp_path):
        """#10289 AC1: success row in a group with unfinished step survives cutoff_days cleanup."""
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        order_m1, result_m1, order_p1 = _write_unfinished_group_jobs(
            queue_dir, done_dir, exec_jsonl, days_ago=2
        )

        res = cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            cutoff_days=1,
            orphan_days=7,
        )

        uuids = _exec_uuids(exec_jsonl)
        assert UUID_M1 in uuids
        assert UUID_P1 in uuids
        assert order_m1.exists()
        assert result_m1.exists()
        assert order_p1.exists()
        assert (done_dir / UUID_M1).exists()
        assert res.archived_done == 0

    @pytest.mark.parametrize("auto_repair", [False, True])
    def test_unfinished_group_cleaned_at_8_days(self, tmp_path, auto_repair):
        """#10289 AC3: unfinished group past orphan_days — Case A for M1, Case D for P1."""
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        _write_unfinished_group_jobs(queue_dir, done_dir, exec_jsonl, days_ago=8)

        res = cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            cutoff_days=1,
            orphan_days=7,
            auto_repair=auto_repair,
        )

        uuids = _exec_uuids(exec_jsonl)
        if auto_repair:
            assert UUID_M1 not in uuids
            assert UUID_P1 not in uuids
            assert res.archived_orphan == 1
        else:
            assert UUID_M1 not in uuids
            assert UUID_P1 in uuids
            assert res.detected_orphan == 1

    def test_unlinked_success_row_cleaned_beside_failed_group(self, tmp_path):
        queue_dir, archive_dir, done_dir, exec_jsonl = _setup_dirs(tmp_path)
        _write_failed_group_jobs(queue_dir, done_dir, exec_jsonl, days_ago=2)
        order_c, result_c = _make_queue_files(queue_dir, UUID_C)
        assert order_c is not None and result_c is not None
        _set_mtime(order_c, days_ago=2)
        _set_mtime(result_c, days_ago=2)
        _make_done_flag(done_dir, UUID_C)
        records = _failed_dag_exec_records() + [{"uuid": UUID_C}]
        _write_exec_records(exec_jsonl, records)

        cleanup_queue(
            queue_dir=queue_dir,
            archive_dir=archive_dir,
            done_dir=done_dir,
            exec_jsonl=exec_jsonl,
            cutoff_days=1,
            orphan_days=7,
        )

        text = exec_jsonl.read_text()
        assert UUID_M1 in text
        assert UUID_RELEASE in text
        assert UUID_C not in text
        assert not order_c.exists()
        assert not result_c.exists()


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
