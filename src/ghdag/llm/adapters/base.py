"""Base class for engine output adapters, with a "not supported" default per method."""

from __future__ import annotations

from ghdag.core.models.metrics import FailureClass, QuotaWindow, TokenUsage
from ghdag.core.ports.output import EngineError, EngineOutputAdapter

__all__ = ["EngineOutputAdapterBase", "overrides_adapter_default"]


class EngineOutputAdapterBase:
    """Base class for engine output adapters, with a "not supported" default for every method."""

    def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
        """Default: stdout is the body unchanged."""
        return stdout

    def extract_token_usage(self, stdout: bytes, stderr: bytes) -> TokenUsage | None:
        """Default: ``None`` (usage not reported)."""
        return None

    def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple[QuotaWindow, ...]:
        """Default: ``()`` (no quota windows)."""
        return ()

    def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
        """Default: ``None`` (the run is not resumable)."""
        return None

    def extract_error(self, stdout: bytes, stderr: bytes) -> EngineError | None:
        """Default: ``None`` (no engine error detected)."""
        return None

    def classify_failure(
        self,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
    ) -> FailureClass | None:
        """Default: ``None`` (failure class unknown)."""
        return None

    def command_streams(self, command: str) -> bool:
        """Default: ``False`` (the engine emits no stream events)."""
        return False

    def extract_result_event_count(self, stdout: bytes, stderr: bytes) -> int | None:
        """Default: ``None`` (result events are not counted; not the same as ``0``)."""
        return None

    def reconstruct_stream_text(self, stdout: bytes) -> str | None:
        """Default: ``None`` (no reconstruction; ``extract_stream_result`` is used)."""
        return None

    def usage_probe_argv(self) -> list[str] | None:
        """Default: ``None`` (no usage command; the normal probe prompt is run)."""
        return None

    def quota_windows_from_usage(self, stdout: str, model: str) -> tuple[QuotaWindow, ...]:
        """Default: ``()`` (the windows are read with ``extract_quota_windows``)."""
        return ()

    def extract_final_text(self, stdout: bytes, stderr: bytes) -> bytes | None:
        """Default: ``None`` (the last assistant utterance is not supported)."""
        return None


def overrides_adapter_default(adapter: EngineOutputAdapter, name: str) -> bool:
    """Whether the adapter implements *name* itself instead of the base-class default.

    False only when the adapter is an EngineOutputAdapterBase and the method is
    the base-class function.
    """
    if isinstance(adapter, EngineOutputAdapterBase):
        return getattr(type(adapter), name) is not getattr(EngineOutputAdapterBase, name)
    return True
