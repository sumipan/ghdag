import json
import logging
from datetime import datetime, timedelta

import pytest

from ghdag.files import writer
from ghdag.io.audit import append_audit_record
from ghdag.io.redact import redact_json_value
from ghdag.metrics.recorder import MetricsRecorder


def test_metrics_recorder_append_record_line_format(tmp_path) -> None:
    path = tmp_path / "metrics.jsonl"
    record = {"uuid": "u", "status": "ok", "n": 1}
    MetricsRecorder(path).append_record(record)
    assert path.read_text(encoding="utf-8") == json.dumps(record, ensure_ascii=False) + "\n"


def test_append_audit_record_line_format(tmp_path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    record = {"event_type": "probe", "value": "plain"}
    append_audit_record(audit_path, record)
    safe, _ = redact_json_value(record)
    assert isinstance(safe, dict)
    written = json.loads(audit_path.read_text(encoding="utf-8"))
    assert datetime.fromisoformat(written["timestamp"]).utcoffset() == timedelta(0)
    expected = {
        **safe,
        "timestamp": written["timestamp"],
        "host": written["host"],
        "os_user": written["os_user"],
        "ghdag_version": written["ghdag_version"],
    }
    assert all(isinstance(written[k], str) and written[k] for k in ("host", "os_user", "ghdag_version"))
    assert audit_path.read_text(encoding="utf-8") == json.dumps(expected, ensure_ascii=False) + "\n"
    assert "timestamp" not in record


def test_metrics_recorder_directory_path_logs_warning_no_raise(tmp_path, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        MetricsRecorder(tmp_path).append_record({"a": 1})
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(tmp_path) in warnings[0].getMessage()


def test_md_write_missing_parent_raises_file_not_found(tmp_path) -> None:
    with pytest.raises(FileNotFoundError):
        writer.md_write("missing/parent/doc.md", "# x\n", repo_root=tmp_path)