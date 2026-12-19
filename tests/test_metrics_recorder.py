"""G6: MetricsRecorder unit tests."""

from __future__ import annotations

import json

import pytest

from ghdag.core.models.metrics import TaskMetrics
from ghdag.metrics.recorder import MetricsRecorder

FIXED_NOW = 1_700_000_000.0


def make_metrics(**kwargs) -> TaskMetrics:
    now = FIXED_NOW
    defaults = {
        "uuid": "test-uuid",
        "engine": "claude",
        "model": "claude-opus-4-6",
        "wall_time_sec": 1.5,
        "token_count": 100,
        "status": "success",
        "started_at": now - 1.5,
        "finished_at": now,
    }
    defaults.update(kwargs)
    return TaskMetrics(**defaults)




def test_record_missing_directory(tmp_path):
    output = tmp_path / "nonexistent" / "dir" / "out.jsonl"
    recorder = MetricsRecorder(output)
    with pytest.warns(UserWarning):
        recorder.record(make_metrics())


def test_record_errors_log(tmp_path):
    output = tmp_path / "metrics.jsonl"
    output.write_text("")
    output.chmod(0o444)

    recorder = MetricsRecorder(output)
    with pytest.warns(UserWarning):
        recorder.record(make_metrics())

    error_log = output.parent / (output.name + ".errors.log")
    assert error_log.exists()
    content = error_log.read_text()
    assert "Traceback" in content



def test_record_includes_correlation_id(tmp_path):
    """Refs sumipan/ghdag#8060 AC6."""
    output = tmp_path / "metrics.jsonl"
    recorder = MetricsRecorder(output)
    recorder.record(make_metrics(uuid="t-corr", correlation_id="corr-1"))

    data = json.loads(output.read_text().splitlines()[0])
    assert data["correlation_id"] == "corr-1"


def test_record_omits_none_correlation_id(tmp_path):
    """Refs sumipan/ghdag#8060 AC7."""
    output = tmp_path / "metrics.jsonl"
    recorder = MetricsRecorder(output)
    recorder.record(make_metrics(uuid="t-none", correlation_id=None))

    data = json.loads(output.read_text().splitlines()[0])
    assert "correlation_id" not in data


def test_record_writes_usage_breakdown(tmp_path):
    """Refs #10305 AC4 — JSONL carries usage breakdown and nulls for absent fields."""
    output = tmp_path / "metrics.jsonl"
    recorder = MetricsRecorder(output)
    recorder.record(
        make_metrics(
            uuid="u-full",
            input_tokens=2,
            output_tokens=3643,
            num_turns=7,
            session_id="sess-1",
            cache_read_tokens=458116,
            cache_creation_tokens=65129,
        )
    )
    full = json.loads(output.read_text().splitlines()[0])
    assert full["input_tokens"] == 2
    assert full["output_tokens"] == 3643
    assert full["num_turns"] == 7
    assert full["session_id"] == "sess-1"
    assert full["cache_read_tokens"] == 458116
    assert full["cache_creation_tokens"] == 65129

    recorder.record(make_metrics(uuid="u-empty"))
    empty = json.loads(output.read_text().splitlines()[1])
    assert empty["input_tokens"] is None
    assert empty["output_tokens"] is None
    assert empty["num_turns"] is None
    assert empty["session_id"] is None


def test_record_includes_token_count_version_when_set(tmp_path):
    """Refs #10348 AC3."""
    output = tmp_path / "metrics.jsonl"
    recorder = MetricsRecorder(output)
    recorder.record(make_metrics(uuid="u-ver", token_count_version=2))
    with_version = json.loads(output.read_text().splitlines()[0])
    assert with_version["token_count_version"] == 2


def test_record_omits_token_count_version_when_none(tmp_path):
    """Refs #10348 AC3."""
    output = tmp_path / "metrics.jsonl"
    recorder = MetricsRecorder(output)
    recorder.record(make_metrics(uuid="u-plain"))
    plain = json.loads(output.read_text().splitlines()[0])
    assert "token_count_version" not in plain
    baseline_keys = set(plain.keys())
    recorder.record(make_metrics(uuid="u-ver2", token_count_version=2))
    with_version = json.loads(output.read_text().splitlines()[1])
    assert with_version.keys() - baseline_keys == {"token_count_version"}


def test_record_expands_additional_tags(tmp_path):
    """When additional_tags is set, expand key-value pairs onto the JSONL record."""
    output = tmp_path / "metrics.jsonl"
    recorder = MetricsRecorder(output)
    recorder.record(make_metrics(uuid="t-tags", additional_tags={"template": "b1", "tier": "heavy"}))

    data = json.loads(output.read_text().splitlines()[0])
    assert data["template"] == "b1"
    assert data["tier"] == "heavy"


