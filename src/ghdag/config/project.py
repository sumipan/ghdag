"""Project configuration from ``.ghdag/`` (issue #9584)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from ghdag.config import env
from ghdag.core.exceptions import ConfigError

PROJECT_DIR_NAME = ".ghdag"
_CONFIG_BASENAME = "config.yml"

PROJECT_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "engine_modules",
        "task_env_deny",
        "etag_cache",
        "audit_path",
        "models",
        "language",
        "redact",
        "vcs",
        "call_observers",
    }
)

_NAMED_FILE_BY_KEY: dict[str, str] = {
    "models": "models.yml",
    "language": "language.yml",
    "redact": "redact.yml",
    "vcs": "vcs.yml",
}

@dataclass(frozen=True)
class ProjectConfig:
    """Values read from ``.ghdag/`` only (no environment variables)."""

    engine_modules: tuple[str, ...] = ()
    task_env_deny: tuple[str, ...] = ()
    etag_cache: Path | None = None
    audit_path: Path | None = None
    models: Path | None = None
    language: Path | None = None
    redact: Path | None = None
    vcs: Path | None = None
    call_observers: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    """Effective settings for ghdag internals (env overrides project files)."""

    llm_models: str | None
    language_pack: str | None
    redact_patterns: str | None
    vcs_config: str | None
    git_sink: bool
    engine_modules: str | None
    task_env_deny: str | None
    etag_cache: str | None
    audit_path: str | None
    call_observers: tuple[str, ...] = ()


def load_project_config(root: Path | None = None) -> ProjectConfig:
    """Read ``root``'s ``.ghdag/`` (default ``Path.cwd()``). Missing dir → empty config."""
    base = Path.cwd() if root is None else root
    project_dir = base / PROJECT_DIR_NAME
    config_path = project_dir / _CONFIG_BASENAME
    data: dict = {}
    if config_path.is_file():
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(
                f"{config_path}: invalid YAML: {exc}",
                code="PROJECT_CONFIG_INVALID",
                hint="top level must be a mapping of keys to values",
            ) from exc
        if raw is None:
            data = {}
        elif not isinstance(raw, dict):
            raise ConfigError(
                f"{config_path}: top level must be a mapping",
                code="PROJECT_CONFIG_INVALID",
                hint="top level must be a mapping of keys to values",
            )
        else:
            data = raw
            _reject_unknown_keys(data, PROJECT_CONFIG_KEYS, "config", str(config_path))

    return ProjectConfig(
        engine_modules=_parse_string_list(data, "engine_modules", config_path),
        task_env_deny=_parse_string_list(data, "task_env_deny", config_path),
        etag_cache=_parse_optional_path(
            data, "etag_cache", base, project_dir, config_path, named_file=None
        ),
        audit_path=_parse_optional_path(
            data, "audit_path", base, project_dir, config_path, named_file=None
        ),
        models=_parse_optional_path(
            data, "models", base, project_dir, config_path, named_file=_NAMED_FILE_BY_KEY["models"]
        ),
        language=_parse_optional_path(
            data,
            "language",
            base,
            project_dir,
            config_path,
            named_file=_NAMED_FILE_BY_KEY["language"],
        ),
        redact=_parse_optional_path(
            data, "redact", base, project_dir, config_path, named_file=_NAMED_FILE_BY_KEY["redact"]
        ),
        vcs=_parse_optional_path(
            data, "vcs", base, project_dir, config_path, named_file=_NAMED_FILE_BY_KEY["vcs"]
        ),
        call_observers=_parse_call_observers(data, config_path),
    )


def resolve_settings(root: Path | None = None) -> Settings:
    """Resolve env → ``.ghdag/`` → unset (priority order lives here only)."""
    project = load_project_config(root)

    llm_models = env.ghdag_llm_models()
    if llm_models is None and project.models is not None:
        llm_models = str(project.models)

    language_pack = env.ghdag_language_pack()
    if language_pack is None and project.language is not None:
        language_pack = str(project.language)

    redact_patterns = env.ghdag_redact_patterns_path()
    if redact_patterns is None and project.redact is not None:
        redact_patterns = str(project.redact)

    vcs_config = env.ghdag_vcs_config()
    if vcs_config is None and project.vcs is not None:
        vcs_config = str(project.vcs)

    enable_git_raw = env.enable_git_raw()
    if enable_git_raw is not None:
        git_sink = env.enable_git()
    else:
        git_sink = project.vcs is not None

    engine_modules = env.ghdag_engine_modules()
    if engine_modules is None and project.engine_modules:
        engine_modules = ",".join(project.engine_modules)

    task_env_deny = env.ghdag_task_env_deny()
    if task_env_deny is None and project.task_env_deny:
        task_env_deny = ",".join(project.task_env_deny)

    etag_cache = env.ghdag_etag_cache()
    if etag_cache is None and project.etag_cache is not None:
        etag_cache = str(project.etag_cache)

    audit_path = env.ghdag_audit_path()
    if audit_path is None and project.audit_path is not None:
        audit_path = str(project.audit_path)

    return Settings(
        llm_models=llm_models,
        language_pack=language_pack,
        redact_patterns=redact_patterns,
        vcs_config=vcs_config,
        git_sink=git_sink,
        engine_modules=engine_modules,
        task_env_deny=task_env_deny,
        etag_cache=etag_cache,
        audit_path=audit_path,
        call_observers=project.call_observers,
    )


def _reject_unknown_keys(
    mapping: dict,
    allowed: frozenset[str],
    path: str,
    filename: str,
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        unknown_paths = ", ".join(f"{path}.{key}" for key in unknown)
        allowed_hint = ", ".join(sorted(allowed))
        raise ConfigError(
            f"{filename}: unknown key(s) in {path}: {unknown_paths}.",
            code="PROJECT_CONFIG_UNKNOWN_KEY",
            hint=f"Allowed: {allowed_hint}",
        )


def _parse_call_observers(data: dict, config_path: Path) -> tuple[str, ...]:
    if "call_observers" not in data:
        return ()
    value = data["call_observers"]
    if not isinstance(value, list):
        raise ConfigError(
            f"{config_path}: config.call_observers must be a list of strings",
            code="PROJECT_CONFIG_TYPE",
            hint="check the expected type for this key",
        )
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigError(
                f"{config_path}: config.call_observers[{index}] must be str",
                code="PROJECT_CONFIG_TYPE",
                hint="check the expected type for this key",
            )
        if item.count(":") != 1 or not item.split(":", 1)[0] or not item.split(":", 1)[1]:
            raise ConfigError(
                f"{config_path}: config.call_observers[{index}] must be "
                f'<module>:<callable>, got {item!r}',
                code="PROJECT_CONFIG_INVALID",
                hint='use "<module>:<callable>"',
            )
        result.append(item)
    return tuple(result)


def _parse_string_list(data: dict, key: str, config_path: Path) -> tuple[str, ...]:
    if key not in data:
        return ()
    value = data[key]
    if not isinstance(value, list):
        raise ConfigError(
            f"{config_path}: config.{key} must be a list of strings",
            code="PROJECT_CONFIG_TYPE",
            hint="check the expected type for this key",
        )
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigError(
                f"{config_path}: config.{key}[{index}] must be str",
                code="PROJECT_CONFIG_TYPE",
                hint="check the expected type for this key",
            )
    return tuple(value)


def _parse_optional_path(
    data: dict,
    key: str,
    root: Path,
    project_dir: Path,
    config_path: Path,
    *,
    named_file: str | None,
) -> Path | None:
    if key in data:
        value = data[key]
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(
                f"{config_path}: config.{key} must be a non-empty string",
                code="PROJECT_CONFIG_TYPE",
                hint="check the expected type for this key",
            )
        return _resolve_path(root, value)
    if named_file is None:
        return None
    default_path = project_dir / named_file
    if default_path.is_file():
        return default_path.resolve()
    return None


def _resolve_path(root: Path, value: str) -> Path:
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        return candidate
    return (root / value).expanduser()
