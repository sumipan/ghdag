"""ghdag.llm.registry — engine registration and module loading."""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

from ghdag.config.project import resolve_settings
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec
from ghdag.core.exceptions import ConfigError

__all__ = ["load_engine_modules", "register_engine"]

_ENGINE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")

_LOADED_MODULES: set[str] = set()
_LOAD_COMPLETE = False
_LOADING = False

_MODULE_IMPORT_HINT = (
    "check engine_modules names in .ghdag/config.yml, PYTHONPATH, and that "
    "each module calls register_engine on import"
)


def register_engine(spec: EngineSpec) -> None:
    """Register one engine spec in the process-wide ``ENGINE_SPECS`` table."""
    name = spec.name
    if not name or _ENGINE_NAME_RE.fullmatch(name) is None:
        raise ConfigError(
            f"Invalid engine name {name!r}",
            code="ENGINE_NAME_INVALID",
            hint="use a lowercase identifier matching ^[a-z][a-z0-9_-]*$",
        )
    if name in ENGINE_SPECS:
        raise ConfigError(
            f"Engine {name!r} is already registered",
            code="ENGINE_ALREADY_REGISTERED",
            hint=(
                "pick a different engine name or remove the duplicate "
                "register_engine call"
            ),
        )
    if spec.output_adapter is not None:
        from ghdag.core.ports.contract import require_methods
        from ghdag.core.ports.output import EngineOutputAdapter
        from ghdag.llm.adapters import resolve_output_adapter_class

        require_methods(
            resolve_output_adapter_class(spec.output_adapter),
            EngineOutputAdapter,
            kind="output adapter class",
            code="ENGINE_SPEC_INVALID",
            hint=(
                "inherit ghdag.llm.EngineOutputAdapterBase, "
                "which has a default for every method"
            ),
        )
    ENGINE_SPECS[name] = spec
    _sync_runtime_engine_tables(name, spec)


def _sync_runtime_engine_tables(name: str, spec: EngineSpec) -> None:
    from ghdag.llm import engines as engines_mod

    engines_mod.ENGINE_DEFAULTS[name] = spec.default_model
    engines_mod._ENGINE_MODELS = None


def load_engine_modules() -> None:
    """Import modules listed in ``engine_modules`` of ``.ghdag/config.yml`` once per process."""
    global _LOAD_COMPLETE, _LOADING
    if _LOAD_COMPLETE or _LOADING:
        return

    raw = resolve_settings().engine_modules
    if raw is None:
        _LOAD_COMPLETE = True
        return
    module_names = [part.strip() for part in raw.split(",") if part.strip()]
    if not module_names:
        _LOAD_COMPLETE = True
        return

    cwd = str(Path.cwd())
    path_added = False
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
        path_added = True

    _LOADING = True
    try:
        for module_name in module_names:
            if module_name in _LOADED_MODULES:
                continue
            try:
                importlib.import_module(module_name)
            except ConfigError as exc:
                if exc.code == "ENGINE_SPEC_INVALID":
                    raise
                raise ConfigError(
                    f"Failed to import engine module {module_name!r}: {exc}",
                    code="ENGINE_MODULE_IMPORT_FAILED",
                    hint=_MODULE_IMPORT_HINT,
                ) from exc
            except Exception as exc:
                raise ConfigError(
                    f"Failed to import engine module {module_name!r}: {exc}",
                    code="ENGINE_MODULE_IMPORT_FAILED",
                    hint=_MODULE_IMPORT_HINT,
                ) from exc
            _LOADED_MODULES.add(module_name)
        _LOAD_COMPLETE = True
    finally:
        _LOADING = False
        if path_added and cwd in sys.path:
            sys.path.remove(cwd)
