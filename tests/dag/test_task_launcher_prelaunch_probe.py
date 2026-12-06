"""TaskLauncher prelaunch quota probe — sumipan/ghdag#8362."""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.core.exceptions import GhdagError
from ghdag.core.models.metrics import QuotaWindow
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.llm.quota_probe import QuotaProbeResult
from ghdag.llm.registry import register_engine

_PROBE_ENGINE = "sample-probe"
_ADAPTER_MODULE = "ghdag._test_sample_probe_adapter_prelaunch"
_PERM_MODULE = "ghdag._test_sample_probe_perm_prelaunch"
_PROBE_MODEL = "sample-model"

UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)
_BEFORE_PAUSE_END = datetime(2098, 6, 1, tzinfo=timezone.utc)
_SPIN_LIMIT = 500_000


@pytest.fixture(autouse=True)
def sample_probe_engine(monkeypatch: pytest.MonkeyPatch):
    class ProbeAdapter:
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

        def usage_probe_argv(self) -> list[str]:
            return [sys.executable, "-c", "print('100')"]

        def quota_windows_from_usage(
            self, stdout: str, model: str
        ) -> tuple[QuotaWindow, ...]:
            assert model == _PROBE_MODEL
            return (QuotaWindow(10080, float(stdout), _FAR_FUTURE),)

    adapter_mod = types.ModuleType(_ADAPTER_MODULE)
    adapter_mod.ProbeAdapter = ProbeAdapter
    monkeypatch.setitem(sys.modules, _ADAPTER_MODULE, adapter_mod)
    register_engine(
        EngineSpec(
            name=_PROBE_ENGINE,
            cli="sample-probe-cli",
            input_mode=InputMode.STDIN,
            prompt_flag=PromptFlag.FLAG_ONLY,
            prompt_flag_token="-p",
            model_flag="--model",
            default_model=_PROBE_MODEL,
            allowed_models=(_PROBE_MODEL,),
            prelaunch_quota_probe=True,
            output_adapter=f"{_ADAPTER_MODULE}:ProbeAdapter",
            quota_probe_model=_PROBE_MODEL,
        )
    )
    yield
    ENGINE_SPECS.pop(_PROBE_ENGINE, None)
    from ghdag.llm import engines as engines_mod

    engines_mod.ENGINE_DEFAULTS.pop(_PROBE_ENGINE, None)
    engines_mod._ENGINE_MODELS = None


def _make_launcher(
    tmp_path: Path,
    *,
    quota_probe_fn: Callable[..., QuotaProbeResult] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> TaskLauncher:
    jobs = tmp_path / "jobs"
    done = jobs / "done"
    done.mkdir(parents=True)
    config = DagConfig(
        exec_jsonl_path=jobs / "exec.jsonl",
        exec_done_dir=done,
        audit_path=jobs / "audit.jsonl",
        quota_state_path=jobs / "quota-gate.json",
    )
    hooks = MagicMock()
    hooks.check_rejected.return_value = False
    hooks.check_pipeline_status.return_value = None
    kwargs: dict = {}
    if quota_probe_fn is not None:
        kwargs["quota_probe_fn"] = quota_probe_fn
    if monotonic_fn is not None:
        kwargs["monotonic_fn"] = monotonic_fn
    return TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
        **kwargs,
    )


def _probe_task(tmp_path: Path, command: str | None = None) -> Task:
    cmd = command or f"sh -c 'echo ok > {tmp_path / 'out.txt'}'"
    return Task(
        uuid=UUID,
        command=cmd,
        engine="sample-probe",
        model=_PROBE_MODEL,
        depends=[],
    )


def _route_task(
    tmp_path: Path,
    *,
    commands: tuple[str, ...],
    engines: tuple[str, ...],
) -> Task:
    route = [
        {"engine": eng, "model": _PROBE_MODEL if eng == _PROBE_ENGINE else None, "command": cmd}
        for eng, cmd in zip(engines, commands, strict=True)
    ]
    return Task(
        uuid=UUID,
        command=commands[0],
        engine=engines[0],
        depends=[],
        annotations={"route": route},
    )


def _spin_until(path: Path, launcher: TaskLauncher) -> None:
    for _ in range(_SPIN_LIMIT):
        if path.exists():
            launcher.check_completions()
            if not launcher.is_running(UUID):
                return
        launcher.check_completions()
    raise AssertionError(f"timed out waiting for {path}")


def _probe_result(
    *,
    used_percent: float,
    returncode: int = 0,
    windows: tuple[QuotaWindow, ...] | None = None,
) -> QuotaProbeResult:
    if windows is None:
        windows = (QuotaWindow(10080, used_percent, _FAR_FUTURE),)
    return QuotaProbeResult(
        engine="sample-probe",
        model=_PROBE_MODEL,
        returncode=returncode,
        windows=windows,
        stderr="",
    )


def test_exhausted_pauses_before_launch(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC3."""
    calls: list[tuple[str, str | None, int]] = []

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        calls.append((engine, model, timeout))
        return _probe_result(used_percent=100.0)

    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = _probe_task(tmp_path)

    assert launcher.launch(UUID, task) is False

    snap = launcher.quota_gate.snapshot(now=_BEFORE_PAUSE_END)
    probe = snap.engines["sample-probe"]
    assert probe.status == "paused"
    assert probe.resume_at == _FAR_FUTURE
    assert calls == [("sample-probe", _PROBE_MODEL, 30)]


def test_registered_probe_engine_uses_adapter_hooks(tmp_path: Path) -> None:
    """Adapter quota hooks block launch when the engine is exhausted."""
    marker = tmp_path / "must-not-run.txt"
    launcher = _make_launcher(tmp_path)
    task = _probe_task(tmp_path, f"sh -c 'echo started > {marker}'")

    assert launcher.launch(UUID, task) is False
    assert not marker.exists()
    snapshot = launcher.quota_gate.snapshot(now=_BEFORE_PAUSE_END)
    assert snapshot.engines[_PROBE_ENGINE].status == "paused"


def test_available_launches_and_observes(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC4."""
    window = QuotaWindow(10080, 40.0, _FAR_FUTURE)

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        return replace(_probe_result(used_percent=40.0), windows=(window,))

    marker = tmp_path / "ran.txt"
    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = _probe_task(tmp_path, f"sh -c 'echo 1 > {marker}'")

    assert launcher.launch(UUID, task) is True
    _spin_until(marker, launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)

    snap = launcher.quota_gate.snapshot(now=_BEFORE_PAUSE_END)
    usage = snap.usage["sample-probe"]
    assert len(usage.windows) == 1
    assert usage.windows[0].used_percent == 40.0
    assert usage.windows[0].window_minutes == 10080


@pytest.mark.parametrize(
    "mode",
    ["nonzero_exit", "ghdag_error"],
)
def test_probe_failure_does_not_block(tmp_path: Path, mode: str) -> None:
    """Refs sumipan/ghdag#8362 AC5."""

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        if mode == "ghdag_error":
            raise GhdagError("probe refused")
        return _probe_result(used_percent=0.0, returncode=127, windows=())

    marker = tmp_path / "ok.txt"
    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = _probe_task(tmp_path, f"sh -c 'echo 1 > {marker}'")

    assert launcher.launch(UUID, task) is True
    _spin_until(marker, launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)

    snap = launcher.quota_gate.snapshot(now=_BEFORE_PAUSE_END)
    assert "sample-probe" not in snap.engines or snap.engines["sample-probe"].status == "available"


def test_probe_ttl(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC6."""
    clock = {"t": 0.0}
    probe_calls: list[bool] = []

    def monotonic() -> float:
        return clock["t"]

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        probe_calls.append(True)
        return _probe_result(used_percent=40.0)

    launcher = _make_launcher(tmp_path, quota_probe_fn=probe, monotonic_fn=monotonic)
    task = _probe_task(tmp_path, "sh -c true")

    assert launcher.launch(UUID, task) is True
    launcher.quota_gate.finish_run(task_uuid=UUID)

    clock["t"] = 299.0
    task2 = _probe_task(tmp_path, "sh -c true")
    assert launcher.launch(UUID, task2) is True
    launcher.quota_gate.finish_run(task_uuid=UUID)

    clock["t"] = 300.0
    task3 = _probe_task(tmp_path, "sh -c true")
    assert launcher.launch(UUID, task3) is True
    launcher.quota_gate.finish_run(task_uuid=UUID)

    assert len(probe_calls) == 2


def test_other_engines_not_probed(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC7."""
    calls: list[str] = []

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        calls.append(engine)
        return _probe_result(used_percent=40.0)

    marker = tmp_path / "claude.txt"
    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)
    task = Task(
        uuid=UUID,
        command=f"sh -c 'echo 1 > {marker}'",
        engine="claude",
        model=None,
        depends=[],
    )

    assert launcher.launch(UUID, task) is True
    _spin_until(marker, launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)
    assert calls == []


def test_exhausted_probe_engine_switches_route(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8362 AC8."""
    calls: list[str] = []
    second_cmd = f"sh -c 'echo route > {tmp_path / 'second.txt'}'"
    task = _route_task(
        tmp_path,
        commands=("sh -c true", second_cmd),
        engines=("sample-probe", "cursor"),
    )

    def probe(engine: str, *, model: str | None = None, timeout: int = 30) -> QuotaProbeResult:
        calls.append(engine)
        if engine == "sample-probe":
            return _probe_result(used_percent=100.0)
        return _probe_result(used_percent=40.0)

    launcher = _make_launcher(tmp_path, quota_probe_fn=probe)

    assert launcher.launch(UUID, task) is True
    assert task.engine == "cursor"
    assert task.command == second_cmd
    assert calls == ["sample-probe"]

    _spin_until(tmp_path / "second.txt", launcher)
    launcher.quota_gate.finish_run(task_uuid=UUID)
