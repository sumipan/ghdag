"""ghdag.core.exceptions — shared exception base for ghdag."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from ghdag.core.timefmt import record_epoch, record_ts


class GhdagError(Exception):
    """Common base exception for ghdag."""

    code = "GHDAG_ERROR"
    exit_code = 1

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code if code is not None else type(self).code
        self.hint = hint

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "exit_code": type(self).exit_code,
        }


class ConfigError(GhdagError, ValueError):
    """Invalid configuration or input validation failure."""

    code = "CONFIG_INVALID"
    exit_code = 3


class CliUsageError(GhdagError):
    """CLI argument combination or usage error."""

    code = "CLI_USAGE"
    exit_code = 2


class GitHubApiError(GhdagError):
    """Common base for GitHub API operations. Holds status_code and message."""

    code = "GITHUB_API_ERROR"
    exit_code = 4

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        self.status_code = status_code
        super().__init__(message, code=code, hint=hint)


class AuthError(GitHubApiError):
    """Authentication failure (401, token not set)."""

    code = "GITHUB_AUTH"


class RateLimitError(GitHubApiError):
    """Rate limit exceeded (403 or 429 with `Retry-After`, or `X-RateLimit-Remaining: 0`)."""

    code = "GITHUB_RATE_LIMIT"

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        reset_at: int | None = None,
        *,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        self.reset_at = reset_at
        if hint is None and reset_at is not None:
            hint = record_epoch(reset_at)
        super().__init__(message, status_code=status_code, code=code, hint=hint)


class PermissionDeniedError(GitHubApiError):
    """Insufficient permissions (403, 404 private repo)."""

    code = "GITHUB_PERMISSION_DENIED"


class NetworkError(GitHubApiError):
    """Network error such as connection timeout or DNS resolution failure."""

    code = "GITHUB_NETWORK"


class EnginePausedError(GhdagError):
    """All candidate engines for a step are quota-paused during enqueue."""

    code = "ENGINE_PAUSED"
    exit_code = 1

    def __init__(
        self,
        message: str,
        *,
        step_id: str,
        engines: tuple[str, ...],
        reason: str | None,
        resume_at: datetime | None,
        hint: str | None = None,
    ) -> None:
        self.step_id = step_id
        self.engines = engines
        self.reason = reason
        self.resume_at = resume_at
        if hint is None and resume_at is not None:
            hint = record_ts(resume_at)
        super().__init__(message, hint=hint)


class RunnerLockedError(GhdagError, BlockingIOError):
    """Another runner holds the queue lock."""

    code = "RUNNER_LOCKED"
    exit_code = 1


class TaskResultTimeoutError(GhdagError, TimeoutError):
    """A queue task did not finish before the wait timeout."""

    code = "TASK_RESULT_TIMEOUT"
    exit_code = 1


class EngineCapabilityError(GhdagError, NotImplementedError):
    """The engine cannot honour a requested permission field or resume."""

    code = "ENGINE_CAPABILITY_UNSUPPORTED"
    exit_code = 3


class InputFileNotFoundError(GhdagError, FileNotFoundError):
    """A required input file (note, template) does not exist."""

    code = "INPUT_FILE_NOT_FOUND"
    exit_code = 3


class ForgeLockTimeoutError(GhdagError, TimeoutError):
    """A LocalForge lock file could not be acquired before the deadline."""

    code = "FORGE_LOCK_TIMEOUT"
    exit_code = 1


class FileLockTimeoutError(GhdagError, TimeoutError):
    """``file_lock`` could not take the lock before its timeout."""

    code = "FILE_LOCK_TIMEOUT"
    exit_code = 1


class ForgeCapabilityError(GhdagError, NotImplementedError):
    """The forge backend does not support the requested operation."""

    code = "FORGE_CAPABILITY_UNSUPPORTED"
    exit_code = 3


class GitHubGraphQLError(GitHubApiError, RuntimeError):
    """A GitHub GraphQL call failed or returned an ``errors`` field."""

    code = "GITHUB_GRAPHQL_ERROR"


class GitHubCliError(GhdagError, RuntimeError):
    """A ``python -m ghdag.github_cli`` command failed outside argument parsing."""

    code = "GITHUB_CLI_ERROR"
    exit_code = 1


class LLMParseError(GhdagError):
    """Raised when a response violates the output_format contract."""

    code = "LLM_OUTPUT_NOT_JSON"
    exit_code = 3

    def __init__(self, raw: str, reason: str):
        self.raw = raw
        self.reason = reason
        super().__init__(
            f"LLM output parse failed: {reason}",
            hint="Return exactly one JSON object; surrounding prose and a code fence are allowed",
        )


def print_cli_error(exc: GhdagError) -> None:
    """Print ``exc`` to stderr in the coded ``error[<code>]: <message>`` form."""
    print(f"error[{exc.code}]: {exc.message}", file=sys.stderr)
    if exc.hint:
        print(f"  hint: {exc.hint}", file=sys.stderr)


def input_file_unreadable(
    path: Path | str, exc: OSError | UnicodeDecodeError
) -> GhdagError:
    """Build the ``INPUT_FILE_UNREADABLE`` error for a failed input-file read.

    Returns the error; the caller raises it (``raise ... from exc``).
    """
    if isinstance(exc, UnicodeDecodeError):
        shown: Path | str = path
        reason = f"not valid UTF-8 ({exc.reason} at byte {exc.start})"
        hint = "the file must be UTF-8 encoded JSON Lines"
    else:
        shown = exc.filename if exc.filename else path
        reason = exc.strerror or str(exc)
        if isinstance(exc, IsADirectoryError):
            hint = "pass the path of a file, not a directory"
        elif isinstance(exc, PermissionError):
            hint = "check that the file is readable by the user running ghdag"
        else:
            hint = "check that the path exists and is a readable regular file"
    return GhdagError(
        f"cannot read {shown}: {reason}",
        code="INPUT_FILE_UNREADABLE",
        hint=hint,
    )
