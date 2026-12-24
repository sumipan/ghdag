"""TaskOutcome enum, interpret_done and TaskResult conversion."""

from __future__ import annotations

import enum
import json
import uuid as uuidlib

import pytest

import ghdag.io.done
import ghdag.pipeline
from ghdag.core import vocabulary as v
from ghdag.core.exceptions import ConfigError, GhdagError
from ghdag.io.done import TaskOutcome, interpret_done
from ghdag.pipeline.status import (
    STATE_EMPTY,
    STATE_ENGINE_ERROR,
    STATE_FAIL,
    STATE_OK,
    STATE_REJECTED,
    STATE_UNKNOWN_DONE,
    label_for_done,
)
from ghdag.pipeline.task_result import TaskResult, read_result
from ghdag.status import _done_kind

CASES = [
    ("0", TaskOutcome.SUCCESS, STATE_OK),
    ('{"status": "ok", "exit_code": 0}', TaskOutcome.SUCCESS, STATE_OK),
    ("3", TaskOutcome.FAILED_EXIT, STATE_FAIL),
    (v.DONE_REJECTED, TaskOutcome.REJECTED, STATE_REJECTED),
    (v.DONE_REJECTED_FINAL, TaskOutcome.REJECTED, STATE_REJECTED),
    (v.DONE_EMPTY_RESULT, TaskOutcome.EMPTY_RESULT, STATE_EMPTY),
    (v.DONE_ENGINE_ERROR, TaskOutcome.ENGINE_ERROR, STATE_ENGINE_ERROR),
    (v.DONE_ENGINE_ERROR_FINAL, TaskOutcome.ENGINE_ERROR, STATE_ENGINE_ERROR),
    (v.DONE_ENGINE_ENV_ERROR, TaskOutcome.ENGINE_ERROR, STATE_ENGINE_ERROR),
    ("", TaskOutcome.OTHER, STATE_UNKNOWN_DONE),
    (v.DONE_TIMEOUT, TaskOutcome.OTHER, STATE_UNKNOWN_DONE),
    ("whatever", TaskOutcome.OTHER, STATE_UNKNOWN_DONE),
]


def _make(outcome):
    return TaskResult(
        outcome=outcome,
        done="0",
        body="",
        final_body="",
        reply=None,
        output_tail="",
        stderr_path=None,
    )


def test_members():
    assert issubclass(TaskOutcome, enum.StrEnum)
    assert {m.name: m.value for m in TaskOutcome} == {
        "SUCCESS": "success",
        "REJECTED": "rejected",
        "EMPTY_RESULT": "empty_result",
        "ENGINE_ERROR": "engine_error",
        "FAILED_EXIT": "failed_exit",
        "OTHER": "other",
    }


def test_exports():
    assert "TaskOutcome" in ghdag.pipeline.__all__
    assert "TaskOutcome" in ghdag.io.done.__all__
    assert ghdag.pipeline.TaskOutcome is ghdag.io.done.TaskOutcome


@pytest.mark.parametrize(("body", "expected", "state"), CASES)
def test_read_result_outcome(tmp_path, body, expected, state):
    uid = str(uuidlib.uuid4())
    done = tmp_path / "done"
    done.mkdir()
    (tmp_path / "queue").mkdir()
    (done / uid).write_text(body, encoding="utf-8")
    assert read_result(done, tmp_path / "queue", uid).outcome is expected


@pytest.mark.parametrize(("body", "expected", "state"), CASES)
def test_interpret_and_status(body, expected, state):
    assert interpret_done(body) is expected
    assert isinstance(interpret_done(body), TaskOutcome)
    assert label_for_done(body) == state
    kind = _done_kind(body)
    assert type(kind) is str
    assert kind == expected.value


def test_interpret_none():
    assert interpret_done(None) is None


def test_string_converted():
    assert _make("success").outcome is TaskOutcome.SUCCESS


def test_unknown_raises():
    with pytest.raises(ConfigError) as ei:
        _make("no-such-value")
    err = ei.value
    assert isinstance(err, GhdagError)
    assert isinstance(err, ValueError)
    assert err.code == "TASK_OUTCOME_INVALID"
    assert all(m.value in err.hint for m in TaskOutcome)


def test_string_compat():
    r = _make(TaskOutcome.SUCCESS)
    assert r.outcome == "success"
    assert f"{r.outcome}" == "success"
    assert json.dumps(r.outcome) == '"success"'
