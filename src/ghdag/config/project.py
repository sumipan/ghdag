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
        "forge",
        "forge_root",
        "repositories",
    }
)

_NAMED_FILE_BY_KEY: dict[str, str] = {
    "models": "models.yml",
    "language": "language.yml",
    "redact": "redact.txt",
    "vcs": "vcs.yml",
}

_RENAMED_REDACT_FILE = "redact.yml"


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
    forge: str | None = None
    forge_root: Path | None = None
    repositories: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    """Effective settings for ghdag internals, read from ``.ghdag/`` only."""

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
    forge: str | None = None
    forge_root: str | None = None
    repositories: tuple[str, ...] = ()


def load_project_config(root: Path | None = None) -> ProjectConfig:
    """Read ``root``'s ``.ghdag/`` (default ``Path.cwd()``). Missing dir → empty config."""
    base = Path.cwd() if root is None else root
    project_dir = base / PROJECT_DIR_NAME
    config_path = project_dir / _CONFIG_BASENAME
    data: dict = {}
    if config_path.is_file():
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except UnicodeDecodeError as exc:
            raise ConfigError(
                f"{config_path}: file is not valid UTF-8: {exc}",
                code="PROJECT_CONFIG_INVALID",
                hint=f"save {config_path} as UTF-8",
            ) from exc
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
    _reject_renamed_files(data, project_dir)

    return ProjectConfig(
        engine_modules=_parse_module_names(data, config_path),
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
        forge=_parse_forge(data, config_path),
        forge_root=_parse_optional_path(
            data, "forge_root", base, project_dir, config_path, named_file=None
        ),
        repositories=_parse_repositories(data, config_path),
    )


def resolve_settings(root: Path | None = None) -> Settings:
    """Resolve ``.ghdag/`` → built-in defaults (moved environment variables are rejected)."""
    env.reject_moved_env()
    project = load_project_config(root)

    return Settings(
        llm_models=_optional_str(project.models),
        language_pack=_optional_str(project.language),
        redact_patterns=_optional_str(project.redact),
        vcs_config=_optional_str(project.vcs),
        git_sink=project.vcs is not None,
        engine_modules=",".join(project.engine_modules) or None,
        task_env_deny=",".join(project.task_env_deny) or None,
        etag_cache=_optional_str(project.etag_cache),
        audit_path=_optional_str(project.audit_path),
        call_observers=project.call_observers,
        forge=project.forge,
        forge_root=_optional_str(project.forge_root),
        repositories=project.repositories,
    )


def _optional_str(path: Path | None) -> str | None:
    return None if path is None else str(path)


def _reject_renamed_files(data: dict, project_dir: Path) -> None:
    old_redact = project_dir / _RENAMED_REDACT_FILE
    if "redact" not in data and old_redact.is_file():
        raise ConfigError(
            f"{old_redact}: rename it to {_NAMED_FILE_BY_KEY['redact']}",
            code="PROJECT_FILE_RENAMED",
            hint=(
                f"the redact patterns file is .ghdag/{_NAMED_FILE_BY_KEY['redact']} "
                "(one pattern per line)"
            ),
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


def _parse_optional_str(data: dict, key: str, config_path: Path) -> str | None:
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"{config_path}: config.{key} must be a non-empty string",
            code="PROJECT_CONFIG_TYPE",
            hint="check the expected type for this key",
        )
    return value.strip()


def _parse_forge(data: dict, config_path: Path) -> str | None:
    raw = _parse_optional_str(data, "forge", config_path)
    return None if raw is None else raw.lower()


def _parse_repositories(data: dict, config_path: Path) -> tuple[str, ...]:
    items = _parse_string_list(data, "repositories", config_path)
    result: list[str] = []
    for index, item in enumerate(items):
        stripped = item.strip()
        if "/" not in stripped:
            raise ConfigError(
                f"{config_path}: config.repositories[{index}] must be owner/repo, got {item!r}",
                code="PROJECT_CONFIG_INVALID",
                hint='use "owner/repo"',
            )
        owner, name = (part.strip() for part in stripped.split("/", 1))
        if not owner or not name:
            raise ConfigError(
                f"{config_path}: config.repositories[{index}] must be owner/repo, got {item!r}",
                code="PROJECT_CONFIG_INVALID",
                hint='use "owner/repo"',
            )
        result.append(f"{owner}/{name}")
    return tuple(result)


def _parse_module_names(data: dict, config_path: Path) -> tuple[str, ...]:
    names = _parse_string_list(data, "engine_modules", config_path)
    for index, name in enumerate(names):
        if not name.strip():
            raise ConfigError(
                f"{config_path}: config.engine_modules[{index}] must be a non-empty module name",
                code="PROJECT_CONFIG_INVALID",
                hint="engine_modules: [my_host.engines, ...] (Python module names)",
            )
    return names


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
