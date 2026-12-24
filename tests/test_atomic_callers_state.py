"""Atomic write helpers used by state I/O and LocalForge."""

from __future__ import annotations

import json
from pathlib import Path

from ghdag.forge.local import LocalForge
from ghdag.io.redo_state import write_state
from ghdag.io.task_counts import TaskCounts, write_counts


def _no_temp_files(root: Path) -> None:
    assert list(root.rglob("*.tmp")) == []


def test_write_counts_content_and_no_temp(tmp_path: Path) -> None:
    queue_dir = tmp_path / "jobs"
    uuid = "AbCd-1234"
    counts = TaskCounts(repair_turns=2, interrupted_reruns=1, rerun_pending=True)
    write_counts(queue_dir, uuid, counts)
    path = queue_dir / "task-counts" / f"{uuid}.json"
    expected = (
        json.dumps(
            {
                "version": 1,
                "repair_turns": 2,
                "interrupted_reruns": 1,
                "rerun_pending": True,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
    )
    assert path.read_text(encoding="utf-8") == expected
    _no_temp_files(tmp_path)


def test_write_state_content_and_no_temp(tmp_path: Path) -> None:
    state_dir = tmp_path / "redo"
    check_uuid = "Check-UUID"
    state = {
        "check": check_uuid,
        "used": 1,
        "reason_path": "/tmp/reason",
        "rewinding": False,
        "steps": {"step-a": {"attempt": 2, "previous_result": "ok", "launch_pending": False}},
    }
    path = write_state(state_dir, check_uuid, state)
    expected = json.dumps(state, sort_keys=True, ensure_ascii=False) + "\n"
    assert path.read_text(encoding="utf-8") == expected
    _no_temp_files(tmp_path)


def test_local_forge_json_write_content_and_no_temp(tmp_path: Path) -> None:
    forge = LocalForge(tmp_path)
    issue = {
        "number": 1,
        "title": "t",
        "body": "b",
        "state": "open",
        "labels": [],
        "milestone": None,
    }
    forge._save_issue(issue)
    path = tmp_path / ".forge" / "issues" / "1.json"
    expected = json.dumps(issue, ensure_ascii=False, indent=2) + "\n"
    assert path.read_text(encoding="utf-8") == expected
    _no_temp_files(tmp_path)