"""DagConfig refuses out-of-range numbers at construction."""

from __future__ import annotations

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.dag import DagConfig


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_concurrency", 0),
        ("max_concurrency", -1),
        ("max_concurrency", True),
        ("max_concurrency", 1.5),
        ("poll_interval", -1),
        ("poll_interval", float("nan")),
        ("launch_stagger", -1),
        ("task_timeout", -1),
        ("task_timeout", float("inf")),
        ("kill_grace", -1),
        ("kill_grace", "1"),
        ("max_consecutive_failures", -1),
        ("max_consecutive_failures", 1.5),
        ("failure_window_sec", -1),
        ("failure_window_sec", float("nan")),
    ],
)
def test_out_of_range_is_refused(tmp_path, field, value):
    with pytest.raises(ConfigError) as ei:
        DagConfig(exec_jsonl_path=tmp_path / "q" / "exec.jsonl", **{field: value})
    assert ei.value.code == "DAG_CONFIG_INVALID"
    assert field in ei.value.message and repr(value) in ei.value.message
    assert ei.value.hint
    assert not (tmp_path / "q").exists()


def test_defaults_and_boundaries_are_accepted(tmp_path):
    DagConfig(exec_jsonl_path=tmp_path / "exec.jsonl")
    DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        launch_stagger=0.0,
        kill_grace=0.0,
        max_concurrency=1,
        poll_interval=0.01,
        task_timeout=0.01,
    )


def test_breaker_zero_is_accepted(tmp_path):
    DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        max_consecutive_failures=0,
        failure_window_sec=0,
    )
