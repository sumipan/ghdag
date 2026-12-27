"""request_cancel writes the cancel marker; the CLI and the runner honour it."""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid as uuid_mod
from pathlib import Path

import pytest

import ghdag.dag
from ghdag.cli.commands.cancel import cmd_cancel
from ghdag.core.exceptions import GhdagError
from ghdag.core.vocabulary import DONE_CANCELLED
from ghdag.dag import DagConfig, DagEngine, request_cancel


def _running(queue_dir: Path, uuid: str) -> None:
    (queue_dir / "running").mkdir(parents=True, exist_ok=True)
    (queue_dir / "running" / f"{uuid}.json").write_text("{}", encoding="utf-8")


def test_exported() -> None:
    import ghdag.dag.cancel as mod

    assert "request_cancel" in ghdag.dag.__all__
    assert ghdag.dag.request_cancel is mod.request_cancel


def test_default_writes_empty_marker(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    path = request_cancel(tmp_path, uuid)
    assert path == tmp_path / "cancel" / uuid
    assert path.is_file()
    assert path.read_text(encoding="utf-8") == ""


def test_require_running_rejects_unknown(tmp_path: Path) -> None:
    with pytest.raises(GhdagError) as exc:
        request_cancel(tmp_path, "abc", require_running=True)
    assert exc.value.code == "TASK_NOT_RUNNING"
    assert not (tmp_path / "cancel" / "abc").exists()


def test_require_running_accepts_running(tmp_path: Path) -> None:
    _running(tmp_path, "abc")
    assert request_cancel(tmp_path, "abc", require_running=True).is_file()


def test_require_running_accepts_waiting_gate(tmp_path: Path) -> None:
    (tmp_path / "exclusive.json").write_text(
        json.dumps({"uuid": "abc", "state": "waiting"}), encoding="utf-8"
    )
    assert request_cancel(tmp_path, "abc", require_running=True).is_file()


def test_cli_running(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _running(tmp_path, "abc")
    cmd_cancel(argparse.Namespace(uuid=" abc ", state_dir=str(tmp_path)))
    assert capsys.readouterr().out.strip() == "cancel requested: abc"
    assert (tmp_path / "cancel" / "abc").is_file()


def test_cli_not_running(tmp_path: Path) -> None:
    with pytest.raises(GhdagError) as exc:
        cmd_cancel(argparse.Namespace(uuid="abc", state_dir=str(tmp_path)))
    assert exc.value.code == "TASK_NOT_RUNNING"
    assert "not running: abc" in str(exc.value)


def test_runner_cancels_task(tmp_path: Path) -> None:
    uuid = str(uuid_mod.uuid4())
    exec_jsonl = tmp_path / "exec.jsonl"
    record = {
        "uuid": uuid,
        "command": "sleep 30",
        "depends": [],
        "result_path": str(tmp_path / f"result-{uuid}.md"),
        "idempotency_key": "wf:h:1",
        "annotations": {"step_name": "sleeper"},
    }
    exec_jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
    config = DagConfig(exec_jsonl_path=exec_jsonl, poll_interval=0.05, launch_stagger=0.0)
    engine = DagEngine(config)
    thread = threading.Thread(target=engine.run, daemon=True)
    thread.start()
    running = tmp_path / "running" / f"{uuid}.json"
    done = tmp_path / "done" / uuid
    try:
        while not running.exists():
            time.sleep(0.05)
        request_cancel(tmp_path, uuid)
        while not done.exists():
            time.sleep(0.05)
        assert done.read_text(encoding="utf-8") == DONE_CANCELLED
    finally:
        engine._shutdown = True
        thread.join(timeout=10)


def test_cli_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from ghdag.cli.main import main

    _running(tmp_path, "abc")
    main(["dag", "cancel", "abc", "--state-dir", str(tmp_path), "--json"])
    assert json.loads(capsys.readouterr().out) == {"uuid": "abc", "cancel_requested": True}
