from datetime import datetime, timezone
import pytest
from ghdag.core.exceptions import ConfigError, TaskResultTimeoutError
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.pipeline.task_result import wait_result
from ghdag.quota import QuotaGate, _apply_observe_op
from ghdag.status import issue_status
NOW = datetime.now(timezone.utc)
def _raises(code, fn, exc_type=ConfigError, base=ValueError):
    with pytest.raises(exc_type) as ei: fn()
    assert ei.value.code == code and ei.value.hint and isinstance(ei.value, base)
    return ei.value
@pytest.mark.parametrize("call", [
    lambda g: g.report(engine="claude", status="bogus", observed_at=NOW),
    lambda g: g.report(engine="claude", status="paused", observed_at=NOW, kind="bogus"),
    lambda g: g.report(engine=" ", status="paused", observed_at=NOW),
    lambda g: g.report(engine="claude", status="paused", observed_at=datetime.now()),
    lambda g: g.clear(engine="claude", observed_at=NOW, kind="manual", ttl_seconds=1),
    lambda g: g.clear(engine="claude", observed_at=NOW, ttl_seconds=-1),
    lambda g: g.admit(task_uuid="u1", engine="claude", phase="bogus"),
    lambda g: _apply_observe_op(g, {"engine": "claude", "observed_at": NOW.isoformat(), "windows": {}}),
])
def test_quota_input_errors(tmp_path, call):
    _raises("QUOTA_INVALID_INPUT", lambda: call(QuotaGate(tmp_path / "quota.json")))
def test_status_and_task_queue_input_errors(tmp_path):
    _raises("STATUS_INPUT_INVALID", lambda: issue_status(1, workflow="w", exec_jsonl_path=tmp_path / "exec.jsonl", state_dir=tmp_path, done_dir=tmp_path))
    _raises("TASK_QUEUE_INPUT_INVALID", lambda: TaskQueue(tmp_path, tmp_path / "exec.jsonl").write_order("ts", "u1", "body", str(tmp_path), engine=""))
def test_wait_result_timeout(tmp_path):
    assert "u1" in _raises("TASK_RESULT_TIMEOUT", lambda: wait_result(tmp_path, tmp_path, "u1", timeout=0), TaskResultTimeoutError, TimeoutError).hint
