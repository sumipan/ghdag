"""Centralized environment variable accessors for ghdag.

All ``os.environ`` reads for ghdag-owned and GitHub auth variables live here.
Callers receive values via these functions (or inject overrides as arguments).
"""

from __future__ import annotations

import contextvars
import os
from dataclasses import dataclass
from pathlib import Path

_pending_env_denied_count: contextvars.ContextVar[int] = contextvars.ContextVar(
    "ghdag_env_denied_count",
    default=0,
)

__all__ = [
    "github_token",
    "github_repositories_raw",
    "ghdag_audit_path",
    "ghdag_token_warn_threshold",
    "ghdag_llm_models",
    "ghdag_engine_modules",
    "engine_isolation_enabled",
    "enable_git",
    "enable_git_raw",
    "ghdag_vcs_config",
    "ghdag_state_dir",
    "state_dir",
    "RuntimePaths",
    "resolve_runtime_paths",
    "ghdag_language_pack",
    "stall_guard_enabled",
    "stall_guard_stall_sec",
    "stall_guard_interval_sec",
    "ghdag_task_env_deny",
    "ghdag_task_env_allow",
    "ghdag_redact_patterns_path",
    "quota_default_pause_seconds",
    "ghdag_rate_limit_max_wait_sec",
    "ghdag_etag_cache",
    "ghdag_forge",
    "ghdag_forge_root",
    "ghdag_exec_jsonl",
    "codex_home",
    "run_recorder_enabled",
    "set_pending_env_denied_count",
    "pending_env_denied_count",
]


def github_token() -> str | None:
    """Return ``GITHUB_TOKEN``, falling back to ``GH_TOKEN``."""
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def github_repositories_raw() -> str:
    """Return raw ``GITHUB_REPOSITORIES`` (comma-separated ``owner/repo`` list)."""
    return os.environ.get("GITHUB_REPOSITORIES", "")


def ghdag_audit_path() -> str | None:
    """Return ``GHDAG_AUDIT_PATH`` if set."""
    return os.environ.get("GHDAG_AUDIT_PATH")


def ghdag_token_warn_threshold() -> str | None:
    """Return raw ``GHDAG_TOKEN_WARN_THRESHOLD`` if set."""
    return os.environ.get("GHDAG_TOKEN_WARN_THRESHOLD")


def ghdag_llm_models() -> str | None:
    """Return ``GHDAG_LLM_MODELS`` path if set."""
    return os.environ.get("GHDAG_LLM_MODELS")


def ghdag_engine_modules() -> str | None:
    """Return raw ``GHDAG_ENGINE_MODULES`` (comma-separated import names) if set."""
    raw = os.environ.get("GHDAG_ENGINE_MODULES")
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def engine_isolation_enabled() -> bool:
    """Return whether ``GHDAG_ENGINE_ISOLATION`` opts in (``1``/``true``/``yes``/``on``)."""
    return os.environ.get("GHDAG_ENGINE_ISOLATION", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def enable_git_raw() -> str | None:
    """Return raw ``ENABLE_GIT`` when set and non-empty, else ``None``."""
    raw = os.environ.get("ENABLE_GIT")
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def enable_git() -> bool:
    """Return whether ``ENABLE_GIT`` opts in (``1``/``true``/``yes``, case-insensitive)."""
    return os.environ.get("ENABLE_GIT", "").strip().lower() in {"1", "true", "yes"}


def ghdag_vcs_config() -> str | None:
    """Return ``GHDAG_VCS_CONFIG`` (path to the VCS sink YAML) if set and non-empty."""
    return os.environ.get("GHDAG_VCS_CONFIG") or None


def ghdag_state_dir() -> str | None:
    """Return raw ``GHDAG_STATE_DIR`` if set."""
    return os.environ.get("GHDAG_STATE_DIR")


def state_dir(default: str | Path) -> Path:
    """Resolve the runtime state directory.

    Returns ``Path(GHDAG_STATE_DIR).expanduser()`` when the variable is non-empty,
    otherwise ``Path(default)``. Callers pass their historical default so behavior
    is unchanged when the variable is unset.
    """
    raw = (ghdag_state_dir() or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(default)


@dataclass(frozen=True)
class RuntimePaths:
    """Queue vs state paths derived from an exec.jsonl location."""

    queue_dir: Path
    state_dir: Path
    done_dir: Path
    running_dir: Path
    events_dir: Path
    cancel_dir: Path
    quota_state_path: Path
    audit_path: Path


def resolve_runtime_paths(exec_jsonl_path: str | Path) -> RuntimePaths:
    """Resolve runtime directories from an exec.jsonl path (no I/O, no ``resolve()``)."""
    queue_dir = Path(exec_jsonl_path).parent
    runtime_state = state_dir(queue_dir)
    return RuntimePaths(
        queue_dir=queue_dir,
        state_dir=runtime_state,
        done_dir=runtime_state / "done",
        running_dir=runtime_state / "running",
        events_dir=runtime_state / "events",
        cancel_dir=runtime_state / "cancel",
        quota_state_path=runtime_state / "quota-gate.json",
        audit_path=queue_dir / "audit.jsonl",
    )


def ghdag_language_pack() -> str | None:
    """Return ``GHDAG_LANGUAGE_PACK`` (path to a language pack YAML) if set and non-empty."""
    return os.environ.get("GHDAG_LANGUAGE_PACK") or None


def stall_guard_enabled() -> bool:
    """Return whether engine stall guard is on (default on; ``GHDAG_ENGINE_STALL_GUARD=0`` disables)."""
    return os.environ.get("GHDAG_ENGINE_STALL_GUARD", "1").strip() != "0"


def _positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    if value <= 0:
        return default
    return value


def stall_guard_stall_sec() -> float:
    """Seconds a stalled ``cat`` must persist before SIGTERM (``GHDAG_ENGINE_STALL_SEC``, default 180)."""
    return _positive_float_env("GHDAG_ENGINE_STALL_SEC", 180.0)


def stall_guard_interval_sec() -> float:
    """Minimum seconds between stall scans (``GHDAG_ENGINE_STALL_INTERVAL_SEC``, default 30)."""
    return _positive_float_env("GHDAG_ENGINE_STALL_INTERVAL_SEC", 30.0)


def ghdag_task_env_deny() -> str | None:
    """Return ``GHDAG_TASK_ENV_DENY`` (comma-separated fnmatch patterns) if set."""
    raw = os.environ.get("GHDAG_TASK_ENV_DENY")
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def ghdag_task_env_allow() -> str | None:
    """Return ``GHDAG_TASK_ENV_ALLOW`` (comma-separated fnmatch patterns) if set."""
    raw = os.environ.get("GHDAG_TASK_ENV_ALLOW")
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def set_pending_env_denied_count(count: int) -> None:
    """Stash env deny count for the next task_started audit on this context."""
    _pending_env_denied_count.set(count)


def pending_env_denied_count() -> int:
    return _pending_env_denied_count.get()


def ghdag_redact_patterns_path() -> str | None:
    """Return ``GHDAG_REDACT_PATTERNS`` file path if set."""
    raw = os.environ.get("GHDAG_REDACT_PATTERNS")
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def quota_default_pause_seconds() -> int:
    """Return ``GHDAG_QUOTA_DEFAULT_PAUSE_SECONDS`` (default ``18000``)."""
    raw = os.environ.get("GHDAG_QUOTA_DEFAULT_PAUSE_SECONDS", 18000)
    return int(raw)


def ghdag_rate_limit_max_wait_sec() -> int:
    """Return ``GHDAG_RATE_LIMIT_MAX_WAIT_SEC`` (default ``900`` when unset/invalid)."""
    raw = os.environ.get("GHDAG_RATE_LIMIT_MAX_WAIT_SEC")
    if raw is None or not raw.strip():
        return 900
    try:
        return int(raw)
    except ValueError:
        return 900


def ghdag_etag_cache() -> str | None:
    """Return raw ``GHDAG_ETAG_CACHE`` if set."""
    return os.environ.get("GHDAG_ETAG_CACHE")


def ghdag_forge() -> str | None:
    """Return raw ``GHDAG_FORGE`` if set."""
    return os.environ.get("GHDAG_FORGE")


def ghdag_forge_root() -> str | None:
    """Return raw ``GHDAG_FORGE_ROOT`` if set."""
    return os.environ.get("GHDAG_FORGE_ROOT")


def ghdag_exec_jsonl() -> str | None:
    """Return raw ``GHDAG_EXEC_JSONL`` if set."""
    return os.environ.get("GHDAG_EXEC_JSONL")


def codex_home() -> Path:
    """Return codex config directory (``CODEX_HOME`` or ``~/.codex``)."""
    raw = os.environ.get("CODEX_HOME")
    if raw is not None and raw.strip():
        return Path(raw).expanduser()
    return Path.home() / ".codex"


def run_recorder_enabled() -> bool:
    """Return whether ``ghdag run`` installs the built-in audit/metrics recorder (default on).

    Consumers with custom hooks that already write audit and metrics can set
    ``GHDAG_RUN_RECORDER=0`` before adopting a release with this default-on recorder.
    """
    return os.environ.get("GHDAG_RUN_RECORDER", "1").strip() != "0"
