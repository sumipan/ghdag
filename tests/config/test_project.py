"""Tests for ghdag.config.project — .ghdag/ settings (issue #9584)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ghdag.config.project import load_project_config, resolve_settings
from ghdag.core.exceptions import ConfigError


def _write_project(
    tmp_path: Path,
    *,
    config: dict | None = None,
    named_files: dict[str, str] | None = None,
) -> None:
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir(parents=True, exist_ok=True)
    if config is not None:
        (project_dir / "config.yml").write_text(
            yaml.safe_dump(config, sort_keys=False),
            encoding="utf-8",
        )
    for name, body in (named_files or {}).items():
        (project_dir / name).write_text(body, encoding="utf-8")


def test_resolve_settings_empty_when_no_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC3."""
    monkeypatch.chdir(tmp_path)
    settings = resolve_settings()
    assert settings.llm_models is None
    assert settings.language_pack is None
    assert settings.redact_patterns is None
    assert settings.vcs_config is None
    assert settings.engine_modules is None
    assert settings.task_env_deny is None
    assert settings.etag_cache is None
    assert settings.audit_path is None
    assert settings.git_sink is False
    assert settings.call_observers == ()


def test_config_models_path_resolves_from_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC4."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, config={"models": "configs/m.yml"})
    expected = (tmp_path / "configs" / "m.yml").expanduser()
    assert resolve_settings().llm_models == str(expected)


def test_moved_env_var_is_rejected_even_with_project_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9968 — environment variables no longer override ``.ghdag/``."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, named_files={"models.yml": "engines: {}"})
    monkeypatch.setenv("GHDAG_LLM_MODELS", "/env/models.yml")
    with pytest.raises(ConfigError) as exc_info:
        resolve_settings()
    assert exc_info.value.code == "ENV_MOVED"


def test_config_lists_and_paths_resolve_in_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC6."""
    monkeypatch.chdir(tmp_path)
    _write_project(
        tmp_path,
        config={
            "engine_modules": ["a", "b"],
            "task_env_deny": ["SECRET_*"],
            "etag_cache": "cache/etag.json",
            "audit_path": "logs/audit.jsonl",
        },
    )
    settings = resolve_settings()
    assert settings.engine_modules == "a,b"
    assert settings.task_env_deny == "SECRET_*"
    assert settings.etag_cache == str(tmp_path / "cache" / "etag.json")
    assert settings.audit_path == str(tmp_path / "logs" / "audit.jsonl")


def test_git_sink_from_vcs_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC7."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, named_files={"vcs.yml": "sink: git\n"})
    assert resolve_settings().git_sink is True


def test_enable_git_does_not_change_git_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9968 — only ``vcs`` in ``.ghdag/`` decides the git sink."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENABLE_GIT", "0")
    _write_project(tmp_path, named_files={"vcs.yml": "sink: git\n"})
    assert resolve_settings().git_sink is True


def test_redact_txt_is_the_named_redact_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9968."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, named_files={"redact.txt": "secret-[0-9]+\n"})
    assert resolve_settings().redact_patterns == str(
        (tmp_path / ".ghdag" / "redact.txt").resolve()
    )


def test_old_redact_yml_name_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-9: ``.ghdag/redact.yml`` without ``redact`` in config.yml asks for a rename.

    Refs #9968.
    """
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, named_files={"redact.yml": "secret-[0-9]+\n"})
    with pytest.raises(ConfigError) as exc_info:
        resolve_settings()
    assert exc_info.value.code == "PROJECT_FILE_RENAMED"
    assert "redact.txt" in str(exc_info.value)


def test_redact_yml_is_allowed_when_config_points_at_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9968 — an explicit ``redact`` path may use any file name."""
    monkeypatch.chdir(tmp_path)
    _write_project(
        tmp_path,
        config={"redact": ".ghdag/redact.yml"},
        named_files={"redact.yml": "secret-[0-9]+\n"},
    )
    assert resolve_settings().redact_patterns == str(tmp_path / ".ghdag" / "redact.yml")


def test_call_observers_read_from_project_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 AC-1."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, config={"call_observers": ["pkg.mod:fn"]})
    assert load_project_config().call_observers == ("pkg.mod:fn",)
    assert resolve_settings().call_observers == ("pkg.mod:fn",)


def test_call_observers_reject_name_without_colon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9685 AC-2."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, config={"call_observers": ["pkg.mod"]})
    with pytest.raises(ConfigError) as exc_info:
        load_project_config()
    err = exc_info.value
    assert err.code == "PROJECT_CONFIG_INVALID"
    assert "call_observers[0]" in err.message


def test_unknown_config_key_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC8."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, config={"unexpected": True})
    with pytest.raises(ConfigError) as exc_info:
        load_project_config()
    err = exc_info.value
    assert err.code == "PROJECT_CONFIG_UNKNOWN_KEY"
    assert "config.unexpected" in err.message
    assert err.hint and "Allowed:" in err.hint


def test_engine_modules_scalar_raises_type_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC8."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, config={"engine_modules": "a"})
    with pytest.raises(ConfigError) as exc_info:
        load_project_config()
    assert exc_info.value.code == "PROJECT_CONFIG_TYPE"
