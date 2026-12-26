"""ghdag.llm._config — ENGINE_MODELS loading from YAML config"""

from __future__ import annotations

import difflib
from pathlib import Path

import yaml

from ghdag.config.project import resolve_settings
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import ConfigError, GhdagError

_MOVED_MODELS_FILE = "llm-models.yml"

MODELS_FILE_KEYS: frozenset[str] = frozenset({"engines"})


class ConfigLoadError(GhdagError, ValueError):
    """Raised when the engine config file has an invalid structure."""

    code = "LLM_MODELS_CONFIG_INVALID"
    exit_code = 3


class EngineModelsArgumentError(GhdagError, TypeError):
    """``load_engine_models`` was given both ``config_path`` and ``root``."""

    code = "LLM_MODELS_ARGUMENT_CONFLICT"
    exit_code = 3


def load_engine_models(
    config_path: str | Path | None = None,
    *,
    root: str | Path | None = None,
) -> dict[str, list[str]]:
    """Return ENGINE_MODELS.

    Args:
        root: Project root to search instead of the working directory
            (``<root>/.ghdag/``). Cannot be combined with config_path.
        config_path: YAML file path. If None, resolved in this order:
            1. models in .ghdag/ (resolve_settings): .ghdag/models.yml or the
               models key of .ghdag/config.yml
            2. No models file: an empty list for every engine in ENGINE_SPECS

    Returns:
        {"claude": ["opus-4-6", ...], "cursor": ["composer-2", ...]} from the
        models file. Without a models file, {"claude": [], "cursor": [], ...};
        an empty list means the engine's models are not restricted.

    Raises:
        EngineModelsArgumentError: (a TypeError, code LLM_MODELS_ARGUMENT_CONFLICT)
            both config_path and root were given
        ConfigLoadError: config_path specified but does not exist, the file
            cannot be read, is not valid YAML, or has an invalid structure
            (missing engines key, unknown top-level key, wrong types, etc.); or the models key of
            .ghdag/config.yml points at a file that does not exist
        ConfigError: (code LLM_MODELS_FILE_MOVED) a models file named
            like the old working-directory one exists in cwd and no models
            file is configured under .ghdag/
    """
    if config_path is not None and root is not None:
        raise EngineModelsArgumentError(
            "load_engine_models: pass config_path or root, not both",
            hint="pass config_path for an explicit models file, or root to search <root>/.ghdag/, not both",
        )
    if config_path is not None:
        path = Path(config_path)
        if not path.exists():
            raise ConfigLoadError(
                f"Config file not found: {path}",
                hint=f"create {path} or pass an existing models file",
            )
        return _load_and_validate(path)

    base = Path.cwd() if root is None else Path(root)
    models_path = resolve_settings(None if root is None else Path(root)).llm_models
    if models_path:
        models_file = Path(models_path)
        if not models_file.exists():
            raise ConfigLoadError(
                f"Models file not found: {models_path}",
                hint=(
                    f"create {models_path}, or fix or delete the models key "
                    "in .ghdag/config.yml"
                ),
            )
        return _load_and_validate(models_file)

    moved = base / _MOVED_MODELS_FILE
    if moved.exists():
        raise ConfigError(
            f"{moved}: move it to .ghdag/models.yml",
            code="LLM_MODELS_FILE_MOVED",
            hint=(
                "move the file to .ghdag/models.yml or set models in "
                f".ghdag/config.yml; ./{_MOVED_MODELS_FILE} is no longer read"
            ),
        )

    # fallback: no restriction
    return {name: [] for name in ENGINE_SPECS}


def _load_and_validate(path: Path) -> dict[str, list[str]]:
    """Load YAML file, validate structure, and return it."""
    try:
        with path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except UnicodeDecodeError as exc:
        raise ConfigLoadError(
            f"Cannot load models file {path}: file is not valid UTF-8: {exc}",
            hint=f"save {path} as UTF-8",
        ) from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigLoadError(
            f"Cannot load models file {path}: {exc}", hint=f"fix or remove {path}"
        ) from exc

    if not isinstance(data, dict) or "engines" not in data:
        raise ConfigLoadError(
            f"Invalid config structure: {path}\n"
            f"Top-level 'engines' key is required.",
            hint="use a top-level engines mapping, e.g. engines: {claude: [model-id]}",
        )

    unknown = sorted(str(k) for k in data if k not in MODELS_FILE_KEYS)
    if unknown:
        raise ConfigLoadError(
            f"{path}: unknown top-level key(s): {', '.join(unknown)}",
            code="LLM_MODELS_UNKNOWN_KEY",
            hint="allowed top-level keys: " + ", ".join(sorted(MODELS_FILE_KEYS)),
        )

    engines = data["engines"]
    if not isinstance(engines, dict):
        raise ConfigLoadError(
            f"Invalid config structure: {path}\n"
            f"'engines' value must be a dict.",
            hint="engines must map engine name to a model list, e.g. engines: {claude: [model-id]}",
        )

    for engine_name, models in engines.items():
        if not isinstance(models, list):
            raise ConfigLoadError(
                f"Invalid config structure: {path}\n"
                f"engines.{engine_name} value must be list[str]. "
                f"Got: {type(models).__name__}",
                hint=(
                    f"engines.{engine_name} must be a list of model ids, "
                    f"e.g. {engine_name}: [model-id]"
                ),
            )
        for item in models:
            if not isinstance(item, str):
                raise ConfigLoadError(
                    f"Invalid config structure: {path}\n"
                    f"engines.{engine_name} list elements must be str. "
                    f"Got: {type(item).__name__}",
                    hint=(
                        f"quote each model id under engines.{engine_name} as a string, "
                        f'e.g. {engine_name}: ["model-id"]'
                    ),
                )

    from ghdag.llm.registry import load_engine_modules

    load_engine_modules()
    unknown_engines = sorted(str(k) for k in engines if k not in ENGINE_SPECS)
    if unknown_engines:
        registered = sorted(ENGINE_SPECS)
        parts = ["registered engines: " + ", ".join(registered)]
        for name in unknown_engines:
            close = difflib.get_close_matches(name, registered, n=1)
            if close:
                parts.append(f"did you mean '{close[0]}' for '{name}'?")
        parts.append(
            "a custom engine must be registered with register_engine in a "
            "module listed in engine_modules of .ghdag/config.yml"
        )
        raise ConfigLoadError(
            f"{path}: unknown engine name(s) under engines: "
            f"{', '.join(unknown_engines)}",
            code="LLM_MODELS_UNKNOWN_ENGINE",
            hint="; ".join(parts),
        )

    return engines
