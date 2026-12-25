"""Forge factory — GitHub / local backend selection via GHDAG_FORGE or ``forge`` in config."""

from __future__ import annotations

from pathlib import Path

from ghdag.config import env
from ghdag.config.project import load_project_config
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
    raw = env.ghdag_forge()
    if not raw:
        raw = load_project_config().forge
    kind = (raw or "github").strip().lower()
    if kind == "local":
        return "local"
    if kind == "github":
        return "github"
    raise ConfigError(
        f"Unknown forge {kind!r}; expected 'github' or 'local' "
        f"(GHDAG_FORGE or config.forge)",
        code="FORGE_UNKNOWN",
        hint="set GHDAG_FORGE or forge in .ghdag/config.yml to 'github' or 'local'",
    )


def _local_forge() -> LocalForge:
    root = env.ghdag_forge_root()
    if not root:
        configured = load_project_config().forge_root
        if configured is not None:
            root = str(configured)
    if not root:
        raise ConfigError(
            "GHDAG_FORGE=local requires GHDAG_FORGE_ROOT or forge_root in .ghdag/config.yml",
            code="FORGE_ROOT_MISSING",
            hint=(
                "set GHDAG_FORGE_ROOT or forge_root in .ghdag/config.yml "
                "to the local forge data directory"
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
    """Return a ForgePort implementation based on ``GHDAG_FORGE`` or ``forge`` in config.

    - unset / ``github`` (default): :class:`~ghdag.github_client.GitHubClient`
    - ``local``: ``LocalForge`` using ``GHDAG_FORGE_ROOT`` or ``forge_root`` as data directory
    """
    if _forge_kind() == "local":
        return _local_forge()
    return GitHubClient(repo=repo)
