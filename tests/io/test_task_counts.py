"""Tests for ghdag.io.task_counts — repair and rerun counter files."""

from __future__ import annotations

import json
from pathlib import Path

from ghdag.io.task_counts import TaskCounts, read_counts, write_counts

UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def test_task_counts_round_trip(tmp_path: Path) -> None:
    counts = TaskCounts(repair_turns=2, interrupted_reruns=1, rerun_pending=True)
    write_counts(tmp_path, UUID, counts)
    assert read_counts(tmp_path, UUID) == counts


def test_missing_file_returns_defaults(tmp_path: Path) -> None:
    assert read_counts(tmp_path, UUID) == TaskCounts()


def test_corrupt_json_returns_defaults(tmp_path: Path) -> None:
    path = tmp_path / "task-counts" / f"{UUID}.json"
    path.parent.mkdir(parents=True)
    path.write_text("not-json", encoding="utf-8")
    assert read_counts(tmp_path, UUID) == TaskCounts()


def test_unsupported_version_returns_defaults(tmp_path: Path) -> None:
    path = tmp_path / "task-counts" / f"{UUID}.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"version": 2, "repair_turns": 1, "interrupted_reruns": 0}),
        encoding="utf-8",
    )
    assert read_counts(tmp_path, UUID) == TaskCounts()


def test_defaults_remove_file(tmp_path: Path) -> None:
    write_counts(tmp_path, UUID, TaskCounts(repair_turns=1))
    write_counts(tmp_path, UUID, TaskCounts())
    assert not (tmp_path / "task-counts" / f"{UUID}.json").exists()
