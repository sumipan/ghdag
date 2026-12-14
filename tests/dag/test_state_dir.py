"""State path resolution for DAG / pipeline / CLI (host Issue #3831, AC-5)."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from ghdag.config.env import resolve_runtime_paths
from ghdag.pipeline.task_queue import TaskQueue


def test_runtime_paths_live_next_to_exec_jsonl(tmp_path: Path) -> None:
    """AC-5: state, done and quota state sit in the exec.jsonl directory.

    Refs #9968.
    """
    paths = resolve_runtime_paths(tmp_path / "exec.jsonl")

    assert paths.state_dir == tmp_path
    assert paths.done_dir == tmp_path / "done"
    assert paths.quota_state_path == tmp_path / "quota-gate.json"


def test_pipeline_state_defaults_unchanged(tmp_path: Path) -> None:
    ps = TaskQueue.from_repo_root(tmp_path)
    assert ps.state_dir == tmp_path / ".pipeline-state"
    assert ps._quota_gate._state_path == tmp_path / "jobs" / "quota-gate.json"


# --- CLI ---


def test_cancel_uses_jobs_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ghdag.cli.commands.cancel import cmd_cancel

    monkeypatch.chdir(tmp_path)
    jobs = tmp_path / "jobs"
    (jobs / "running").mkdir(parents=True)
    (jobs / "running" / "u1.json").write_text("{}", encoding="utf-8")
    cmd_cancel(argparse.Namespace(uuid="u1", state_dir=None))
    assert (jobs / "cancel" / "u1").exists()


def test_cancel_uses_explicit_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ghdag.cli.commands.cancel import cmd_cancel

    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    (state / "running").mkdir(parents=True)
    (state / "running" / "u1.json").write_text("{}", encoding="utf-8")
    cmd_cancel(argparse.Namespace(uuid="u1", state_dir=str(state)))
    assert (state / "cancel" / "u1").exists()
    assert not (tmp_path / "jobs").exists()


def test_quota_state_path_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ghdag.cli.commands.quota import _build_gate

    monkeypatch.chdir(tmp_path)
    gate = _build_gate(None)
    assert gate._state_path == Path("jobs") / "quota-gate.json"
    assert gate._audit_path == Path("jobs") / "audit.jsonl"
    explicit = tmp_path / "custom-state"
    assert _build_gate(str(explicit))._state_path == explicit / "quota-gate.json"
    assert _build_gate(str(explicit))._audit_path == explicit / "audit.jsonl"
