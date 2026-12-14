"""Task subprocess environment deny / allow / passthrough policy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ghdag.dag.models import Task
from ghdag.dag.task_launcher import _task_env


def _base_task(**kwargs) -> Task:
    defaults = {
        "uuid": "u-env",
        "command": "true",
        "engine": "shell",
        "model": "bash",
        "result_path": "/tmp/out.md",
    }
    defaults.update(kwargs)
    return Task(**defaults)


def _deny(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *patterns: str) -> None:
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir(exist_ok=True)
    (project_dir / "config.yml").write_text(
        yaml.safe_dump({"task_env_deny": list(patterns)}), encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)


def test_deny_list_removes_matching_vars_but_keeps_path_and_task_uuid(tmp_path, monkeypatch):
    _deny(tmp_path, monkeypatch, "SLACK_*", "GITHUB_TOKEN")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_go")
    monkeypatch.setenv("PATH", "/bin")
    task = _base_task()
    env = _task_env("u-env", task)
    assert "SLACK_BOT_TOKEN" not in env
    assert "GITHUB_TOKEN" not in env
    assert env["PATH"] == "/bin"
    assert env["GHDAG_TASK_UUID"] == "u-env"


def test_passthrough_exempts_from_deny(tmp_path, monkeypatch):
    _deny(tmp_path, monkeypatch, "GITHUB_TOKEN")
    monkeypatch.setenv("GITHUB_TOKEN", "keep-me")
    task = _base_task(
        annotations={"env_passthrough": json.dumps(["GITHUB_TOKEN"])},
    )
    env = _task_env("u-env", task)
    assert env.get("GITHUB_TOKEN") == "keep-me"




def test_passthrough_accepts_list_annotation(tmp_path, monkeypatch):
    _deny(tmp_path, monkeypatch, "GITHUB_TOKEN")
    monkeypatch.setenv("GITHUB_TOKEN", "keep-me")
    task = _base_task(annotations={"env_passthrough": ["GITHUB_TOKEN"]})
    env = _task_env("u-env", task)
    assert env.get("GITHUB_TOKEN") == "keep-me"


