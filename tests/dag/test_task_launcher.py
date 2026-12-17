"""Tests for ghdag.dag.engine — §5.4 acceptance criteria."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ghdag.core import engine_spec
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.core.vocabulary import DONE_UNKNOWN_FAILURE
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.completion_apply import stderr_payload_bytes
from ghdag.dag.engine import DagEngine
from ghdag.dag.launch_gates import GateVerdict, LaunchPlan
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.io.done import read_done_content
from ghdag.quota import AdmissionDecision, QuotaGate


def _make_launcher(tmp_path: Path, *, cwd: Path | None = None):
    from ghdag.dag.circuit_breaker import CircuitBreakerPolicy

    done = tmp_path / "jobs" / "done"
    done.mkdir(parents=True)
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=done,
        cwd=str(cwd) if cwd is not None else None,
    )
    hooks = MagicMock()
    return TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )








@patch("ghdag.dag._process_host.subprocess.Popen")
def test_unverified_engine_spawn_logs_warning_once(
    mock_popen: MagicMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refs #6937 — TaskLauncher warns once per process for unverified engines."""
    engine_name = "sample-unverified-spawn"
    proc = MagicMock()
    proc.pid = 1
    proc.stderr = None
    mock_popen.return_value = proc
    monkeypatch.setattr(engine_spec, "_WARNED_ENGINES", set())
    monkeypatch.setitem(
        ENGINE_SPECS,
        engine_name,
        EngineSpec(
            name=engine_name,
            cli="sample-unverified-cli",
            input_mode=InputMode.STDIN,
            prompt_flag=PromptFlag.FLAG_ONLY,
            prompt_flag_token="-p",
            model_flag="--model",
            default_model="m",
            verified=False,
        ),
    )
    launcher = _make_launcher(tmp_path)
    task = Task(
        uuid="g1",
        command="sample-unverified-cli -p hi",
        engine=engine_name,
    )
    with caplog.at_level(logging.WARNING, logger="ghdag.core.engine_spec"):
        launcher._spawn("g1", task, task.command, engine_name, None)
        launcher._spawn("g2", task, task.command, engine_name, None)
    unverified_warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and engine_name in r.message
    ]
    assert len(unverified_warnings) == 1


def test_popen_failure_restores_command_without_resume(tmp_path: Path) -> None:
    """Issue #6081: Popen failure rolls back injected resume command and quota reservation."""
    launcher = _make_launcher(tmp_path)
    launcher._session_store.record("parent-uuid", "claude", "sess-parent")
    original_command = "claude -p 'continue'"
    task = Task(
        uuid="child-uuid",
        command=original_command,
        engine="claude",
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    with patch(
        "ghdag.dag._process_host.subprocess.Popen",
        side_effect=OSError("boom"),
    ):
        with pytest.raises(OSError):
            launcher.launch("child-uuid", task)

    assert task.command == original_command
    assert "_command_without_resume" not in task.annotations
    assert "resumed_session_id" not in task.annotations
    assert "child-uuid" not in launcher._quota_gate.snapshot().running_tasks




def _log_message_count(records: list[logging.LogRecord], needle: str) -> int:
    return sum(1 for record in records if needle in record.message)




def test_quota_deferred_log_is_emitted_once_for_same_reason(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue #6502 AC2: repeated quota denial for the same reason logs deferred once."""
    launcher = _make_launcher(tmp_path)
    task = Task(uuid="quota-uuid", command="claude -p ok", engine="claude")
    denied = AdmissionDecision(
        allowed=False,
        status="PAUSED",
        reason="budget: weekly cap",
        resume_at=None,
    )

    with patch.object(launcher._quota_gate, "begin_run", return_value=denied), caplog.at_level(
        logging.DEBUG, logger="ghdag.dag.task_launcher"
    ):
        assert launcher.launch("quota-uuid", task) is False
        assert launcher.launch("quota-uuid", task) is False

    assert sum(r.levelno == logging.WARNING for r in caplog.records) == 0
    assert _log_message_count(caplog.records, "launch deferred by quota gate") == 1
    deferred = [r for r in caplog.records if "launch deferred by quota gate" in r.message]
    assert [r.levelno for r in deferred] == [logging.INFO]








class _PolicyWaitGate:
    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        return GateVerdict(
            "wait",
            reason="blocked by policy",
            log_level=logging.WARNING,
        )


def test_gate_verdict_log_level_drives_wait_logging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Refs sumipan/ghdag#8977 AC4."""
    launcher = _make_launcher(tmp_path)
    launcher._gates = [_PolicyWaitGate()]
    task = Task(uuid="policy-wait", command="echo ok", engine="shell")
    with caplog.at_level(logging.WARNING, logger="ghdag.dag.task_launcher"):
        assert launcher.launch("policy-wait", task) is False
        assert launcher.launch("policy-wait", task) is False
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].message == "blocked by policy"


class _SyntheticFailGate:
    def check(self, uuid: str, task: Task, plan: LaunchPlan) -> GateVerdict:
        return GateVerdict(
            "fail",
            done_code=DONE_UNKNOWN_FAILURE,
            failure_message="synthetic launch failure",
        )


def test_gate_verdict_failure_message_drives_failure_reporting(
    tmp_path: Path,
) -> None:
    """Refs sumipan/ghdag#8977 AC5."""
    launcher = _make_launcher(tmp_path)
    launcher._gates = [_SyntheticFailGate()]
    done = tmp_path / "jobs" / "done"
    result_path = tmp_path / "jobs" / "result.md"
    task = Task(
        uuid="synthetic-fail",
        command="echo fail",
        result_path=str(result_path),
    )
    assert launcher.launch("synthetic-fail", task) is False
    assert result_path.read_text(encoding="utf-8") == (
        "ghdag: synthetic launch failure\n"
    )
    assert read_done_content(done, "synthetic-fail") == DONE_UNKNOWN_FAILURE
    launcher._hooks.on_task_failure.assert_called_once()
    args = launcher._hooks.on_task_failure.call_args[0]
    assert args[2] == -1
    assert args[3] == "synthetic launch failure"


def _wait_launcher_idle(launcher: TaskLauncher, uuid: str) -> None:
    rt = launcher._running.get(uuid)
    if rt is not None:
        rt.proc.wait()
    launcher.check_completions()
    assert uuid not in launcher._running, f"task {uuid} did not finish"


@pytest.mark.parametrize(
    ("task_cwd", "expected"),
    [
        ("task_dir", "task_dir"),
        (None, "config_dir"),
    ],
    ids=["task_cwd_overrides", "config_cwd_default"],
)
def test_task_cwd_overrides_config_cwd(
    tmp_path: Path,
    task_cwd: str | None,
    expected: str,
) -> None:
    """Refs #10077 AC2."""
    config_dir = tmp_path / "config_dir"
    task_dir = tmp_path / "task_dir"
    config_dir.mkdir()
    task_dir.mkdir()
    launcher = _make_launcher(tmp_path, cwd=config_dir)
    result = tmp_path / "pwd-out.txt"
    kwargs: dict[str, object] = {
        "uuid": "pwd-task",
        "command": f"pwd > {result}",
    }
    if task_cwd is not None:
        kwargs["cwd"] = str(task_dir)
    task = Task(**kwargs)
    assert launcher.launch("pwd-task", task) is True
    _wait_launcher_idle(launcher, "pwd-task")
    want = os.path.realpath(str(task_dir if expected == "task_dir" else config_dir))
    got = os.path.realpath(result.read_text(encoding="utf-8").strip())
    assert got == want


# --- Failure stderr artifacts ---


def _run_engine_to_completion(
    engine: DagEngine,
    *,
    done_dir: Path,
    task_uuids: tuple[str, ...],
) -> None:
    """Run engine.run() on a daemon thread until listed tasks have done markers."""
    thread = threading.Thread(target=engine.run, daemon=True)
    thread.start()
    while thread.is_alive():
        if all((done_dir / uid).exists() for uid in task_uuids):
            engine._shutdown = True
        thread.join(0.05)
    engine._shutdown = True
    thread.join()


def test_task_completion_records_claude_quota_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #6717 — task stdout rate_limit_event is stored on quota gate."""
    import os
    import stat

    fixture = (
        Path(__file__).resolve().parent.parent
        / "fixtures"
        / "claude_stream_rate_limit_event.jsonl"
    ).read_text(encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(
        f"""#!/bin/sh
cat <<'EOF'
{fixture}
EOF
""",
        encoding="utf-8",
    )
    claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    uuid = "quota-usage-uuid"
    jobs = tmp_path / "jobs"
    done = jobs / "done"
    done.mkdir(parents=True)
    quota_path = jobs / "quota-gate.json"
    exec_jsonl = tmp_path / "exec.jsonl"
    exec_jsonl.write_text(
        json.dumps(
            {
                "uuid": uuid,
                "command": "claude -p hi",
                "depends": [],
                "engine": "claude",
                "result_path": str(tmp_path / "result.md"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    config = DagConfig(
        exec_jsonl_path=str(exec_jsonl),
        exec_done_dir=str(done),
        poll_interval=0.05,
        launch_stagger=0.0,
        lock_file=str(tmp_path / "lock"),
        quota_state_path=str(quota_path),
        quota_audit_path=str(jobs / "quota-audit.jsonl"),
    )
    engine = DagEngine(config, AuditHooks(audit_path=jobs / "audit.jsonl"))
    _run_engine_to_completion(engine, done_dir=done, task_uuids=(uuid,))
    gate = QuotaGate(quota_path)
    usage = gate.snapshot().usage.get("claude")
    assert usage is not None
    assert any(w.window_minutes == 300 and w.used_percent == 34.0 for w in usage.windows)










def test_persisted_stderr_keeps_one_mib_tail() -> None:
    """Oversized stderr keeps a <=1 MiB tail with an end marker."""
    marker = "TAIL_MARKER_END"
    prefix = "x" * 1_048_576
    payload = stderr_payload_bytes(prefix + marker)
    assert len(payload) <= 1_048_576
    assert payload.endswith(marker.encode("utf-8"))


def test_state_paths_use_done_parent(tmp_path: Path) -> None:
    """Issue #7548 AC1 — control paths share exec_done_dir's parent as state root."""
    from ghdag.dag.circuit_breaker import CircuitBreakerPolicy

    state_root = tmp_path / "state"
    done = state_root / "done"
    done.mkdir(parents=True)
    config = DagConfig(
        exec_jsonl_path=state_root / "exec.jsonl",
        exec_done_dir=done,
    )
    hooks = MagicMock()
    launcher = TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )
    resolved = state_root.resolve()
    uuid = "state-path-check"

    assert launcher._state_dir().resolve() == resolved
    assert launcher._session_store._store_dir.resolve().parent == resolved
    assert launcher._quota_gate._state_path.resolve().parent == resolved
    assert launcher._queue_audit_path().resolve().parent == resolved
    assert launcher._running_path(uuid).parent.parent == resolved
    assert launcher._quota_waiting_path(uuid).parent.parent == resolved
    assert launcher._cancel_path(uuid).parent.parent == resolved
    assert launcher._events_path(uuid).parent.parent == resolved




