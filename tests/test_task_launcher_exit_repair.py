"""TaskLauncher post-exit handling: repair turns, resume fallback, stall guard, spawn failure."""

from __future__ import annotations

import json
import logging
import shutil
import time
import uuid as uuid_mod
from pathlib import Path

import pytest

from ghdag.core.models.dag import Task
from ghdag.core.vocabulary import (
    DONE_CANCELLED,
    DONE_EMPTY_RESULT,
    DONE_RESUME_FAILED,
    DONE_SUCCESS,
    DONE_UNKNOWN_FAILURE,
)
from ghdag.dag import DagConfig, DagEngine
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.io.task_counts import read_counts
from ghdag.llm.session import SessionStore

BAD = "printf '```ghdag\\nstatus: bogus\\n```\\n'"
BAD_REPLIES = [
    pytest.param(BAD, id="unknown-status"),
    pytest.param("printf '```ghdag\\nstatus: failed\\n'", id="open-fence"),
    pytest.param("printf '```ghdag\\nstatus: ok\\n1: x\\n```\\n'", id="non-string-key"),
    pytest.param("printf '```ghdag\\nstatus: ok\\nafter: 2026-13-45\\n```\\n'", id="impossible-date"),
]
GOOD = "printf '```ghdag\\nstatus: ok\\n```\\n'"


def _script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "step.sh"
    path.write_text(body + "\n", encoding="utf-8")
    return path


def _make(tmp_path: Path, hooks=None, **kwargs) -> tuple[TaskLauncher, DagConfig]:
    kwargs.setdefault("poll_interval", 0.05)
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        quota_state_path=tmp_path / "quota-gate.json",
        launch_stagger=0.0,
        **kwargs,
    )
    (tmp_path / "exec.jsonl").write_text("", encoding="utf-8")
    return DagEngine(config, hooks)._launcher, config


def _task(command: str, **kwargs) -> tuple[str, Task]:
    uuid = str(uuid_mod.uuid4())
    return uuid, Task(uuid=uuid, command=command, **kwargs)


def _drain(launcher: TaskLauncher) -> None:
    for _ in range(300):
        launcher.check_completions()
        if launcher.running_count == 0:
            return
        time.sleep(0.02)


def _done(config: DagConfig, uuid: str) -> str:
    return (Path(config.exec_done_dir) / uuid).read_text(encoding="utf-8").strip()


def _record_session(tmp_path: Path, uuid: str, sid: str = "sid") -> None:
    SessionStore(tmp_path / ".sessions").record(uuid, "claude", sid)


def _audit_events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "audit.jsonl"
    if not path.is_file():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


class _FailureHooks(DefaultHooks):
    def __init__(self) -> None:
        super().__init__()
        self.failures: list[tuple] = []

    def on_task_failure(self, uuid, task, returncode, error, *args, **kwargs):
        self.failures.append((uuid, returncode, error))


class _EmptyRaises(_FailureHooks):
    def on_task_empty_result(self, *args, **kwargs):
        raise RuntimeError("boom-hook")


class _StartRaises(DefaultHooks):
    def on_task_start(self, *args, **kwargs):
        raise RuntimeError("boom-start")


# 1. Result after exit ------------------------------------------------------


def test_empty_result_is_reported(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    uuid, task = _task(f"true | tee {tmp_path / 'r.md'}", engine="claude")
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == DONE_EMPTY_RESULT


def test_shell_failure_writes_output_and_exit_code(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    result = tmp_path / "res.txt"
    uuid, task = _task("printf out; exit 3", engine="shell", result_path=str(result))
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == "3"
    assert result.read_text() == "out\nEXIT_CODE: 3\n"


def test_shell_failure_redacts_secret_and_keeps_exit_code(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    result = tmp_path / "res.txt"
    secret = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"
    uuid, task = _task(
        f"echo token={secret}; exit 3", engine="shell", result_path=str(result)
    )
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    text = result.read_text()
    assert secret not in text
    assert "[REDACTED:ghp]" in text
    assert text.splitlines()[-1] == "EXIT_CODE: 3"


def test_shell_failure_result_write_error_keeps_exit_code(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    launcher, config = _make(tmp_path)
    result = tmp_path / "nodir" / "res.txt"
    uuid, task = _task("exit 3", engine="shell", result_path=str(result))
    with caplog.at_level(logging.WARNING):
        # The launch gate only checks cwd, so the missing parent is hit post-exit.
        assert launcher.launch(uuid, task) is True
        _drain(launcher)
    assert _done(config, uuid) == "3"
    assert any("Failed to write failure result" in r.getMessage() for r in caplog.records)


# 2. Repair turn under the same uuid ---------------------------------------


@pytest.mark.parametrize("bad", BAD_REPLIES)
def test_bad_reply_gets_repair_turn_with_same_uuid(tmp_path: Path, bad: str) -> None:
    launcher, config = _make(tmp_path)
    order = tmp_path / "order.md"
    order.write_text("do it\n", encoding="utf-8")
    result = tmp_path / "result.md"
    script = _script(tmp_path, f"if grep -q violated; then {GOOD}; else {bad}; fi")
    uuid, task = _task(f"sh {script} x < {order} | tee {result}", engine="claude")
    _record_session(tmp_path, uuid)
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == "0"
    assert "status: ok" in result.read_text()
    assert (tmp_path / "result.md.repair1.md").read_text().startswith("```ghdag")
    orders = list(tmp_path.glob(f"*-claude-order-{uuid}-repair1.md"))
    assert len(orders) == 1
    assert "--resume 'sid'" in task.command
    assert str(orders[0]) in task.command
    # Counts are cleared on completion; the audit trail records the single turn.
    turns = [e for e in _audit_events(tmp_path) if e.get("event_type") == "llm.repair_turn"]
    assert [(e["uuid"], e["turn"]) for e in turns] == [(uuid, 1)]


@pytest.mark.parametrize("bad", BAD_REPLIES)
def test_repair_turn_unavailable_without_session(tmp_path: Path, bad: str) -> None:
    launcher, config = _make(tmp_path)
    order = tmp_path / "order.md"
    order.write_text("do it\n", encoding="utf-8")
    uuid, task = _task(
        f"sh {_script(tmp_path, bad)} x < {order} | tee {tmp_path / 'result.md'}",
        engine="claude",
    )
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == "PIPELINE_FAILED:REPLY_BLOCK_FAILED"
    assert read_counts(tmp_path, uuid).repair_turns == 0


def test_repair_relaunch_failure_falls_back_to_original_decision(
    tmp_path: Path,
) -> None:
    launcher, config = _make(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    order = tmp_path / "order.md"
    order.write_text("do it\n", encoding="utf-8")
    uuid, task = _task(
        f"sh {_script(tmp_path, 'rm -rf \"$PWD\"; ' + BAD)} x < {order}"
        f" | tee {tmp_path / 'result.md'}",
        engine="claude",
        cwd=str(work),
    )
    _record_session(tmp_path, uuid)
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    assert _done(config, uuid) == "PIPELINE_FAILED:REPLY_BLOCK_FAILED"
    state = json.loads((tmp_path / "quota-gate.json").read_text())
    assert uuid not in json.dumps(state.get("running_tasks", {}))


# 4. Stopped processes ------------------------------------------------------


@pytest.mark.skipif(
    shutil.which("ps") is None or shutil.which("mkfifo") is None,
    reason="needs ps and mkfifo",
)
@pytest.mark.parametrize("audit_is_dir", [False, True])
def test_stall_guard_terminates_stuck_cat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, audit_is_dir: bool
) -> None:
    monkeypatch.setattr("ghdag.dag.task_launcher.STALL_GUARD_STALL_SEC", 0.2)
    monkeypatch.setattr("ghdag.dag.task_launcher.STALL_GUARD_INTERVAL_SEC", 0.05)
    if audit_is_dir:
        (tmp_path / "audit.jsonl").mkdir()
    launcher, config = _make(tmp_path, task_timeout=60.0)
    fifo = tmp_path / "ff"
    uuid, task = _task(
        f"mkfifo {fifo}; bash -c 'snap=$(command cat <&3); echo fin' 3<>{fifo}",
        engine="cursor",
    )
    assert launcher.launch(uuid, task) is True
    started = time.monotonic()
    _drain(launcher)
    assert launcher.running_count == 0
    assert time.monotonic() - started < 30
    assert _done(config, uuid) == "0"
    if not audit_is_dir:
        events = [
            e for e in _audit_events(tmp_path) if e.get("event_type") == "stall_guard"
        ]
        assert [e["uuid"] for e in events] == [uuid]


def test_request_cancel_twice_is_cancelled_and_unknown_is_noop(
    tmp_path: Path,
) -> None:
    launcher, config = _make(tmp_path, kill_grace=2.0)
    uuid, task = _task("sleep 30")
    assert launcher.launch(uuid, task) is True
    launcher.request_cancel("unknown")
    launcher.request_cancel(uuid)
    launcher.request_cancel(uuid)
    _drain(launcher)
    assert _done(config, uuid) == DONE_CANCELLED


def test_mark_interrupted_all_skips_missing_running_file(tmp_path: Path) -> None:
    launcher, _config = _make(tmp_path)
    uuid, task = _task("sleep 30")
    assert launcher.launch(uuid, task) is True
    try:
        (tmp_path / "running" / f"{uuid}.json").unlink()
        assert launcher.mark_interrupted_all() == []
    finally:
        launcher.terminate_all()
        _drain(launcher)


# 5. Command cannot be started ---------------------------------------------


def test_spawn_failure_raises_and_releases_state(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, cwd=tmp_path / "gone")
    uuid_ok, ok = _task("sleep 0.2")
    # Launch the good task while the cwd still exists, then remove it.
    (tmp_path / "gone").mkdir()
    assert launcher.launch(uuid_ok, ok) is True
    (tmp_path / "gone").rmdir()

    parent, _ = _task("true")
    _record_session(tmp_path, parent)
    uuid, task = _task(
        "true < /dev/null", engine="claude", annotations={"resume_from_uuid": parent}
    )
    original = task.command
    with pytest.raises(FileNotFoundError):
        launcher.launch(uuid, task)
    assert launcher.running_count == 1
    assert not launcher.is_running(uuid)
    assert not launcher._running_path(uuid).exists()
    assert not launcher._pid_path(uuid).exists()
    state = json.loads((tmp_path / "quota-gate.json").read_text())
    assert uuid not in json.dumps(state.get("running_tasks", {}))
    assert task.command == original
    assert "_command_without_resume" not in task.annotations
    assert "resumed_session_id" not in task.annotations
    _drain(launcher)
    assert _done(config, uuid_ok) == "0"


# 6. Exception during completion handling -----------------------------------


def test_completion_handler_error_is_isolated_per_task(tmp_path: Path) -> None:
    hooks = _EmptyRaises()
    launcher, config = _make(tmp_path, hooks)
    uuid_a, a = _task(f"true | tee {tmp_path / 'a.md'}", engine="claude")
    uuid_b, b = _task("sleep 0.3")
    assert launcher.launch(uuid_a, a) is True
    assert launcher.launch(uuid_b, b) is True
    _drain(launcher)
    assert _done(config, uuid_a) == DONE_UNKNOWN_FAILURE
    assert _done(config, uuid_b) == "0"
    assert (uuid_a, -1, "boom-hook") in hooks.failures


def test_start_hook_error_with_audit_failure_still_launches(tmp_path: Path) -> None:
    (tmp_path / "audit.jsonl").mkdir()
    launcher, config = _make(tmp_path, _StartRaises())
    uuid, task = _task("true")
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == DONE_SUCCESS


# 7. Resume fallback after exit ---------------------------------------------

RESUME_SCRIPT = (
    "case \"$*\" in *--resume*) echo 'session not found' >&2; exit 1;; "
    "*) echo ok;; esac"
)


def _resume_task(tmp_path: Path, script: str, **ann: str) -> tuple[str, str, Task]:
    parent = str(uuid_mod.uuid4())
    _record_session(tmp_path, parent)
    order = tmp_path / "order.md"
    order.write_text("go\n", encoding="utf-8")
    uuid, task = _task(
        f"sh {_script(tmp_path, script)} x < {order} | tee {tmp_path / 'out.md'}",
        engine="claude",
        annotations={"resume_from_uuid": parent, **ann},
    )
    return parent, uuid, task


def test_resume_failure_falls_back_to_fresh_run(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    _parent, uuid, task = _resume_task(tmp_path, RESUME_SCRIPT)
    assert launcher.launch(uuid, task) is True
    assert "--resume" in task.command
    _drain(launcher)
    assert _done(config, uuid) == "0"
    assert task.annotations["_resume_fallback_launched"] == "true"


def test_resume_fallback_is_attempted_once(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    script = "echo 'session not found' >&2; exit 1"
    _parent, uuid, task = _resume_task(tmp_path, script)
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == "1"


def test_resume_required_failure_is_reported(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    _parent, uuid, task = _resume_task(tmp_path, RESUME_SCRIPT, resume_required="true")
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == DONE_RESUME_FAILED


# 8. Small post-exit branches -----------------------------------------------


def test_codex_without_json_marks_stream_fallback(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    uuid, task = _task("true", engine="codex", result_path=str(tmp_path / "r.txt"))
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert task.annotations["stream_fallback"] == "true"


def test_fail_gate_with_unwritable_result_path_still_marks_done(
    tmp_path: Path,
) -> None:
    launcher, config = _make(tmp_path)
    uuid, task = _task(
        "true",
        cwd=str(tmp_path / "missing"),
        result_path=str(tmp_path / "nodir" / "r.txt"),
    )
    assert launcher.launch(uuid, task) is False
    assert _done(config, uuid) == DONE_UNKNOWN_FAILURE


def test_control_file_cleanup_failure_does_not_stop_completion(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    launcher, config = _make(tmp_path)
    uuid, task = _task("sleep 0.2")
    assert launcher.launch(uuid, task) is True
    cancel_dir = tmp_path / "cancel" / uuid
    cancel_dir.mkdir(parents=True)
    (cancel_dir / "x").write_text("x")
    with caplog.at_level(logging.WARNING):
        _drain(launcher)
    assert _done(config, uuid) == "0"
    assert any(
        "Failed to remove control file" in r.getMessage() and "remove it by hand" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize("passthrough", [["A", "B"], "[bad"])
def test_odd_env_passthrough_values_still_launch(
    tmp_path: Path, passthrough
) -> None:
    launcher, config = _make(tmp_path)
    uuid, task = _task("true", annotations={"env_passthrough": passthrough})
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert _done(config, uuid) == "0"


def test_workflow_dir_annotation_reaches_child_env(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    out = tmp_path / "wf.txt"
    uuid, task = _task(
        f"sh -c 'printf %s \"$GHDAG_WORKFLOW_DIR\" > {out}'",
        annotations={"workflow_dir": "/some/wf"},
    )
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert out.read_text() == "/some/wf"


def test_repair_turn_is_deferred_when_breaker_has_tripped(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, max_consecutive_failures=1)
    order = tmp_path / "order.md"
    order.write_text("do it\n", encoding="utf-8")
    script = _script(tmp_path, f"if grep -q violated; then {GOOD}; else {BAD}; fi")
    uuid, task = _task(f"sh {script} x < {order} | tee {tmp_path}/result.md", engine="claude")
    _record_session(tmp_path, uuid)
    assert launcher.launch(uuid, task) is True
    assert launcher._circuit_breaker.record_failure() is True
    _drain(launcher)
    assert not (Path(config.exec_done_dir) / uuid).exists()
    assert not (tmp_path / "running" / f"{uuid}.json").exists()
    assert read_counts(launcher._state_dir(), uuid).rerun_pending is True
    assert launcher.is_running(uuid) is False
