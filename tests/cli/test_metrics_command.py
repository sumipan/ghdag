"""Module entry: python -m ghdag.cli.commands.metrics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ghdag.cli.commands.metrics import main


def _write_metrics(path: Path, lines: list[str]) -> None:
    path.write_text("".join(lines), encoding="utf-8")


def _task_row(**fields: object) -> str:
    record: dict[str, object] = {
        "uuid": fields.pop("uuid", "task-1"),
        "timestamp": fields.pop("timestamp", "2026-12-17T10:00:00+09:00"),
    }
    record.update(fields)
    return json.dumps(record, ensure_ascii=False) + "\n"


def test_group_by_correlation_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Refs #10311 AC1."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write_metrics(
        state_dir / "metrics.jsonl",
        [
            _task_row(
                uuid="a1",
                correlation_id="scheduler:slack_watch_skill:2026-12-17T10:00:00+09:00",
                cost_usd=1.0,
            ),
            _task_row(
                uuid="a2",
                correlation_id="scheduler:slack_watch_skill:2026-12-17T11:00:00+09:00",
                cost_usd=1.0,
            ),
            _task_row(uuid="b1", correlation_id="turn:abc", cost_usd=2.0),
        ],
    )

    with pytest.raises(SystemExit) as exc:
        main([str(state_dir), "--group-by", "correlation", "--json"])
    assert exc.value.code == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["group_by"] == "correlation"
    by_key = {row["key"]: row for row in payload["rows"]}
    assert by_key["scheduler:slack_watch_skill"]["count"] == 2
    assert by_key["scheduler:slack_watch_skill"]["cost_usd"] == 2.0
    assert by_key["turn:abc"]["count"] == 1
    assert by_key["turn:abc"]["cost_usd"] == 2.0
    assert sum(row["cost_share"] for row in payload["rows"]) == 100.0


def test_since_excludes_earlier_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Refs #10311 AC2."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write_metrics(
        state_dir / "metrics.jsonl",
        [
            _task_row(uuid="old", timestamp="2026-12-16T23:59:59+09:00"),
            _task_row(uuid="new", timestamp="2026-12-17T00:00:01+09:00"),
        ],
    )

    with pytest.raises(SystemExit) as exc:
        main([str(state_dir), "--since", "2026-12-17", "--json"])
    assert exc.value.code == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["total"]["count"] == 1


def test_missing_metrics_file_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Refs #10311 AC3."""
    state_dir = tmp_path / "empty"
    state_dir.mkdir()

    with pytest.raises(SystemExit) as exc:
        main([str(state_dir)])
    assert exc.value.code == 1

    captured = capsys.readouterr()
    assert "error[METRICS_NOT_FOUND]" in captured.err


def test_non_task_rows_skipped_and_missing_correlation_is_null(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refs #10311 AC4."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write_metrics(
        state_dir / "metrics.jsonl",
        [
            _task_row(uuid="with-corr", correlation_id="job:a"),
            _task_row(uuid="no-corr"),
            json.dumps({"event": "x", "issue": 1, "ts": 0}) + "\n",
            "not json\n",
        ],
    )

    with pytest.raises(SystemExit) as exc:
        main([str(state_dir), "--json"])
    assert exc.value.code == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["total"]["count"] == 2
    null_row = next(row for row in payload["rows"] if row["key"] is None)
    assert null_row["count"] == 1


def test_group_by_day_uses_recorded_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refs #10311 AC5."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write_metrics(
        state_dir / "metrics.jsonl",
        [
            _task_row(uuid="d1", timestamp="2026-12-17T23:30:00+09:00"),
            _task_row(uuid="d2", timestamp="2026-12-18T00:10:00+09:00"),
        ],
    )

    with pytest.raises(SystemExit) as exc:
        main([str(state_dir), "--group-by", "day", "--json"])
    assert exc.value.code == 0

    payload = json.loads(capsys.readouterr().out)
    keys = {row["key"] for row in payload["rows"]}
    assert keys == {"2026-12-17", "2026-12-18"}
