"""Centralized environment variable accessors for ghdag.

All ``os.environ`` reads for ghdag-owned and GitHub auth variables live here.
Callers receive values via these functions (or inject overrides as arguments).
"""

from __future__ import annotations

import contextvars
import os
from dataclasses import dataclass
from pathlib import Path

from ghdag.core.exceptions import ConfigError

_pending_env_denied_count: contextvars.ContextVar[int] = contextvars.ContextVar(
    "ghdag_env_denied_count",
    default=0,
)

__all__ = [
    "github_token",
    "github_repositories_raw",
    "RuntimePaths",
    "resolve_runtime_paths",
    "resolve_pipeline_state_dir",
    "ghdag_forge",
    "ghdag_forge_root",
    "ghdag_quota_view",
    "ghdag_task_records",
    "codex_home",
    "MOVED_ENV",
    "reject_moved_env",
    "set_pending_env_denied_count",
    "pending_env_denied_count",
]

# Environment variables ghdag no longer reads, mapped to where the setting moved.
MOVED_ENV: dict[str, str] = {
    "GHDAG_LLM_MODELS": ".ghdag/models.yml (or models in .ghdag/config.yml)",
    "GHDAG_LANGUAGE_PACK": ".ghdag/language.yml (or language in .ghdag/config.yml)",
    "GHDAG_REDACT_PATTERNS": ".ghdag/redact.txt (or redact in .ghdag/config.yml)",
    "GHDAG_VCS_CONFIG": (
        ".ghdag/vcs.yml (or vcs in .ghdag/config.yml); the git sink is on when it exists"
    ),
    "GHDAG_ENGINE_MODULES": "engine_modules in .ghdag/config.yml",
    "GHDAG_TASK_ENV_DENY": "task_env_deny in .ghdag/config.yml",
    "GHDAG_ETAG_CACHE": "etag_cache in .ghdag/config.yml",
    "GHDAG_AUDIT_PATH": "audit_path in .ghdag/config.yml",
    "GHDAG_STATE_DIR": (
        "removed; state lives next to exec.jsonl, pass --pipeline-state-dir "
        "(watch, trigger, status, mcp, dag recover) or --state-dir "
        "(dag cancel, quota, node) to the command"
    ),
    "GHDAG_EXEC_JSONL": "ghdag status --exec-jsonl (default jobs/exec.jsonl)",
    "GHDAG_RUN_RECORDER": "ghdag run --no-recorder",
    "GHDAG_ENGINE_ISOLATION": "removed; pass isolation=True to the engine call",
}


def reject_moved_env() -> None:
    """Raise ``ConfigError`` (``ENV_MOVED``) when any :data:`MOVED_ENV` name is set."""
    found = [name for name in MOVED_ENV if name in os.environ]
    if not found:
        return
    moved = "; ".join(f"{name} -> {MOVED_ENV[name]}" for name in found)
    raise ConfigError(
        f"environment variables moved: {moved}",
        code="ENV_MOVED",
        hint="unset these environment variables and write the settings under .ghdag/",
    )


def github_token() -> str | None:
    """Return ``GITHUB_TOKEN``, falling back to ``GH_TOKEN``."""
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def github_repositories_raw() -> str:
    """Return raw ``GITHUB_REPOSITORIES`` (comma-separated ``owner/repo`` list)."""
    return os.environ.get("GITHUB_REPOSITORIES", "")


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
    runtime_state = queue_dir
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


def resolve_pipeline_state_dir(
    explicit: str | Path | None,
    exec_jsonl_path: str | Path,
    *,
    base_dir: str | Path = ".",
) -> Path:
    """Return the pipeline state directory (no I/O besides path resolution).

    ``explicit`` wins and is returned unresolved. Otherwise, when the
    ``exec.jsonl`` lives in a directory named ``jobs``, the state directory is
    ``<that directory's parent>/.pipeline-state``; else ``base_dir/.pipeline-state``.
    """
    if explicit is not None:
        return Path(explicit)
    queue_dir = Path(exec_jsonl_path).resolve().parent
    if queue_dir.name == "jobs":
        return queue_dir.parent / ".pipeline-state"
    return Path(base_dir) / ".pipeline-state"


def set_pending_env_denied_count(count: int) -> None:
    """Stash env deny count for the next task_started audit on this context."""
    _pending_env_denied_count.set(count)


def pending_env_denied_count() -> int:
    return _pending_env_denied_count.get()


def ghdag_forge() -> str | None:
    """Return raw ``GHDAG_FORGE`` if set."""
    return os.environ.get("GHDAG_FORGE")


def ghdag_forge_root() -> str | None:
    """Return raw ``GHDAG_FORGE_ROOT`` if set."""
    return os.environ.get("GHDAG_FORGE_ROOT")


def ghdag_quota_view() -> str | None:
    """Return ``GHDAG_QUOTA_VIEW`` (quota view file ghdag passes to node tasks) if non-empty."""
    return os.environ.get("GHDAG_QUOTA_VIEW") or None


def ghdag_task_records() -> str | None:
    """Return ``GHDAG_TASK_RECORDS`` (task metrics JSONL sink path) if non-empty."""
    return os.environ.get("GHDAG_TASK_RECORDS") or None


def codex_home() -> Path:
    """Return codex config directory (``CODEX_HOME`` or ``~/.codex``)."""
    raw = os.environ.get("CODEX_HOME")
    if raw is not None and raw.strip():
        return Path(raw).expanduser()
    return Path.home() / ".codex"

