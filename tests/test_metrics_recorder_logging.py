import logging
from ghdag.core.models.metrics import TaskMetrics
from ghdag.metrics.recorder import MetricsRecorder

LOG, M = "ghdag.metrics.recorder", TaskMetrics(
    uuid="task-uuid", engine="e", model="m", wall_time_sec=1.0, token_count=0,
    status="ok", started_at=0.0, finished_at=1.0,
)


def test_write_failure_logs_warning(tmp_path, caplog):
    rec = MetricsRecorder(tmp_path)
    with caplog.at_level(logging.DEBUG):
        rec.append_record({"a": 1})
        rec.record(M)
    w = [r for r in caplog.records if r.name == LOG and r.levelno == logging.WARNING]
    assert len(w) == 2 and str(tmp_path) in w[0].getMessage()
    assert str(tmp_path) in w[1].getMessage() and "task-uuid" in w[1].getMessage()
    assert not [r for r in caplog.records if r.name == LOG and r.levelno == logging.ERROR]


def test_error_log_write_failure_logs_error(tmp_path, caplog):
    with caplog.at_level(logging.DEBUG):
        MetricsRecorder(tmp_path / "d" / "m.jsonl").append_record({"a": 1})
    log = [r for r in caplog.records if r.name == LOG]
    assert len(log) == 2 and {r.levelno for r in log} == {logging.WARNING, logging.ERROR}
    assert "m.jsonl.errors.log" in next(r for r in log if r.levelno == logging.ERROR).getMessage()