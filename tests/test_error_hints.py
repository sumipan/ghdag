from __future__ import annotations

import pytest

from ghdag.cli.commands.run import _load_hooks
from ghdag.cli.main import main
from ghdag.core.exceptions import AuthError, ConfigError, GhdagError
from ghdag.core.models.workflow import StepConfig
from ghdag.forge import _forge_kind, _local_forge
from ghdag.github_client import _resolve_repo, _resolve_token
from ghdag.pipeline.task_queue import _validate_step_cwd


def _write_config(tmp_path, text):
    (tmp_path / ".ghdag").mkdir(exist_ok=True)
    (tmp_path / ".ghdag" / "config.yml").write_text(text, encoding="utf-8")


def _assert_no_variable_names(*texts):
    for text in texts:
        for name in ("GHDAG_FORGE", "GHDAG_FORGE_ROOT", "GITHUB_REPOSITORIES"):
            assert name not in text


def test_token_hint(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with pytest.raises(AuthError) as ei:
        _resolve_token()
    exc = ei.value
    assert str(exc) == "GITHUB_TOKEN is not set"
    assert exc.code == "GITHUB_AUTH"
    assert exc.exit_code == 4
    assert "GITHUB_TOKEN" in exc.hint and "GH_TOKEN" in exc.hint


def test_token_hint_has_no_secret(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "")
    (tmp_path / ".ghdag").mkdir()
    (tmp_path / ".ghdag" / "config.yml").write_text("# SECRET-MARKER-123\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AuthError) as ei:
        _resolve_token()
    assert "SECRET-MARKER-123" not in ei.value.hint


def test_repo_missing(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(GhdagError) as ei:
        _resolve_repo()
    exc = ei.value
    assert type(exc) is GhdagError
    assert exc.code == "FORGE_REPO_MISSING"
    assert exc.exit_code == 1
    assert str(exc) == (
        "No repository: repositories is not set in .ghdag/config.yml "
        "and no repo was specified."
    )
    assert "repositories" in exc.hint
    _assert_no_variable_names(str(exc), exc.hint)


def test_forge_unknown(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path, "forge: gitlab\n")
    with pytest.raises(ConfigError) as ei:
        _forge_kind()
    assert ei.value.code == "FORGE_UNKNOWN"
    assert ei.value.exit_code == 3
    assert "forge" in ei.value.hint
    _assert_no_variable_names(str(ei.value), ei.value.hint)


def test_local_forge_root_missing(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path, "forge: local\n")
    with pytest.raises(ConfigError) as ei:
        _local_forge()
    assert ei.value.code == "FORGE_ROOT_MISSING"
    assert ei.value.exit_code == 3
    assert "forge_root" in ei.value.hint
    _assert_no_variable_names(str(ei.value), ei.value.hint)


def test_hooks_import_failed():
    with pytest.raises(GhdagError) as ei:
        _load_hooks("no_such_hooks_module_xyz")
    assert ei.value.code == "HOOKS_IMPORT_FAILED"
    assert ei.value.exit_code == 1
    assert ei.value.hint


def test_hooks_class_not_found(monkeypatch, tmp_path):
    (tmp_path / "empty_hooks_mod.py").write_text("X = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(GhdagError) as ei:
        _load_hooks("empty_hooks_mod")
    assert ei.value.code == "HOOKS_CLASS_NOT_FOUND"
    assert ei.value.exit_code == 1
    assert "empty_hooks_mod" in ei.value.hint


def _run_cli(argv, capsys):
    with pytest.raises(SystemExit) as ei:
        main(argv)
    return ei.value.code, capsys.readouterr().err


def test_status_hint(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    code, err = _run_cli(["status", "--issue", "1"], capsys)
    assert code == 2
    assert "error[STATUS_HANDLER_WORKFLOW_REQUIRED]:" in err
    assert "hint:" in err


def test_audit_query_hint(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    audit = tmp_path / "audit.jsonl"
    audit.write_text("")
    code, err = _run_cli(
        ["audit-query", "--correlation-id", "x", "--since", "not-a-date",
         "--audit-path", str(audit)],
        capsys,
    )
    assert code == 2
    assert "error[AUDIT_QUERY_INVALID_SINCE]:" in err
    assert "hint:" in err


def test_step_cwd_relative():
    with pytest.raises(ConfigError) as ei:
        _validate_step_cwd([StepConfig(template="t", cwd="rel/dir")], "/abs/queue")
    assert ei.value.code == "STEP_CWD_INVALID"
    assert ei.value.exit_code == 3
    assert ei.value.hint


def test_queue_dir_relative():
    with pytest.raises(ConfigError) as ei:
        _validate_step_cwd([StepConfig(template="t", cwd="/abs/dir")], "rel/queue")
    assert ei.value.code == "STEP_CWD_INVALID"
    assert ei.value.exit_code == 3
    assert ei.value.hint


def test_hooks_incomplete(monkeypatch, tmp_path):
    (tmp_path / "incomplete_hooks_mod.py").write_text(
        "class MyHooks:\n    def on_task_success(self, uuid, task, metrics):\n        pass\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ConfigError) as ei:
        _load_hooks("incomplete_hooks_mod")
    assert ei.value.code == "HOOKS_INCOMPLETE"
    assert ei.value.exit_code == 3
    assert "MyHooks" in ei.value.message
    assert "on_task_records" in ei.value.message
    assert "set_engine" in ei.value.message
    assert "AuditHooks" in ei.value.hint and "DefaultHooks" in ei.value.hint
