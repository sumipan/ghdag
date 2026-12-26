import logging

from ghdag.core.models.metrics import TaskMetrics
from ghdag.metrics import MetricsRecorder, read_metrics_records

LOGGER = "ghdag.metrics.recorder"


def _record(path, uuid="u1"):
    MetricsRecorder(path).record(
        TaskMetrics(
            uuid=uuid, engine="e", model="m", wall_time_sec=1.0, token_count=None,
            status="ok", started_at=1.0, finished_at=2.0,
        )
    )


def _warnings(caplog):
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


def test_unreadable_rows_log_one_warning(tmp_path, caplog):
    path = tmp_path / "metrics.jsonl"
    _record(path)
    with open(path, "a", encoding="utf-8") as f:
        f.write("not json\n\n")
        f.write('{"status": "ok"}\n')
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        rows = read_metrics_records(path)
    assert len(rows) == 1
    records = _warnings(caplog)
    assert len(records) == 1
    msg = records[0].getMessage()
    assert str(path) in msg
    assert "2" in msg
    assert "line 2: not JSON" in msg


def test_clean_file_logs_no_warning(tmp_path, caplog):
    path = tmp_path / "metrics.jsonl"
    _record(path, "u1")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n")
    _record(path, "u2")
    with open(path, "a", encoding="utf-8") as f:
        f.write(
            '{"uuid": "u3", "status": "ok", "wall_time_sec": 1, "started_at": 1, '
            '"finished_at": 2, "failure_class": "NOPE"}\n'
        )
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        rows = read_metrics_records(path)
    assert len(rows) == 3
    assert _warnings(caplog) == []
