"""ghdag.llm.adapters — adapters converting CLI output to text/metrics.

The EngineOutputAdapter Protocol is responsible for extracting the body text
and TokenUsage from an engine-specific stdout format.
"""

from __future__ import annotations

import importlib
from typing import Protocol, cast, runtime_checkable

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import ConfigError
from ghdag.core.models.metrics import FailureClass, TokenUsage
from ghdag.core.ports.output import EngineError, EngineOutputAdapter


class _PassthroughAdapter:
    """Default for unknown engines: stdout passthrough, usage is None."""

    def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
        return stdout

    def extract_token_usage(self, stdout: bytes, stderr: bytes) -> TokenUsage | None:
        return None

    def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple:
        return ()

    def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
        return None

    def extract_error(self, stdout: bytes, stderr: bytes) -> EngineError | None:
        return None

    def classify_failure(
        self,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
    ) -> FailureClass | None:
        return None


_DEFAULT_ADAPTER = _PassthroughAdapter()


@runtime_checkable
class _FinalTextCapability(Protocol):
    def extract_final_text(self, stdout: bytes, stderr: bytes) -> bytes | None: ...


def extract_final_text(
    adapter: EngineOutputAdapter,
    stdout: bytes,
    stderr: bytes,
) -> bytes | None:
    """Return the last assistant utterance when the adapter supports it, else ``None``."""
    if isinstance(adapter, _FinalTextCapability):
        return adapter.extract_final_text(stdout, stderr)
    return None


def _load_output_adapter(ref: str) -> EngineOutputAdapter:
    module_path, _, class_name = ref.partition(":")
    if not module_path or not class_name:
        raise ConfigError(
            f"invalid output_adapter ref: {ref!r}",
            code="ENGINE_SPEC_INVALID",
            hint="use module.path:ClassName for output_adapter",
        )
    module = importlib.import_module(module_path)
    adapter_cls = getattr(module, class_name)
    return cast(EngineOutputAdapter, adapter_cls())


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


__all__ = ["EngineOutputAdapter", "get_output_adapter", "extract_final_text"]
