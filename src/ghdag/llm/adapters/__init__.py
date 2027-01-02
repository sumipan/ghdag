"""ghdag.llm.adapters — adapters converting CLI output to text/metrics.

The EngineOutputAdapter Protocol is responsible for extracting the body text
and TokenUsage from an engine-specific stdout format.
"""

from __future__ import annotations

import importlib
from typing import cast

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import ConfigError
from ghdag.core.ports.output import EngineOutputAdapter
from ghdag.llm.adapters.base import EngineOutputAdapterBase


class _PassthroughAdapter(EngineOutputAdapterBase):
    """Default for unknown engines: stdout passthrough, usage is None."""


_DEFAULT_ADAPTER = _PassthroughAdapter()


def extract_final_text(
    adapter: EngineOutputAdapter,
    stdout: bytes,
    stderr: bytes,
) -> bytes | None:
    """Return the last assistant utterance when the adapter supports it, else ``None``."""
    return adapter.extract_final_text(stdout, stderr)


def resolve_output_adapter_class(ref: str) -> type:
    """Resolve a ``module.path:ClassName`` ref to the adapter class."""
    module_path, _, class_name = ref.partition(":")
    if not module_path or not class_name:
        raise ConfigError(
            f"invalid output_adapter ref: {ref!r}",
            code="ENGINE_SPEC_INVALID",
            hint="use module.path:ClassName for output_adapter",
        )
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise ConfigError(
            f"cannot import output_adapter module {module_path!r}: {exc}",
            code="ENGINE_SPEC_INVALID",
            hint="use an importable module.path:ClassName for output_adapter",
        ) from exc
    adapter_cls = getattr(module, class_name, None)
    if not isinstance(adapter_cls, type):
        raise ConfigError(
            f"output_adapter {ref!r}: {module_path!r} has no class {class_name!r}",
            code="ENGINE_SPEC_INVALID",
            hint="use module.path:ClassName for output_adapter",
        )
    return adapter_cls


def _load_output_adapter(ref: str) -> EngineOutputAdapter:
    return cast(EngineOutputAdapter, resolve_output_adapter_class(ref)())


def get_output_adapter(engine: str | None) -> EngineOutputAdapter:
    """Return the appropriate EngineOutputAdapter for an engine name.

    Resolution order: ENGINE_SPECS[engine].output_adapter (import path), else passthrough.
    """
    if engine is None:
        return _DEFAULT_ADAPTER
    spec = ENGINE_SPECS.get(engine)
    if spec is None or spec.output_adapter is None:
        return _DEFAULT_ADAPTER
    return _load_output_adapter(spec.output_adapter)


__all__ = [
    "EngineOutputAdapter",
    "EngineOutputAdapterBase",
    "get_output_adapter",
    "extract_final_text",
    "resolve_output_adapter_class",
]
