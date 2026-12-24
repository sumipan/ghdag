"""Advisory lock behavior for file_lock call sites."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from ghdag.core.exceptions import InputFileNotFoundError
from ghdag.files.append import md_append
from ghdag.io import done, exec_jsonl
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.quota import QuotaGate

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
_NOW = datetime.now(timezone.utc)

_HOLDER_SCRIPT = r"""
import sys, time
from ghdag.io.atomic import file_lock
path = sys.argv[1]
with file_lock(path):
    print("locked", flush=True)
    time.sleep(3600)
"""


def _start_lock_holder(lock_path: Path) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER_SCRIPT, str(lock_path)],
        stdout=subprocess.PIPE,
        text=True,
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_SRC)},
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "locked"
    return proc


def _stop_lock_holder(proc: subprocess.Popen[str]) -> None:
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=10)


def _assert_nb_exclusive_blocked(lock_path: Path) -> None:
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def _assert_operation_holds_lock(lock_path: Path, operation) -> None:
    holder = _start_lock_holder(lock_path)
    try:
        errors: list[BaseException] = []

        def _run() -> None:
            try:
                operation()
            except BaseException as exc:  # pragma: no cover - propagated after join
                errors.append(exc)

        thread = threading.Thread(target=_run)
        thread.start()
        for _ in range(50):
            if not thread.is_alive():
                pytest.fail(
                    "operation finished while lock holder still active; "
                    "it does not block on the lock during its critical section"
                )
            time.sleep(0.02)
        assert thread.is_alive()
        _assert_nb_exclusive_blocked(lock_path)
        _stop_lock_holder(holder)
        thread.join(timeout=30)
        assert not thread.is_alive()
        if errors:
            raise errors[0]
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()


def test_exec_jsonl_read_blocks_while_path_locked_exclusively(tmp_path: Path) -> None:
    path = tmp_path / "exec.jsonl"
    path.write_text('{"uuid":"u","command":"c"}\n', encoding="utf-8")

    def _read() -> None:
        assert exec_jsonl.read(path) == path.read_text(encoding="utf-8")

    _assert_operation_holds_lock(path, _read)


def test_mark_done_blocks_while_marker_locked_exclusively(tmp_path: Path) -> None:
    done_dir = tmp_path / "done"
    done_dir.mkdir()
    marker = done_dir / "task-uuid"
    marker.touch()

    def _mark() -> None:
        done.mark_done(done_dir, "task-uuid", 0)
        assert marker.read_text(encoding="utf-8") == "0"

    _assert_operation_holds_lock(marker, _mark)


def test_quota_report_blocks_while_lock_file_locked_exclusively(tmp_path: Path) -> None:
    state_path = tmp_path / "quota-gate.json"
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    gate = QuotaGate(state_path)

    def _report() -> None:
        gate.report(engine="claude", status="paused", observed_at=_NOW)

    _assert_operation_holds_lock(lock_path, _report)


def test_exec_jsonl_read_missing_does_not_create_file(tmp_path: Path) -> None:
    path = tmp_path / "exec.jsonl"
    with pytest.raises(FileNotFoundError):
        exec_jsonl.read(path)
    assert not path.exists()


def test_md_append_missing_does_not_create_file(tmp_path: Path) -> None:
    with pytest.raises(InputFileNotFoundError):
        md_append("missing.md", "Section", "body", repo_root=tmp_path)
    assert not (tmp_path / "missing.md").exists()


def test_quota_state_file_matches_json_dumps(tmp_path: Path) -> None:
    state_path = tmp_path / "quota-gate.json"
    gate = QuotaGate(state_path)
    gate.report(engine="claude", status="paused", observed_at=_NOW)
    state = gate.read_state()
    expected = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
    assert state_path.read_text(encoding="utf-8") == expected


def test_increment_generation_increments_per_key(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path, tmp_path / "exec.jsonl")
    assert queue.increment_generation("workflow", "handler", 42) == 1
    assert queue.increment_generation("workflow", "handler", 42) == 2