"""The launcher writes one task_node_assigned record per successful spawn."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghdag.core.models.dag import Task
from ghdag.dag import DagConfig, DagEngine
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.models import _RunningProcess
from ghdag.dag.task_launcher import TaskLauncher

U = "cccccccc-0000-0000-0000-000000000003"


class _FakeProc:
    pid = 4242

    def __init__(self) -> None:
        self.stdout = io.BytesIO()
        self.stderr = io.BytesIO()
        self.returncode = None

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


class _FakeHost:
    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc
        self.calls = 0
        self.env = None

    def start(self, command, *, cwd, env, capture_stdout, pid_file=None):
        self.calls += 1
        self.env = dict(env)
        if self.exc is not None:
            raise self.exc
        return _FakeProc()

    def group_id(self, pid):
        return None


def _make(tmp_path: Path, hooks=None, nodes: list[dict] | None = None):
    kwargs = {}
    if nodes is not None:
        p = tmp_path / "nodes.json"
        p.write_text(json.dumps({"nodes": nodes}), encoding="utf-8")
        kwargs["nodes_path"] = p
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        quota_state_path=tmp_path / "quota-gate.json",
        launch_stagger=0.0,
        **kwargs,
    )
    (tmp_path / "exec.jsonl").write_text("", encoding="utf-8")
    launcher = DagEngine(config, hooks)._launcher
    host = _FakeHost()
    launcher._process_host = host
    return launcher, host


def _task(**kw) -> Task:
    return Task(uuid=U, command="echo hi", **kw)


def _records(launcher: TaskLauncher, event: str = "task_node_assigned") -> list[dict]:
    path = launcher._audit_path
    if not path.is_file():
        return []
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return [r for r in lines if r.get("event_type") == event]


def test_local_launch_without_nodes_file(tmp_path):
    launcher, _ = _make(tmp_path)
    assert launcher.launch(U, _task(idempotency_key="key-1")) is True
    (rec,) = _records(launcher)
    assert rec["node"] == "local"
    assert rec["uuid"] == U
    assert rec["schema_version"] == 1
    assert rec["correlation_id"] == "key-1"


def test_no_correlation_id_when_key_unset(tmp_path):
    launcher, _ = _make(tmp_path)
    launcher.launch(U, _task())
    (rec,) = _records(launcher)
    assert "correlation_id" not in rec


def test_local_node_name_from_nodes_file(tmp_path):
    launcher, _ = _make(tmp_path, nodes=[{"name": "home", "local": True, "labels": {"x": 1}}])
    launcher.launch(U, _task())
    (rec,) = _records(launcher)
    assert rec["node"] == "home"


def test_record_follows_task_started_hook_order(tmp_path):
    seen: list[str] = []

    class Hooks(DefaultHooks):
        def on_task_start(self, uuid, task):
            seen.append("hook")
            assert _records(launcher) == []

    launcher, _ = _make(tmp_path, hooks=Hooks())
    launcher.launch(U, _task())
    assert seen == ["hook"]
    assert len(_records(launcher)) == 1


def test_remote_node_name_direct(tmp_path):
    launcher, _ = _make(tmp_path)
    task = _task()
    rt = _RunningProcess(
        uuid=U,
        task=task,
        proc=_FakeProc(),
        started_at=0.0,
        started_at_mono=0.0,
        stderr_buf=io.BytesIO(),
        node="r1",
    )
    launcher._audit_node_assigned(U, task, rt)
    (rec,) = _records(launcher)
    assert rec["node"] == "r1"


def test_remote_node_via_launch(tmp_path):
    launcher, _ = _make(tmp_path)
    remote = _FakeHost()
    real_prepare = launcher.node_launch.prepare

    def prepare(*args, **kwargs):
        prep = real_prepare(*args, **kwargs)
        return SimpleNamespace(
            outcome="proceed",
            command=prep.command,
            node="r1",
            host=remote,
            message=None,
            group_was_new=False,
            redo_env=None,
        )

    launcher.node_launch.prepare = prepare
    launcher.node_launch.started = lambda *a, **k: None
    assert launcher.launch(U, _task()) is True
    assert remote.calls == 1
    (rec,) = _records(launcher)
    assert rec["node"] == "r1"


def test_relaunch_writes_another_record(tmp_path):
    launcher, host = _make(tmp_path)
    task = _task()
    launcher.launch(U, task)
    assert launcher._relaunch_running_task(U, task, None, "echo hi", None) is True
    recs = _records(launcher)
    assert len(recs) == 2
    assert {r["uuid"] for r in recs} == {U}


def test_spawn_failure_writes_no_record(tmp_path):
    launcher, host = _make(tmp_path)
    host.exc = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        launcher.launch(U, _task())
    assert _records(launcher) == []
    assert not launcher._running_path(U).exists()
    assert not launcher._pid_path(U).exists()


def test_relaunch_oserror_returns_false_without_record(tmp_path):
    launcher, host = _make(tmp_path)
    host.exc = OSError("nope")
    assert launcher._relaunch_running_task(U, _task(), None, "echo hi", None) is False
    assert _records(launcher) == []
    assert not launcher._running_path(U).exists()
    assert not launcher._pid_path(U).exists()


def test_unwritable_audit_does_not_stop_launch(tmp_path):
    launcher, _ = _make(tmp_path)
    launcher._audit_path.mkdir(parents=True, exist_ok=True)
    assert launcher.launch(U, _task()) is True
    assert U in launcher._running


def test_old_signature_hook_still_called(tmp_path):
    calls: list[tuple[str, Task]] = []

    class Hooks(DefaultHooks):
        def on_task_start(self, uuid, task):
            calls.append((uuid, task))

    launcher, _ = _make(tmp_path, hooks=Hooks())
    task = _task()
    launcher.launch(U, task)
    assert calls == [(U, task)]


def _remote_launch(tmp_path, task, redo_env):
    launcher, _ = _make(tmp_path)
    remote = _FakeHost()
    real_prepare = launcher.node_launch.prepare

    def prepare(*args, **kwargs):
        prep = real_prepare(*args, **kwargs)
        return SimpleNamespace(
            outcome="proceed",
            command=prep.command,
            node="r1",
            host=remote,
            message=None,
            group_was_new=False,
            redo_env=redo_env,
        )

    launcher.node_launch.prepare = prepare
    launcher.node_launch.started = lambda *a, **k: None
    assert launcher.launch(U, task) is True
    return remote


_REDO_ANN = {"redo": {"max": 2, "range": ["a", U]}}


def test_node_launch_gets_redo_max_in_first_run(tmp_path):
    remote = _remote_launch(tmp_path, _task(annotations=dict(_REDO_ANN)), None)
    assert remote.env["GHDAG_REDO_MAX"] == "2"
    assert "GHDAG_REDO_ATTEMPT" not in remote.env


def test_node_launch_gets_redo_max_in_rerun(tmp_path):
    remote = _remote_launch(
        tmp_path, _task(annotations=dict(_REDO_ANN)), {"GHDAG_REDO_ATTEMPT": "2"}
    )
    assert remote.env["GHDAG_REDO_MAX"] == "2"
    assert remote.env["GHDAG_REDO_ATTEMPT"] == "2"
