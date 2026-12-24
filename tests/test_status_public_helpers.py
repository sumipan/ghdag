"""Contracts of the public step status helpers in ``ghdag.status``."""

from __future__ import annotations

import json

from ghdag.io import exec_jsonl
from ghdag.status import compute_step_status, read_step_records, to_recover_status


def test_compute_step_status_reads_done_markers(tmp_path):
    (tmp_path / "ok").write_text("0\n", encoding="utf-8")
    (tmp_path / "bad").write_text("1\n", encoding="utf-8")

    assert compute_step_status("ok", tmp_path) == "success"
    assert compute_step_status("child", tmp_path, depends=["bad"]) == "dep_failed"


def test_to_recover_status_coarsens_core_values():
    assert to_recover_status("deferred") == "pending"
    assert to_recover_status("rejected") == "failed"


def test_read_step_records_returns_current_generation(tmp_path):
    key = exec_jsonl.build_idempotency_key("wf", "impl", 7, 0)
    exec_path = tmp_path / "exec.jsonl"
    exec_path.write_text(
        json.dumps({"uuid": "u1", "command": "echo", "idempotency_key": key}) + "\n",
        encoding="utf-8",
    )
    done_dir = tmp_path / "done"
    done_dir.mkdir()

    generation, got_key, records = read_step_records(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_path,
        workflow_name="wf",
        handler_name="impl",
        issue_number=7,
        done_dir=done_dir,
    )

    assert (generation, got_key) == (0, key)
    assert [(r.uuid, r.status) for r in records] == [("u1", "pending")]
