"""Tests for ghdag.config.project — .ghdag/ settings (issue #9584)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml

from ghdag.config.project import load_project_config, resolve_settings
from ghdag.core.exceptions import ConfigError

_DIRECT_ENV_ACCESSORS = frozenset(
    {
        "ghdag_audit_path",
        "ghdag_llm_models",
        "ghdag_language_pack",
        "ghdag_engine_modules",
    }
)
_DIRECT_ENV_ACCESSOR_ALLOWLIST = frozenset(
    {
        Path("src/ghdag/config/env.py"),
        Path("src/ghdag/config/project.py"),
    }
)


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
    for name in (
        "GHDAG_LLM_MODELS",
        "GHDAG_LANGUAGE_PACK",
        "GHDAG_REDACT_PATTERNS",
        "GHDAG_VCS_CONFIG",
        "GHDAG_ENGINE_MODULES",
        "GHDAG_TASK_ENV_DENY",
        "GHDAG_ETAG_CACHE",
        "GHDAG_AUDIT_PATH",
        "ENABLE_GIT",
    ):
        monkeypatch.delenv(name, raising=False)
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
    monkeypatch.delenv("GHDAG_LLM_MODELS", raising=False)
    _write_project(tmp_path, config={"models": "configs/m.yml"})
    expected = (tmp_path / "configs" / "m.yml").expanduser()
    assert resolve_settings().llm_models == str(expected)


def test_env_llm_models_overrides_project_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC5."""
    monkeypatch.chdir(tmp_path)
    _write_project(tmp_path, named_files={"models.yml": "engines: {}"})
    monkeypatch.setenv("GHDAG_LLM_MODELS", "/env/models.yml")
    assert resolve_settings().llm_models == "/env/models.yml"


def test_config_lists_and_paths_resolve_in_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC6."""
    monkeypatch.chdir(tmp_path)
    for name in (
        "GHDAG_ENGINE_MODULES",
        "GHDAG_TASK_ENV_DENY",
        "GHDAG_ETAG_CACHE",
        "GHDAG_AUDIT_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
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


def test_git_sink_from_vcs_file_when_enable_git_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC7."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ENABLE_GIT", raising=False)
    monkeypatch.delenv("GHDAG_VCS_CONFIG", raising=False)
    _write_project(tmp_path, named_files={"vcs.yml": "sink: git\n"})
    assert resolve_settings().git_sink is True


def test_enable_git_zero_disables_git_sink_even_with_vcs_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC7."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENABLE_GIT", "0")
    _write_project(tmp_path, named_files={"vcs.yml": "sink: git\n"})
    assert resolve_settings().git_sink is False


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


def test_only_env_may_read_direct_model_language_engine_vars(
    repo_root: Path,
) -> None:
    """Refs #9584 AC13."""
    src = repo_root / "src" / "ghdag"
    violations: list[str] = []
    for path in sorted(src.rglob("*.py")):
        if path.relative_to(repo_root) in _DIRECT_ENV_ACCESSOR_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in _DIRECT_ENV_ACCESSORS:
                violations.append(f"{path.relative_to(repo_root)}:{node.lineno}")
            if isinstance(node, ast.Attribute) and node.attr in _DIRECT_ENV_ACCESSORS:
                violations.append(f"{path.relative_to(repo_root)}:{node.lineno}")
    assert not violations, f"direct env accessors outside project/env: {violations}"


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]
