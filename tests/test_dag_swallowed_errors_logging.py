import io
import json
import logging
import os
import subprocess
import sys

import pytest

from ghdag.dag import task_launcher
from ghdag.dag._process_host import LocalProcessHost

_READERS = (
    (task_launcher._stdout_line_reader_redacting, "ghdag.dag.task_launcher"),
)

@pytest.mark.parametrize("reader,logger_name", _READERS)
def test_stdout_line_reader_on_event_failure(tmp_path, caplog, reader, logger_name):
    seen = []

    def on_event(obj):
        seen.append(obj)
        if len(seen) == 1:
            raise RuntimeError("boom")

    events = tmp_path / "events.jsonl"
    proc = subprocess.Popen(
        [sys.executable, "-c", 'print(\'{"n": 1}\'); print(\'{"n": 2}\')'], stdout=subprocess.PIPE,
    )
    with caplog.at_level(logging.WARNING):
        reader(proc, io.BytesIO(), events, on_event)
    parsed = [json.loads(x) for x in events.read_text().splitlines() if x.strip()]
    assert seen == [{"n": 1}, {"n": 2}] and {"n": 1} in parsed and {"n": 2} in parsed
    warnings = [r for r in caplog.records if r.name == logger_name and r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "fix the on_event callback" in warnings[0].getMessage()

@pytest.mark.parametrize("method", ("terminate_group", "kill_group"))
def test_signal_missing_group_silent(caplog, method):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True, stdout=subprocess.DEVNULL)
    pgid = os.getpgid(proc.pid)
    proc.wait()
    with caplog.at_level(logging.WARNING):
        getattr(LocalProcessHost(), method)(pgid)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
