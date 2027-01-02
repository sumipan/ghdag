"""TaskLauncher launch gates, env policy, timeout, redaction, terminate_all, carry-over."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid as uuid_mod
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.core.models.dag import Task
from ghdag.core.vocabulary import (
    DONE_CANCELLED,
    DONE_RESUME_UNAVAILABLE_PREFIX,
    DONE_SKIPPED_MISSING_INPUT,
    DONE_SUCCESS,
    DONE_TIMEOUT,
    DONE_UNKNOWN_FAILURE,
)
from ghdag.dag import DagConfig, DagEngine
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.io.audit import AuditWriteError
from ghdag.io.redact import init_redact_patterns
from ghdag.io.task_counts import TaskCounts, read_counts, write_counts


def _make(tmp_path: Path, hooks=None, **kwargs) -> tuple[TaskLauncher, DagConfig]:
    kwargs.setdefault("poll_interval", 0.05)
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        quota_state_path=tmp_path / "quota-gate.json",
        launch_stagger=0.0,
        **kwargs,
    )
    (tmp_path / "exec.jsonl").write_text("", encoding="utf-8")
    engine = DagEngine(config, hooks)
    return engine._launcher, config


def _task(command: str, **kwargs) -> tuple[str, Task]:
    uuid = str(uuid_mod.uuid4())
    return uuid, Task(uuid=uuid, command=command, **kwargs)


def _drain(launcher: TaskLauncher) -> None:
    for _ in range(200):
        launcher.check_completions()
        if launcher.running_count == 0:
            return
        time.sleep(0.02)


def _done(config: DagConfig, uuid: str) -> str:
    return (Path(config.exec_done_dir) / uuid).read_text(encoding="utf-8").strip()


def _wait_file(path: Path, launcher: TaskLauncher) -> None:
    _drain(launcher)
    assert launcher.running_count == 0
    assert path.exists()


def _write_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    (tmp_path / ".ghdag").mkdir(exist_ok=True)
    (tmp_path / ".ghdag" / "config.yml").write_text(body, encoding="utf-8")
    monkeypatch.chdir(tmp_path)


def test_wait_gate_logs_defer_reason_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    launcher, _config = _make(tmp_path)
    launcher.quota_gate.report(
        engine="claude",
        status="paused",
        observed_at=datetime.now(timezone.utc),
        resume_at=datetime.now(timezone.utc) + timedelta(hours=1),
        reason="test pause",
        kind="failure",
    )
    uuid, task = _task("sleep 30", engine="claude")
    with caplog.at_level(logging.INFO):
        assert launcher.launch(uuid, task) is False
        assert launcher.launch(uuid, task) is False
    assert not launcher.is_running(uuid)
    assert launcher.running_count == 0
    deferred = [r for r in caplog.records if "deferred by quota gate" in r.getMessage()]
    assert len(deferred) == 1


def test_fail_gate_missing_cwd_marks_done_and_records_reason(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    result = tmp_path / "result.txt"
    uuid, task = _task(
        "true", cwd=str(tmp_path / "missing"), result_path=str(result)
    )
    assert launcher.launch(uuid, task) is False
    assert launcher.running_count == 0
    assert _done(config, uuid) == DONE_UNKNOWN_FAILURE
    assert "TASK_CWD_MISSING" in result.read_text(encoding="utf-8")


def test_fail_gate_missing_stdin_file_marks_done_and_skips(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    missing = tmp_path / "nope.txt"
    uuid, task = _task(f"cat < {missing}")
    assert launcher.launch(uuid, task) is False
    assert not launcher.is_running(uuid)
    assert _done(config, uuid) == DONE_SKIPPED_MISSING_INPUT


def test_env_policy_denies_matching_variables_except_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_settings(tmp_path, monkeypatch, "task_env_deny:\n  - 'SECRET_*'\n")
    monkeypatch.setenv("SECRET_DENIED", "d")
    monkeypatch.setenv("SECRET_ALLOWED", "a")
    launcher, config = _make(tmp_path)
    out = tmp_path / "env.txt"
    uuid, task = _task(
        f"sh -c 'env > {out}'",
        annotations={"env_passthrough": "SECRET_ALLOWED"},
    )
    assert launcher.launch(uuid, task) is True
    _wait_file(out, launcher)
    names = {line.split("=", 1)[0] for line in out.read_text().splitlines()}
    assert "SECRET_DENIED" not in names
    assert "SECRET_ALLOWED" in names
    assert "GHDAG_TASK_UUID" in names
    assert _done(config, uuid) == DONE_SUCCESS


def _fake_cli_env_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    out = tmp_path / f"{name}-env.txt"
    cli = bin_dir / name
    cli.write_text(f"#!/bin/sh\nenv > {out}\n", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", raising=False)
    return out


def test_claude_task_gets_launch_env_even_when_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_settings(tmp_path, monkeypatch, "task_env_deny:\n  - 'CLAUDE_*'\n")
    out = _fake_cli_env_test(tmp_path, monkeypatch, "claude")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", "0")
    launcher, _config = _make(tmp_path)
    uuid, task = _task("claude -p x", engine="claude")
    assert launcher.launch(uuid, task) is True
    _wait_file(out, launcher)
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" in out.read_text().splitlines()


def test_shell_task_has_no_launch_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", raising=False)
    launcher, _config = _make(tmp_path)
    out = tmp_path / "env.txt"
    uuid, task = _task(f"sh -c 'env > {out}'", engine="shell")
    assert launcher.launch(uuid, task) is True
    _wait_file(out, launcher)
    names = {line.split("=", 1)[0] for line in out.read_text().splitlines()}
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" not in names


def test_per_task_timeout_overrides_config_default(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, task_timeout=3600.0, kill_grace=2.0)
    uuid, task = _task("sleep 30", annotations={"timeout_sec": "0.2"})
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    assert _done(config, uuid) == DONE_TIMEOUT


def test_stream_reader_redacts_secret_in_events(tmp_path: Path) -> None:
    init_redact_patterns(None)
    launcher, _config = _make(tmp_path)
    secret = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"
    assert len(secret) == 40
    result = tmp_path / "result.txt"
    uuid, task = _task(
        f"sh -c 'echo token={secret}'",
        engine="claude",
        result_path=str(result),
    )
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    events = (tmp_path / "events" / f"{uuid}.jsonl").read_text(encoding="utf-8")
    assert secret not in events
    assert "[REDACTED:" in events


def test_stream_reader_redacts_secret_in_result(tmp_path: Path) -> None:
    init_redact_patterns(None)
    launcher, _config = _make(tmp_path)
    secret = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"
    result = tmp_path / "result.txt"
    uuid, task = _task(
        f"sh -c 'echo token={secret}'",
        engine="claude",
        result_path=str(result),
    )
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    assert not result.exists() or secret not in result.read_text(encoding="utf-8")


def test_streaming_engine_reply_secret_is_redacted_in_result(tmp_path: Path) -> None:
    init_redact_patterns(None)
    launcher, _config = _make(tmp_path)
    secret = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"
    result = tmp_path / "result.txt"
    line = json.dumps({"type": "result", "result": f"before {secret} after"})
    script = tmp_path / "emit.sh"
    script.write_text(f"#!/bin/sh\ncat <<'EOF'\n{line}\nEOF\n", encoding="utf-8")
    uuid, task = _task(f"sh {script}", engine="claude", result_path=str(result))
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert result.read_text(encoding="utf-8") == "before [REDACTED:ghp] after"


def test_terminate_all_stops_every_running_task_by_signal(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, kill_grace=5.0)
    pid_files = []
    uuids = []
    for i in range(2):
        pid_file = tmp_path / f"pid{i}.txt"
        uuid, task = _task(f"sh -c 'echo $$ > {pid_file}; exec sleep 30'")
        assert launcher.launch(uuid, task) is True
        pid_files.append(pid_file)
        uuids.append(uuid)
    for _ in range(200):
        if all(f.exists() and f.read_text().strip() for f in pid_files):
            break
        time.sleep(0.02)
    pids = [int(f.read_text().strip()) for f in pid_files]
    assert launcher.running_count == 2
    launcher.terminate_all()
    _drain(launcher)
    assert launcher.running_count == 0
    for uuid, pid in zip(uuids, pids):
        assert not launcher.is_running(uuid)
        marker = Path(config.exec_done_dir) / uuid
        assert not marker.exists() or _done(config, uuid) != DONE_SUCCESS
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_previous_attempt_carried_over_and_cleared(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    queue_dir = Path(config.exec_done_dir).parent
    uuid, task = _task("true")
    out = tmp_path / "prev.txt"
    task.command = f"sh -c 'printf %s \"$GHDAG_PREVIOUS_ATTEMPT\" > {out}'"
    write_counts(queue_dir, uuid, TaskCounts(rerun_pending=True))
    assert launcher.launch(uuid, task) is True
    assert read_counts(queue_dir, uuid).rerun_pending is False
    _wait_file(out, launcher)
    assert out.read_text(encoding="utf-8") == "interrupted"


def test_invalid_timeout_annotation_falls_back_to_config_default(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, task_timeout=0.2, kill_grace=2.0)
    uuid, task = _task("sleep 30", annotations={"timeout_sec": "not-a-number"})
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    assert _done(config, uuid) == DONE_TIMEOUT


@pytest.mark.parametrize("passthrough", ['["SECRET_KEEP"]', "SECRET_KEEP, OTHER"])
def test_env_passthrough_accepts_json_list_and_comma_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, passthrough: str
) -> None:
    _write_settings(tmp_path, monkeypatch, "task_env_deny:\n  - 'SECRET_*'\n")
    monkeypatch.setenv("SECRET_KEEP", "k")
    monkeypatch.setenv("SECRET_DROP", "d")
    launcher, _config = _make(tmp_path)
    out = tmp_path / "env.txt"
    uuid, task = _task(
        f"sh -c 'env > {out}'", annotations={"env_passthrough": passthrough}
    )
    assert launcher.launch(uuid, task) is True
    _wait_file(out, launcher)
    names = {line.split("=", 1)[0] for line in out.read_text().splitlines()}
    assert "SECRET_KEEP" in names
    assert "SECRET_DROP" not in names


def test_stop_escalates_to_kill_after_grace(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, kill_grace=0.1)
    ready = tmp_path / "ready.txt"
    uuid, task = _task(
        f"sh -c 'trap \"\" TERM; touch {ready}; while :; do sleep 0.05; done'",
        annotations={"timeout_sec": "0.3"},
    )
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    assert _done(config, uuid) == DONE_TIMEOUT


def test_request_cancel_stops_task_and_marks_cancelled(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, kill_grace=2.0)
    uuid, task = _task("sleep 30")
    assert launcher.launch(uuid, task) is True
    launcher.request_cancel(uuid)
    _drain(launcher)
    assert launcher.running_count == 0
    assert _done(config, uuid) == DONE_CANCELLED


def test_mark_interrupted_all_records_running_tasks(tmp_path: Path) -> None:
    launcher, _config = _make(tmp_path, kill_grace=2.0)
    uuid, task = _task("sleep 30")
    assert launcher.launch(uuid, task) is True
    try:
        assert launcher.mark_interrupted_all() == [uuid]
    finally:
        launcher.terminate_all()
        _drain(launcher)
    assert launcher.running_count == 0


def test_failing_start_hook_does_not_stop_launch(tmp_path: Path) -> None:
    class Boom(DefaultHooks):
        def on_task_start(self, uuid, task):
            raise RuntimeError("hook exploded")

    launcher, config = _make(tmp_path, hooks=Boom())
    uuid, task = _task("true")
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    assert _done(config, uuid) == DONE_SUCCESS
    audit = Path(config.audit_path).read_text(encoding="utf-8")
    assert "hook exploded" in audit
    assert "task_start_hook_failed" in audit


def test_custom_start_hook_audit_write_error_stops_launch(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    audit.mkdir()

    class Writes(DefaultHooks):
        def on_task_start(self, uuid, task):
            AuditHooks(audit).on_task_start(uuid, task)

    launcher, config = _make(tmp_path, hooks=Writes())
    uuid, task = _task("true")
    with pytest.raises(AuditWriteError):
        launcher.launch(uuid, task)
    assert launcher.running_count == 0
    assert not (tmp_path / "running" / f"{uuid}.json").exists()
    assert not (Path(config.exec_done_dir) / uuid).exists()


def test_unwritable_audit_path_stops_launch_cleanly(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path, hooks=AuditHooks(audit_path=tmp_path / "audit.jsonl"))
    Path(config.audit_path).mkdir()
    uuid, task = _task("true")
    with pytest.raises(AuditWriteError):
        launcher.launch(uuid, task)
    assert launcher.running_count == 0
    assert not (tmp_path / "running" / f"{uuid}.json").exists()
    assert not (Path(config.exec_done_dir) / uuid).exists()
    assert uuid not in launcher.quota_gate.read_state().get("running_tasks", {})


@pytest.mark.parametrize("command", ["true", "false"])
def test_check_completions_audit_write_error_keeps_running_file(
    tmp_path: Path, command: str
) -> None:
    launcher, config = _make(tmp_path, hooks=AuditHooks(audit_path=tmp_path / "audit.jsonl"))
    uuid, task = _task(command)
    assert launcher.launch(uuid, task) is True
    audit_file = Path(config.audit_path)
    audit_file.unlink()
    audit_file.mkdir()
    with pytest.raises(AuditWriteError):
        for _ in range(200):
            launcher.check_completions()
            time.sleep(0.02)
    assert (tmp_path / "running" / f"{uuid}.json").exists()
    assert not (Path(config.exec_done_dir) / uuid).exists()


def test_spawn_failure_writes_task_spawn_failed(tmp_path: Path, monkeypatch) -> None:
    launcher, config = _make(tmp_path, hooks=AuditHooks(audit_path=tmp_path / "audit.jsonl"))
    uuid, task = _task("true")

    def boom(*_a, **_k):
        raise OSError("no exec")

    monkeypatch.setattr(launcher, "_spawn_recorded", boom)
    with pytest.raises(OSError):
        launcher.launch(uuid, task)
    lines = Path(config.audit_path).read_text(encoding="utf-8").splitlines()
    recs = [json.loads(line) for line in lines]
    assert [r["event_type"] for r in recs] == ["task_started", "task_spawn_failed"]
    assert recs[1]["uuid"] == uuid


def test_stream_events_reach_progress_hook(tmp_path: Path) -> None:
    init_redact_patterns(None)
    seen: list[dict] = []

    class Recorder(DefaultHooks):
        def on_task_progress(self, uuid, event):
            seen.append(event)

    launcher, _config = _make(tmp_path, hooks=Recorder())
    uuid, task = _task(
        "echo '{\"type\":\"ping\"}'; echo not-json",
        engine="claude",
        result_path=str(tmp_path / "result.txt"),
    )
    assert launcher.launch(uuid, task) is True
    _drain(launcher)
    assert launcher.running_count == 0
    assert {"type": "ping"} in seen


def test_required_resume_without_session_fails_launch(tmp_path: Path) -> None:
    launcher, config = _make(tmp_path)
    result = tmp_path / "result.txt"
    uuid, task = _task(
        "true",
        result_path=str(result),
        annotations={"resume_required": "true", "resume_from_uuid": "no-such-parent"},
    )
    assert launcher.launch(uuid, task) is False
    assert launcher.running_count == 0
    assert _done(config, uuid).startswith(DONE_RESUME_UNAVAILABLE_PREFIX)
    assert DONE_RESUME_UNAVAILABLE_PREFIX in result.read_text(encoding="utf-8")


def test_launch_log_redacts_command_but_process_gets_raw(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    init_redact_patterns(None)
    token = "ghp_" + "A" * 36
    launcher, _config = _make(tmp_path)
    out = tmp_path / "out.txt"
    uuid, task = _task(f"echo {token} > {out}")
    with caplog.at_level(logging.DEBUG):
        assert launcher.launch(uuid, task) is True
        _wait_file(out, launcher)
    assert any("Launching" in r.getMessage() for r in caplog.records)
    assert all(token not in r.getMessage() for r in caplog.records)
    assert out.read_text(encoding="utf-8").strip() == token
