"""Coded errors on entry paths: missing repository, directory paths, transition."""
from __future__ import annotations

import logging

import pytest

from ghdag import github_client
from ghdag.cli.main import main as cli_main
from ghdag.core.exceptions import GhdagError
from ghdag.forge.local import LocalForge
from ghdag.workflow import render, state_machine
from ghdag.workflow.state_machine import TransitionRefusedError


def _no_repo(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    for var in ("GITHUB_REPOSITORIES", "GHDAG_FORGE", "GH_TOKEN"):
        monkeypatch.delenv(var, raising=False)


def test_resolve_repos_error_shape(monkeypatch, tmp_path):
    _no_repo(monkeypatch, tmp_path)
    with pytest.raises(OSError) as info:
        github_client._resolve_repos()
    exc = info.value
    assert isinstance(exc, GhdagError)
    assert exc.code == "FORGE_REPO_MISSING"
    assert exc.hint


@pytest.fixture
def restore_root_logger():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def test_watch_without_repository(monkeypatch, tmp_path, capsys, restore_root_logger):
    _no_repo(monkeypatch, tmp_path)
    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    with pytest.raises(SystemExit) as info:
        cli_main(["watch", "--once", str(wf_dir)])
    assert info.value.code == 1
    err = capsys.readouterr().err
    assert "error[FORGE_REPO_MISSING]" in err
    assert "hint:" in err
    assert "Traceback" not in err


def test_render_directory(tmp_path, capsys):
    assert render.main([str(tmp_path)]) == 2
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert lines[0].startswith("error[RENDER_TEMPLATE_NOT_A_FILE]:")
    assert lines[1].startswith("  hint:") and str(tmp_path) in lines[1]
    assert "Traceback" not in err


def test_workflow_directory(tmp_path, capsys):
    assert state_machine.main(["transition", "--workflow", str(tmp_path), "1", "x"]) == 3
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert lines[0].startswith("error[WORKFLOW_NOT_A_FILE]:")
    assert lines[1].startswith("  hint:") and str(tmp_path) in lines[1]
    assert "Traceback" not in err


def test_transition_refused_error(tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path))
    n = LocalForge(tmp_path).issue_create("t", "b")
    with pytest.raises(TransitionRefusedError) as info:
        state_machine.transition(n, "b", {"a": ["b"]})
    assert isinstance(info.value, ValueError)
    assert info.value.code == "TRANSITION_REFUSED"
    assert info.value.hint


def test_label_missing_after_update(monkeypatch):
    class FakeForge:
        def issue_get(self, n, fields=None):
            return {"labels": [{"name": "a"}]}

        def issue_update(self, *args, **kwargs):
            return None

    monkeypatch.setattr(state_machine, "get_forge", lambda: FakeForge())
    with pytest.raises(TransitionRefusedError) as info:
        state_machine.transition(1, "b", {"a": ["b"]})
    assert info.value.code == "TRANSITION_REFUSED"
    assert "did not apply the label" in info.value.hint
