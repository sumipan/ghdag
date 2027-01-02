"""Tests for ghdag.ui.monitor row building and filtering over a real jobs/ tree."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from ghdag.ui.monitor import (
    apply_default_monitor_filters,
    build_rows,
    filter_rows,
    relayout_tree_for_visible_rows,
)
from ghdag.pipeline.status import STATE_OK, STATE_RUNNING

UUID_A = "aaaaaaaa-0000-0000-0000-000000000001"
UUID_B = "bbbbbbbb-0000-0000-0000-000000000002"
UUID_C = "cccccccc-0000-0000-0000-000000000003"

CMD_A = "cat jobs/20260101000000-order-a.md | run-something " + "x" * 60
CMD_B = "cat jobs/20260102000000-order-b.md | run"
CMD_C = "cat jobs/20260103000000-order-c.md | claude --model claude-sonnet-x -p"


def _write_tree(root: Path) -> None:
    jobs = root / "jobs"
    (jobs / "done").mkdir(parents=True)
    (jobs / "running").mkdir()
    records = [
        {"uuid": UUID_C, "command": CMD_C, "depends": [UUID_B],
         "idempotency_key": "wf:build:7"},
        {"uuid": UUID_A, "command": CMD_A, "depends": [],
         "engine": "claude", "model": "claude-opus-y"},
        {"uuid": UUID_B, "command": CMD_B, "depends": [UUID_A]},
    ]
    (jobs / "exec.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8",
    )
    (jobs / "done" / UUID_A).write_text("0", encoding="utf-8")
    (jobs / "running" / f"{UUID_B}.json").write_text("{}", encoding="utf-8")


@pytest.fixture
def built(tmp_path):
    _write_tree(tmp_path)
    rows, tasks, file_order = build_rows(tmp_path)
    return rows, tasks, file_order


def _by_uuid(rows):
    return {r.uuid: r for r in rows}


def test_build_rows_tree_order_and_nesting(built):
    rows, _, file_order = built
    assert file_order == [UUID_C, UUID_A, UUID_B]
    assert [r.uuid for r in rows] == [UUID_A, UUID_B, UUID_C]
    by = _by_uuid(rows)
    assert by[UUID_A].state_id == STATE_OK
    assert by[UUID_B].state_id == STATE_RUNNING
    a, b, c = (by[u].tree_ts for u in (UUID_A, UUID_B, UUID_C))
    assert "\u2500\u2500" not in a
    assert b.startswith("\u2514\u2500\u2500 ") or b.startswith("\u251c\u2500\u2500 ")
    assert c.lstrip().startswith(("\u2514", "\u251c"))
    assert len(c) - len(c.lstrip()) > len(b) - len(b.lstrip())


def test_filter_rows_by_uuid_prefix_case_insensitive(built):
    rows, _, _ = built
    out = filter_rows(rows, "BBBB", None)
    assert [r.uuid for r in out] == [UUID_B]


@pytest.mark.parametrize(
    "states, expected",
    [({"running"}, [UUID_B]), ({"RUNNING"}, [UUID_B]), ({"ok"}, [UUID_A]),
     ({"success"}, [UUID_A]), ({"ok", "running"}, [UUID_A, UUID_B])],
)
def test_filter_rows_by_state_alias(built, states, expected):
    rows, _, _ = built
    assert [r.uuid for r in filter_rows(rows, None, states)] == expected


def test_filter_rows_without_criteria_returns_all(built):
    rows, _, _ = built
    assert filter_rows(rows, None, None) == rows


def test_default_filter_keeps_newest_by_command_timestamp(built):
    rows, tasks, file_order = built
    out, note = apply_default_monitor_filters(
        rows, tasks, file_order, full=False, max_visible=2,
    )
    assert {r.uuid for r in out} == {UUID_C, UUID_B}
    assert str(len(tasks)) in note and "2" in note
    relaid = relayout_tree_for_visible_rows(out, tasks, file_order)
    assert [r.uuid for r in relaid] == [UUID_B, UUID_C]
    assert "\u2500\u2500" not in relaid[0].tree_ts  # B is a root once A is hidden


def test_default_filter_full_returns_everything(built):
    rows, tasks, file_order = built
    out, note = apply_default_monitor_filters(
        rows, tasks, file_order, full=True, max_visible=1,
    )
    assert out == rows
    assert note == ""


def test_engine_model_from_record_and_from_command(built):
    by = _by_uuid(built[0])
    assert by[UUID_A].engine_model == "claude/opus-y"
    assert by[UUID_C].engine_model == "claude/sonnet-x"


def test_cmd_preview_truncation_and_idempotency_key(built):
    by = _by_uuid(built[0])
    pa = by[UUID_A].cmd_preview
    assert len(pa) == 48
    assert pa.endswith("\u2026")
    assert pa[:-1] == " ".join(CMD_A.split())[:47]
    assert by[UUID_C].cmd_preview == "#7 \u00b7 build"


def test_build_rows_without_exec_file_is_empty(tmp_path):
    rows, tasks, order = build_rows(tmp_path)
    assert (rows, tasks, order) == ([], {}, [])


def test_build_rows_skips_broken_and_non_object_lines(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    rec_a = {"uuid": UUID_A, "command": CMD_A, "depends": []}
    rec_b = {"uuid": UUID_B, "command": CMD_B, "depends": []}
    (jobs / "exec.jsonl").write_text(
        json.dumps(rec_a) + "\n{not json\n[]\n" + json.dumps(rec_b) + "\n",
        encoding="utf-8",
    )
    rows, tasks, order = build_rows(tmp_path)
    assert order == [UUID_A, UUID_B]
    assert [r.uuid for r in rows] == [UUID_A, UUID_B]
    assert set(tasks) == {UUID_A, UUID_B}


def test_build_rows_skips_non_string_uuid_or_command(tmp_path, caplog):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    rec_a = {"uuid": UUID_A, "command": CMD_A, "depends": []}
    rec_b = {"uuid": UUID_B, "command": CMD_B, "depends": []}
    bad = [{"uuid": UUID_C, "command": None}, {"uuid": None, "command": CMD_C}]
    (jobs / "exec.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in [rec_a, *bad, rec_b]),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="ghdag.ui.monitor"):
        rows, _, order = build_rows(tmp_path)
    assert order == [UUID_A, UUID_B]
    assert [r.uuid for r in rows] == [UUID_A, UUID_B]
    warnings = [r for r in caplog.records if r.name == "ghdag.ui.monitor"]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "2 record(s)" in msg and str(jobs / "exec.jsonl") in msg
