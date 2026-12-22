"""ghdag.llm._config — ENGINE_MODELS loading from YAML config"""

from __future__ import annotations

from pathlib import Path

import yaml

from ghdag.config.project import resolve_settings
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import GhdagError


class ConfigLoadError(GhdagError, ValueError):
    """Raised when the engine config file has an invalid structure."""

    code = "LLM_MODELS_CONFIG_INVALID"
    exit_code = 3


def _default_engine_models() -> dict[str, list[str]]:
    return {name: list(spec.allowed_models) for name, spec in ENGINE_SPECS.items()}


def load_engine_models(
    config_path: str | Path | None = None,
) -> dict[str, list[str]]:
    """Return ENGINE_MODELS.

    Args:
        config_path: YAML file path. If None, resolved in this order:
            1. models in .ghdag/ (resolve_settings)
            2. llm-models.yml in cwd
            3. Falls back to models from ENGINE_SPECS

    Returns:
        {"claude": ["opus-4-6", ...], "cursor": ["composer-2", ...]}

    Raises:
        ConfigLoadError: config_path specified but does not exist, the file
            cannot be read, is not valid YAML, or has an invalid structure
            (missing engines key, wrong types, etc.)
    """
    if config_path is not None:
        path = Path(config_path)
        if not path.exists():
            raise ConfigLoadError(
                f"Config file not found: {path}",
                hint=f"create {path} or pass an existing models file",
            )
        return _load_and_validate(path)

    # .ghdag/
    env_path = resolve_settings().llm_models
    if env_path:
        env_file = Path(env_path)
        if env_file.exists():
            return _load_and_validate(env_file)

    # cwd
    cwd_path = Path.cwd() / "llm-models.yml"
    if cwd_path.exists():
        return _load_and_validate(cwd_path)

    # fallback
    return _default_engine_models()


def _load_and_validate(path: Path) -> dict[str, list[str]]:
    """Load YAML file, validate structure, and return it."""
    try:
        with path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigLoadError(
            f"Cannot load models file {path}: {exc}", hint=f"fix or remove {path}"
        ) from exc

    if not isinstance(data, dict) or "engines" not in data:
        raise ConfigLoadError(
            f"Invalid config structure: {path}\n"
            f"Top-level 'engines' key is required."
        )

    engines = data["engines"]
    if not isinstance(engines, dict):
        raise ConfigLoadError(
            f"Invalid config structure: {path}\n"
            f"'engines' value must be a dict."
        )

    for engine_name, models in engines.items():
        if not isinstance(models, list):
            raise ConfigLoadError(
                f"Invalid config structure: {path}\n"
                f"engines.{engine_name} value must be list[str]. "
                f"Got: {type(models).__name__}"
            )
        for item in models:
            if not isinstance(item, str):
                raise ConfigLoadError(
                    f"Invalid config structure: {path}\n"
                    f"engines.{engine_name} list elements must be str. "
                    f"Got: {type(item).__name__}"
                )

    return engines
