"""EngineOutputAdapter Protocol."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Protocol, runtime_checkable

from ghdag.core.models.metrics import FailureClass, QuotaWindow, TokenUsage


class EngineErrorKind(str, Enum):
    CAPACITY = "CAPACITY"
    RATE_LIMIT = "RATE_LIMIT"
    AUTH = "AUTH"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class EngineError:
    kind: EngineErrorKind
    message: str
    retryable: bool
    resume_at: datetime | None = None


@runtime_checkable
class EngineOutputAdapter(Protocol):
    """Extract body text and usage from an engine-specific stdout format."""

    def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
        """Return the text bytes to write to result_path from stdout."""
        ...

    def extract_token_usage(self, stdout: bytes, stderr: bytes) -> TokenUsage | None:
        """Extract TokenUsage from stdout/stderr. Return None if unavailable."""
        ...

    def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple[QuotaWindow, ...]:
        """Extract remaining-quota windows from stdout/stderr. Return () if unavailable."""
        ...

    def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
        """Extract a resumable session_id from stdout/stderr. Return None if unavailable."""
        ...

    def extract_error(self, stdout: bytes, stderr: bytes) -> EngineError | None:
        """Extract an engine error from stdout/stderr. Return None if no error is detected."""
        ...

    def classify_failure(
        self,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
    ) -> FailureClass | None:
        """Infer a FailureClass from stdout/stderr on abnormal exit. Return None if unknown."""
        ...

    def command_streams(self, command: str) -> bool:
        """Whether *command* makes the engine emit stream events."""
        ...

    def extract_result_event_count(self, stdout: bytes, stderr: bytes) -> int | None:
        """Count result events in stdout/stderr. Return None if not counted."""
        ...

    def reconstruct_stream_text(self, stdout: bytes) -> str | None:
        """Rebuild the body text from stream output. Return None if unsupported."""
        ...

    def usage_probe_argv(self) -> list[str] | None:
        """Return the argv of a usage command, or None to run the normal probe prompt."""
        ...

    def quota_windows_from_usage(self, stdout: str, model: str) -> tuple[QuotaWindow, ...]:
        """Read quota windows from the output of the usage command."""
        ...

    def extract_final_text(self, stdout: bytes, stderr: bytes) -> bytes | None:
        """Return the last assistant utterance. Return None if unsupported."""
        ...
