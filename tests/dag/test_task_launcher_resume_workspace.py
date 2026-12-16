"""Resume workspace binding for registered engines (sumipan/ghdag#8339)."""

from __future__ import annotations

import io
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ghdag.core.capabilities import Permission
from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.launch_gates import apply_resume
from ghdag.dag.models import DagConfig, Task, _RunningProcess
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.llm.registry import register_engine

_RESUME_ENGINE = "sample-resume-ws"
_ADAPTER_MODULE = "ghdag._test_sample_resume_ws_adapter"
_PERM_MODULE = "ghdag._test_sample_resume_ws_perm"


@pytest.fixture(autouse=True)
def sample_resume_ws_engine(monkeypatch: pytest.MonkeyPatch):
    def build_flags(
        permission: Permission, dangerously_skip_permissions: bool
    ) -> list[str]:
        bypass = (
            dangerously_skip_permissions
            or permission.permission_mode == "bypassPermissions"
        )
        flags: list[str] = []
        if bypass:
            flags.append("--dangerously-skip-permissions")
        else:
            flags.append("--mode=accept-edits")
        flags += ["--input-format", "stream-json", "--output-format", "stream-json"]
        return flags

    perm_mod = types.ModuleType(_PERM_MODULE)
    perm_mod.build_flags = build_flags
    monkeypatch.setitem(sys.modules, _PERM_MODULE, perm_mod)

    class SampleAdapter:
        def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
            return stdout

        def extract_token_usage(self, stdout: bytes, stderr: bytes):
            return None

        def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple:
            return ()

        def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
            return None

        def extract_error(self, stdout: bytes, stderr: bytes):
            return None

        def classify_failure(self, returncode: int, stdout: bytes, stderr: bytes):
            return None

    adapter_mod = types.ModuleType(_ADAPTER_MODULE)
    adapter_mod.SampleAdapter = SampleAdapter
    monkeypatch.setitem(sys.modules, _ADAPTER_MODULE, adapter_mod)

    register_engine(
        EngineSpec(
            name=_RESUME_ENGINE,
            cli="sample-resume-cli",
            input_mode=InputMode.STDIN_NDJSON,
            prompt_flag=PromptFlag.NONE,
            prompt_flag_token=None,
            model_flag="--model",
            default_model="sample-model",
            allowed_models=("sample-model",),
            extra_args=("--input-format", "stream-json", "--output-format", "stream-json"),
            resume_style="flag",
            resume_binds_workspace=True,
            output_adapter=f"{_ADAPTER_MODULE}:SampleAdapter",
            permission_flag_builder=f"{_PERM_MODULE}:build_flags",
            bypass_permission_mode=True,
        )
    )
    yield
    ENGINE_SPECS.pop(_RESUME_ENGINE, None)
    from ghdag.llm import engines as engines_mod

    engines_mod.ENGINE_DEFAULTS.pop(_RESUME_ENGINE, None)
    engines_mod._ENGINE_MODELS = None


def _make_launcher(tmp_path: Path, *, cwd: Path | None = None) -> TaskLauncher:
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    done = jobs / "done"
    done.mkdir()
    config = DagConfig(
        exec_jsonl_path=jobs / "exec.jsonl",
        exec_done_dir=done,
        cwd=str(cwd) if cwd is not None else None,
    )
    return TaskLauncher(
        config,
        MagicMock(),
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )


def _resume_ws_command() -> str:
    return render_exec_command(
        ENGINE_SPECS[_RESUME_ENGINE], order_path="order.md", model="m"
    )


def _resume(
    launcher: TaskLauncher, uuid: str, task: Task, *, cwd: str | None = None
) -> None:
    apply_resume(uuid, task, session_store=launcher._session_store, effective_cwd=cwd)


def test_same_cwd_resumes(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8339 AC7."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    link = tmp_path / "workspace-link"
    link.symlink_to(ws)
    launcher = _make_launcher(tmp_path, cwd=ws)
    launcher._session_store.record(
        "parent-uuid",
        _RESUME_ENGINE,
        "sess-parent",
        cwd=str(link),
    )
    task = Task(
        uuid="child-uuid",
        command=_resume_ws_command(),
        engine=_RESUME_ENGINE,
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    _resume(launcher, "child-uuid", task, cwd=str(ws))

    assert task.annotations["resumed_session_id"] == "sess-parent"
    assert task.command.count("--resume 'sess-parent'") == 1


def test_missing_session_skips_resume(tmp_path: Path) -> None:
    """No stored session leaves the task unchanged."""
    launcher = _make_launcher(tmp_path)
    task = Task(
        uuid="child-uuid",
        command="claude -p 'continue'",
        engine="claude",
        annotations={"resume_from_uuid": "missing-parent"},
    )
    original_command = task.command
    _resume(launcher, "child-uuid", task)

    assert task.command == original_command
    assert "resumed_session_id" not in task.annotations


def test_engine_mismatch_skips_resume(tmp_path: Path) -> None:
    """A session from another engine is not resumed."""
    launcher = _make_launcher(tmp_path)
    launcher._session_store.record("parent-uuid", "codex", "sess-parent")
    task = Task(
        uuid="child-uuid",
        command="claude -p 'continue'",
        engine="claude",
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    original_command = task.command
    _resume(launcher, "child-uuid", task)

    assert task.command == original_command
    assert "resumed_session_id" not in task.annotations


def test_cwd_mismatch_skips_resume(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8339 AC8."""
    parent_ws = tmp_path / "parent"
    child_ws = tmp_path / "child"
    parent_ws.mkdir()
    child_ws.mkdir()
    launcher = _make_launcher(tmp_path, cwd=child_ws)
    launcher._session_store.record(
        "parent-uuid",
        _RESUME_ENGINE,
        "sess-parent",
        cwd=str(parent_ws),
    )
    task = Task(
        uuid="child-uuid",
        command=_resume_ws_command(),
        engine=_RESUME_ENGINE,
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    original_command = task.command
    _resume(launcher, "child-uuid", task, cwd=str(child_ws))

    assert task.command == original_command
    assert "resumed_session_id" not in task.annotations

    store = launcher._session_store
    store.record("legacy-parent", _RESUME_ENGINE, "sess-legacy")
    task2 = Task(
        uuid="child-2",
        command=original_command,
        engine=_RESUME_ENGINE,
        annotations={"resume_from_uuid": "legacy-parent"},
    )
    _resume(launcher, "child-2", task2, cwd=str(child_ws))
    assert "resumed_session_id" not in task2.annotations


def test_claude_ignores_cwd(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8339 AC9."""
    parent_ws = tmp_path / "parent"
    child_ws = tmp_path / "child"
    parent_ws.mkdir()
    child_ws.mkdir()
    launcher = _make_launcher(tmp_path, cwd=child_ws)
    launcher._session_store.record(
        "parent-uuid",
        "claude",
        "sess-parent",
        cwd=str(parent_ws),
    )
    task = Task(
        uuid="child-uuid",
        command="claude -p 'continue'",
        engine="claude",
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    _resume(launcher, "child-uuid", task, cwd=str(child_ws))

    assert task.annotations["resumed_session_id"] == "sess-parent"
    assert task.command.count("--resume 'sess-parent'") == 1


def test_session_record_uses_task_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10077 AC5."""
    config_ws = tmp_path / "config"
    task_ws = tmp_path / "task"
    config_ws.mkdir()
    task_ws.mkdir()
    session_id = "sess-recorded-001"

    def extract_session_id(
        self, stdout: bytes, stderr: bytes
    ) -> str | None:
        return session_id

    import ghdag._test_sample_resume_ws_adapter as adapter_mod

    monkeypatch.setattr(
        adapter_mod.SampleAdapter,
        "extract_session_id",
        extract_session_id,
    )

    launcher = _make_launcher(tmp_path, cwd=config_ws)
    uuid = "parent-record"
    task = Task(
        uuid=uuid,
        command=_resume_ws_command(),
        engine=_RESUME_ENGINE,
        cwd=str(task_ws),
    )
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.returncode = 0
    launcher._running[uuid] = _RunningProcess(
        uuid=uuid,
        task=task,
        proc=proc,
        started_at=1_700_000_000.0,
        started_at_mono=10_000.0,
        stderr_buf=io.BytesIO(b""),
        stdout_buf=io.BytesIO(b"ok"),
    )
    launcher.check_completions()

    recorded = launcher._session_store.lookup(uuid)
    assert recorded is not None
    assert recorded.cwd == os.path.realpath(str(task_ws))


@pytest.mark.parametrize(
    ("child_cwd", "should_resume"),
    [
        ("match", True),
        ("other", False),
    ],
    ids=["same_task_cwd", "different_task_cwd"],
)
def test_launch_resume_matches_task_cwd(
    tmp_path: Path,
    child_cwd: str,
    should_resume: bool,
) -> None:
    """Refs #10077 AC6."""
    config_ws = tmp_path / "config"
    match_ws = tmp_path / "match"
    other_ws = tmp_path / "other"
    config_ws.mkdir()
    match_ws.mkdir()
    other_ws.mkdir()
    for ws in (match_ws, other_ws):
        (ws / "order.md").write_text("ok", encoding="utf-8")
    launcher = _make_launcher(tmp_path, cwd=config_ws)
    launcher._session_store.record(
        "parent-uuid",
        _RESUME_ENGINE,
        "sess-parent",
        cwd=os.path.realpath(str(match_ws)),
    )
    chosen = match_ws if child_cwd == "match" else other_ws
    task = Task(
        uuid="child-uuid",
        command=_resume_ws_command(),
        engine=_RESUME_ENGINE,
        cwd=str(chosen),
        annotations={"resume_from_uuid": "parent-uuid"},
    )
    original_command = task.command
    proc = MagicMock()
    proc.pid = 1
    proc.stderr = None
    with patch("ghdag.dag._process_host.subprocess.Popen", return_value=proc):
        launcher.launch("child-uuid", task)

    if should_resume:
        assert task.annotations.get("resumed_session_id") == "sess-parent"
        assert task.command.count("--resume 'sess-parent'") == 1
    else:
        assert task.command == original_command
        assert "resumed_session_id" not in task.annotations
