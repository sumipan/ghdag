"""Broken lines in audit.jsonl and metrics.jsonl: skipped, counted, warned once."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from ghdag.cli.main import main
from ghdag.io.audit_query import read_audit_records, read_task_exit_events
from ghdag.metrics.recorder import read_metrics_records
from ghdag.ui.dashboard import aggregate_token_usage


def _write(path: Path, *lines: bytes) -> Path:
    path.write_bytes(b"".join(line + b"\n" for line in lines))
    return path


def _j(obj: dict) -> bytes:
    return json.dumps(obj).encode()


def _audit(n: int, **extra: object) -> bytes:
    return _j({"event": "task_complete", "uuid": f"u{n}", "timestamp": "2026-01-01T00:00:00+00:00", **extra})


def _metric(n: int, **extra: object) -> bytes:
    row = {
        "uuid": f"u{n}", "status": "ok", "wall_time_sec": 1.0, "started_at": 1.0,
        "finished_at": time.time(), "timestamp": "2026-01-01T00:00:00+00:00",
        "correlation_id": "c:1:x", "cost_usd": 1.5, **extra,
    }
    return _j(row)


def _warnings(caplog, name: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == name and r.levelno == logging.WARNING]


def test_read_audit_records_non_utf8_line(tmp_path, caplog):
    path = _write(tmp_path / "audit.jsonl", _audit(1), b"\xff", _audit(3))
    with caplog.at_level("WARNING"):
        assert len(read_audit_records(path)) == 2
    (w,) = _warnings(caplog, "ghdag.io.audit_query")
    assert str(path) in w.getMessage() and "skipped 1 " in w.getMessage()
    assert "line 2: not UTF-8" in w.getMessage()


def test_read_task_exit_events_non_utf8_line(tmp_path, caplog):
    path = _write(tmp_path / "audit.jsonl", _audit(1), b"\xff", _audit(3))
    with caplog.at_level("WARNING"):
        assert len(read_task_exit_events(path)) == 2
    (w,) = _warnings(caplog, "ghdag.io.audit_query")
    assert "line 2: not UTF-8" in w.getMessage()


def test_read_metrics_records_non_utf8_line(tmp_path, caplog):
    path = _write(tmp_path / "metrics.jsonl", _metric(1), b"\xff", _metric(3))
    with caplog.at_level("WARNING"):
        assert len(read_metrics_records(path)) == 2
    (w,) = _warnings(caplog, "ghdag.metrics.recorder")
    assert str(path) in w.getMessage() and "skipped 1 " in w.getMessage()
    assert "line 2: not UTF-8" in w.getMessage()


def test_since_with_numeric_timestamp(tmp_path, caplog):
    path = _write(
        tmp_path / "audit.jsonl", _audit(1), _audit(2, timestamp=12345), _audit(3),
        _j({"event": "task_complete", "uuid": "u4"}),
    )
    with caplog.at_level("WARNING"):
        events = read_task_exit_events(path, since=0.0)
    assert [e["uuid"] for e in events] == ["u1", "u3"]
    (w,) = _warnings(caplog, "ghdag.io.audit_query")
    assert str(path) in w.getMessage() and "skipped 1 " in w.getMessage()
    assert "line 2" in w.getMessage()


def test_metrics_command_broken_json_line(tmp_path, capsys):
    _write(tmp_path / "metrics.jsonl", _metric(1), b"{broken", _metric(3))
    main(["metrics", str(tmp_path), "--json"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert set(result) == {"group_by", "rows", "total"}
    assert result["total"]["count"] == 2
    assert "metrics.jsonl" in captured.err and "skipped 1 " in captured.err
    assert "line 2: not JSON" in captured.err


def test_metrics_command_wrong_typed_rows(tmp_path, capsys):
    _write(
        tmp_path / "metrics.jsonl", _metric(1), _metric(2, uuid=5),
        _metric(3, timestamp=7), b"[1]", _metric(5),
    )
    main(["metrics", str(tmp_path), "--json"])
    captured = capsys.readouterr()
    assert json.loads(captured.out)["total"]["count"] == 2
    assert "skipped 3 " in captured.err


def test_metrics_command_clean_file_no_warning(tmp_path, capsys):
    no_uuid = json.loads(_metric(2))
    del no_uuid["uuid"]
    _write(tmp_path / "metrics.jsonl", _metric(1), _j(no_uuid), _j({"timestamp": "2026-01-01"}))
    main(["metrics", str(tmp_path)])
    assert "skipped" not in capsys.readouterr().err


def test_aggregate_token_usage_wrong_uuid_warns_once(tmp_path, caplog):
    path = _write(tmp_path / "metrics.jsonl", _metric(1), _metric(2, uuid=5), _metric(3))
    with caplog.at_level("WARNING"):
        first = aggregate_token_usage(path)
        second = aggregate_token_usage(path)
    assert first == second
    assert first["by_correlation"][0]["task_count"] == 2
    assert len(_warnings(caplog, "ghdag.metrics.recorder")) == 1


def test_aggregate_token_usage_bad_finished_at_and_bytes(tmp_path, caplog):
    path = _write(
        tmp_path / "metrics.jsonl", _metric(1), _metric(2, finished_at="x"),
        _metric(3, finished_at=True), b"\xff", b"{broken",
    )
    with caplog.at_level("WARNING"):
        out = aggregate_token_usage(path)
    assert out["by_correlation"][0]["task_count"] == 1
    (w,) = _warnings(caplog, "ghdag.metrics.recorder")
    assert "skipped 4 " in w.getMessage()


def test_aggregate_token_usage_clean_file_no_warning(tmp_path, caplog):
    old = _metric(2, finished_at=1.0)
    no_cid = json.loads(_metric(3))
    del no_cid["correlation_id"]
    no_uuid = json.loads(_metric(4))
    del no_uuid["uuid"]
    path = _write(tmp_path / "metrics.jsonl", _metric(1), old, _j(no_cid), _j(no_uuid))
    with caplog.at_level("WARNING"):
        out = aggregate_token_usage(path)
    assert out["by_correlation"][0]["task_count"] == 1
    assert not _warnings(caplog, "ghdag.metrics.recorder")
