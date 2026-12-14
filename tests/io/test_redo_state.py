"""Tests for ghdag.io.redo_state — attempt numbers and protected uuids (#9993)."""

from __future__ import annotations

import json
from pathlib import Path

from ghdag.io import redo_state

CHECK_1 = "11111111-1111-1111-1111-111111111111"
CHECK_2 = "22222222-2222-2222-2222-222222222222"
STEP_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
STEP_C = "cccccccc-cccc-cccc-cccc-cccccccccccc"


def _line(uuid: str, redo_steps: list[str] | None = None) -> str:
    annotations: dict = {}
    if redo_steps is not None:
        annotations["redo"] = {"max": 2, "range": redo_steps}
    return json.dumps({"uuid": uuid, "command": "true", "annotations": annotations})


def _state(check: str, attempts: dict[str, int]) -> dict:
    return {
        "check": check,
        "used": 1,
        "reason_path": "jobs/reason.md",
        "rewinding": False,
        "steps": {u: {"attempt": n, "previous_result": f"jobs/{u}.md"} for u, n in attempts.items()},
    }


class TestAttemptNumber:
    def test_uuid_absent_from_state_files_is_retry_plus_one(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "redo"
        redo_state.write_state(state_dir, CHECK_1, _state(CHECK_1, {STEP_C: 3}))

        assert redo_state.attempt_number(state_dir, STEP_A, retry=0) == 1
        assert redo_state.attempt_number(state_dir, STEP_A, retry=2) == 3

    def test_missing_state_dir_is_retry_plus_one(self, tmp_path: Path) -> None:
        assert redo_state.attempt_number(tmp_path / "absent", STEP_A, retry=1) == 2

    def test_largest_count_across_state_files_wins(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "redo"
        redo_state.write_state(state_dir, CHECK_1, _state(CHECK_1, {STEP_A: 2}))
        redo_state.write_state(state_dir, CHECK_2, _state(CHECK_2, {STEP_A: 4}))

        assert redo_state.attempt_number(state_dir, STEP_A, retry=0) == 4

    def test_uppercase_uuid_and_malformed_entries(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "redo"
        redo_state.write_state(state_dir, CHECK_1, _state(CHECK_1, {STEP_A.upper(): 3}))
        redo_state.write_state(state_dir, CHECK_2, {"steps": {STEP_A: {"attempt": True}, STEP_C: "x"}})

        assert redo_state.attempt_number(state_dir, STEP_A, retry=0) == 3
        assert redo_state.attempt_number(state_dir, STEP_C, retry=0) == 1

    def test_unreadable_state_file_is_ignored(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "redo"
        redo_state.write_state(state_dir, CHECK_1, _state(CHECK_1, {STEP_A: 2}))
        (state_dir / f"{CHECK_2}.json").write_text("{not json", encoding="utf-8")

        assert redo_state.attempt_number(state_dir, STEP_A, retry=0) == 2


class TestReadWriteState:
    def test_written_attempts_read_back(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "redo"
        state = _state(CHECK_1, {STEP_A: 2, STEP_C: 1})
        redo_state.write_state(state_dir, CHECK_1, state)

        assert redo_state.read_state(state_dir, CHECK_1) == state
        assert not [p for p in state_dir.iterdir() if p.name.startswith(".")]

    def test_missing_state_reads_empty(self, tmp_path: Path) -> None:
        assert redo_state.read_state(tmp_path / "redo", CHECK_1) == {}


class TestProtectedUuids:
    def test_redo_range_of_unfinished_check_is_protected(self) -> None:
        lines = [_line(STEP_A), _line(CHECK_1, [STEP_A, STEP_C])]

        assert redo_state.protected_uuids(lines, done_uuids={STEP_A}) == {STEP_A, STEP_C}

    def test_finished_check_protects_nothing(self) -> None:
        lines = [_line(STEP_A), _line(CHECK_1, [STEP_A])]

        assert redo_state.protected_uuids(lines, done_uuids={STEP_A, CHECK_1}) == set()

    def test_lines_without_redo_or_unparsable_protect_nothing(self) -> None:
        lines = [_line(STEP_A), "{broken", "", json.dumps(["not", "object"])]

        assert redo_state.protected_uuids(lines, done_uuids=set()) == set()

    def test_uuids_are_compared_case_insensitively(self) -> None:
        lines = [_line(CHECK_1.upper(), [STEP_A.upper()])]

        assert redo_state.protected_uuids(lines, done_uuids=set()) == {STEP_A}
        assert redo_state.protected_uuids(lines, done_uuids={CHECK_1}) == set()


class TestRemoveStaleStates:
    def test_state_without_exec_line_is_removed(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "redo"
        redo_state.write_state(state_dir, CHECK_1, _state(CHECK_1, {STEP_A: 2}))
        redo_state.write_state(state_dir, CHECK_2, _state(CHECK_2, {STEP_A: 1}))

        removed = redo_state.remove_stale_states(state_dir, live_uuids={CHECK_1})

        assert removed == [state_dir / f"{CHECK_2}.json"]
        assert (state_dir / f"{CHECK_1}.json").exists()
        assert not (state_dir / f"{CHECK_2}.json").exists()

    def test_dry_run_keeps_files(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "redo"
        redo_state.write_state(state_dir, CHECK_2, _state(CHECK_2, {STEP_A: 1}))

        removed = redo_state.remove_stale_states(state_dir, live_uuids=set(), dry_run=True)

        assert removed == [state_dir / f"{CHECK_2}.json"]
        assert (state_dir / f"{CHECK_2}.json").exists()

    def test_missing_state_dir_removes_nothing(self, tmp_path: Path) -> None:
        assert redo_state.remove_stale_states(tmp_path / "absent", live_uuids=set()) == []
