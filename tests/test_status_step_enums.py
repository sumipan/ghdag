"""IssueStepStatus / CoreStepStatus keep the current strings and validate input."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

import ghdag.status as st
from ghdag.core.exceptions import ConfigError
from ghdag.status import CoreStepStatus, IssueStepStatus, StepStatus, compute_step_status


def _step(status):
    return StepStatus("u", "n", [], status, None, None, None)


def test_issue_values():
    assert [v.value for v in IssueStepStatus] == [
        "success", "failed", "pending", "running", "skipped", "cancelled", "dep_failed",
    ]


def test_core_values():
    assert {m.value for m in CoreStepStatus} == {
        "success", "running", "deferred", "pending", "dep_failed", "cancelled",
        "skipped", "rejected", "empty_result", "engine_error", "failed_exit", "other",
    }


def test_exported():
    assert "CoreStepStatus" in st.__all__ and "IssueStepStatus" in st.__all__


def test_schema_enum_matches():
    schema = Path(st.__file__).parent / "schemas" / "issue-status.schema.json"
    text = schema.read_text(encoding="utf-8")
    data = json.loads(text)

    def find(node):
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict) and "status" in props and "enum" in props["status"]:
                yield props["status"]["enum"]
            for v in node.values():
                yield from find(v)
        elif isinstance(node, list):
            for v in node:
                yield from find(v)

    enums = list(find(data))
    assert enums
    assert set(enums[0]) == {m.value for m in IssueStepStatus}


def test_compute_step_status_returns_members(tmp_path):
    (tmp_path / "u1").write_text("0\n")
    r = compute_step_status("u1", tmp_path)
    assert r is CoreStepStatus.SUCCESS and r == "success"
    assert (
        compute_step_status("u2", tmp_path, deferred_uuids={"u2"}) is CoreStepStatus.DEFERRED
    )
    assert compute_step_status("u3", tmp_path) is CoreStepStatus.PENDING


def test_step_status_converts():
    assert _step("running").status is IssueStepStatus.RUNNING


def test_step_status_refuses_unknown():
    with pytest.raises(ConfigError) as ei:
        _step("deferred")
    assert ei.value.code == "STEP_STATUS_INVALID"
    for v in IssueStepStatus:
        assert v.value in ei.value.hint


def test_asdict_json():
    out = json.dumps(dataclasses.asdict(_step(IssueStepStatus.DEP_FAILED)))
    assert '"status": "dep_failed"' in out
