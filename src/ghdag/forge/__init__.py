"""Forge factory — GitHub / local backend selection via ``forge`` in ``.ghdag/config.yml``."""

from __future__ import annotations

from pathlib import Path

from ghdag.config.project import resolve_settings
from ghdag.core.exceptions import ConfigError, GitHubApiError
from ghdag.core.ports.forge import ForgePort
from ghdag.forge.local import LocalForge
from ghdag.github_client import GitHubClient

__all__ = [
    "ForgePort",
    "GitHubApiError",
    "GitHubClient",
    "LocalForge",
    "get_forge",
    "get_forges",
]


def _forge_kind() -> str:
    kind = (resolve_settings().forge or "github").strip().lower()
    if kind == "local":
        return "local"
    if kind == "github":
        return "github"
    raise ConfigError(
        f"Unknown forge {kind!r} in .ghdag/config.yml; expected 'github' or 'local'",
        code="FORGE_UNKNOWN",
        hint="set forge in .ghdag/config.yml to 'github' or 'local'",
    )


def _local_forge() -> LocalForge:
    configured = resolve_settings().forge_root
    root = str(configured) if configured is not None else ""
    if not root:
        raise ConfigError(
            "forge: local requires forge_root in .ghdag/config.yml",
            code="FORGE_ROOT_MISSING",
            hint=(
                "set forge_root in .ghdag/config.yml "
                "to the local forge data directory (a git checkout)"
            ),
        )
    return LocalForge(Path(root))


def get_forges(*, rate_limit_max_wait_sec: int | None = None) -> list[ForgePort]:
    if _forge_kind() == "github":
        import ghdag.github_client as github_client_module

        return github_client_module.create_github_clients(
            rate_limit_max_wait_sec=rate_limit_max_wait_sec,
        )
    return [_local_forge()]


def get_forge(repo: str | None = None) -> ForgePort:
    """Return a ForgePort implementation based on ``forge`` in ``.ghdag/config.yml``.

    - unset / ``github`` (default): :class:`~ghdag.github_client.GitHubClient`
    - ``local``: ``LocalForge`` using ``forge_root`` as data directory
    """
    if _forge_kind() == "local":
        return _local_forge()
    return GitHubClient(repo=repo)
