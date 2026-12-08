"""ghdag.core.container — docker run prefix for ``sandbox="container"`` commands."""

from __future__ import annotations

import os
import shlex

from ghdag.core.capabilities import Permission
from ghdag.core.exceptions import ConfigError

__all__ = ["CONTAINER_WORKDIR", "container_prefix"]

CONTAINER_WORKDIR = "/work"


def container_prefix(
    permission: Permission, *, workdir: str = '"$PWD"'
) -> list[str]:
    """Build the shell tokens that run the engine CLI inside a container.

    Only ``workdir`` (mounted at ``/work``), ``container_mounts`` and the
    environment variable names in ``container_env`` are passed to the
    container. Environment values never appear on argv (``-e NAME`` only).

    ``workdir`` is emitted verbatim (it is shell syntax such as ``"$PWD"``);
    every other value is shell-quoted.

    Raises:
        ValueError: ``container_image`` is empty or an env entry is not a bare name.
    """
    if not permission.container_image:
        raise ConfigError(
            "sandbox='container' requires a non-empty container_image",
            code="PERMISSION_INVALID",
            hint="set container_image when using sandbox='container'",
        )

    docker_bin = permission.docker_bin
    tokens: list[str] = []
    if "/" in docker_bin:
        bin_dir = os.path.dirname(docker_bin)
        tokens += ["env", f"PATH={shlex.quote(bin_dir)}:$PATH"]

    work_mount = f"{workdir}:{CONTAINER_WORKDIR}"
    if permission.container_readonly:
        work_mount += ":ro"
    tokens += [
        shlex.quote(docker_bin), "run", "--rm", "-i",
        "-v", work_mount, "-w", CONTAINER_WORKDIR,
    ]
    if permission.container_readonly:
        tokens.append("--read-only")

    for mount in permission.container_mounts:
        tokens += ["-v", shlex.quote(os.path.expanduser(mount))]
    for name in permission.container_env:
        if not name or "=" in name:
            raise ConfigError(
                f"container_env entries must be variable names, got {name!r}",
                code="PERMISSION_INVALID",
                hint="list bare environment variable names in container_env",
            )
        tokens += ["-e", shlex.quote(name)]

    tokens.append(shlex.quote(permission.container_image))
    return tokens
