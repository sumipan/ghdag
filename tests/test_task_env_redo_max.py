"""GHDAG_REDO_MAX reaches every launch of a step that has a valid redo definition."""

from __future__ import annotations

from pathlib import Path

from ghdag.dag import DagConfig, DagEngine
from ghdag.dag.models import Task
from ghdag.dag.redo_manager import RedoLaunch
from ghdag.dag.task_launcher import _build_task_env

U = "u-redo-max"
REDO = {"redo": {"max": 2, "range": ["a", U]}}


def _task(annotations=None, **kw) -> Task:
    return Task(uuid=U, command="true", annotations=annotations or {}, **kw)


def test_first_run_gets_max():
    env, _ = _build_task_env(U, _task(dict(REDO)), None, None)
    assert env["GHDAG_REDO_MAX"] == "2"
    assert "GHDAG_REDO_ATTEMPT" not in env


def test_rerun_gets_max_and_attempt():
    redo_env = RedoLaunch(2, None, None).env()
    env, _ = _build_task_env(U, _task(dict(REDO)), None, redo_env)
    assert env["GHDAG_REDO_MAX"] == "2"
    assert env["GHDAG_REDO_ATTEMPT"] == "2"


def test_task_without_redo_gets_no_max(monkeypatch):
    monkeypatch.setenv("GHDAG_REDO_MAX", "9")
    env, _ = _build_task_env(U, _task(), None, None)
    assert "GHDAG_REDO_MAX" not in env
    env, _ = _build_task_env(U, _task(), None, RedoLaunch(2, None, None).env())
    assert "GHDAG_REDO_MAX" not in env


def test_inherited_value_replaced_for_redo_step(monkeypatch):
    monkeypatch.setenv("GHDAG_REDO_MAX", "9")
    env, _ = _build_task_env(U, _task(dict(REDO)), None, None)
    assert env["GHDAG_REDO_MAX"] == "2"


def test_launched_process_sees_max(tmp_path: Path):
    out = tmp_path / "max.txt"
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        quota_state_path=tmp_path / "quota-gate.json",
        launch_stagger=0.0,
    )
    (tmp_path / "exec.jsonl").write_text("", encoding="utf-8")
    launcher = DagEngine(config)._launcher
    task = Task(
        uuid=U,
        command=f'printf %s "$GHDAG_REDO_MAX" > {out}',
        annotations=dict(REDO),
    )
    assert launcher.launch(U, task) is True
    launcher._running[U].proc.wait(timeout=30)
    assert out.read_text() == "2"
