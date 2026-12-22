"""ghdag.vcs.factory — git sink lookup from ``vcs`` in ``.ghdag/``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from ghdag.config.project import resolve_settings
from ghdag.core.exceptions import ConfigError
from ghdag.vcs.sink import GitSink, NullSink

__all__ = ["get_sink", "git_enabled"]

def git_enabled() -> bool:
    """Return whether sinks write to git (``vcs`` is configured in ``.ghdag/``)."""
    return resolve_settings().git_sink


def _load_config(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(
            f"cannot load vcs config {path}: {exc}",
            code="VCS_CONFIG_INVALID",
            hint=f"fix or remove {path}",
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(
            f"vcs config must be a mapping: {path}",
            code="VCS_CONFIG_INVALID",
            hint="use a YAML mapping with sinks and optional audit_path",
        )
    return data


def get_sink(name: str) -> GitSink | NullSink:
    """Return the sink named ``name``.

    ``NullSink`` when ``.ghdag/`` has no ``vcs`` config;
    ``ConfigError`` when the config has no ``sinks.<name>`` entry.
    """
    settings = resolve_settings()
    env_audit = settings.audit_path
    config_path = settings.vcs_config
    if config_path is None:
        return NullSink(
            name, reason="no vcs in .ghdag/", audit_path=Path(env_audit) if env_audit else None
        )

    data = _load_config(config_path)
    sinks = data.get("sinks") or {}
    if not isinstance(sinks, dict) or name not in sinks:
        raise ConfigError(
            f"sink {name!r} is not defined in {config_path}",
            code="VCS_CONFIG_INVALID",
            hint="add the sink name under sinks in .ghdag/vcs.yml",
        )
    audit = data.get("audit_path") or env_audit
    try:
        return GitSink(**dict(sinks[name]), name=name, audit_path=Path(audit) if audit else None)
    except TypeError as exc:
        raise ConfigError(
            f"invalid config for sink {name!r} in {config_path}: {exc}",
            code="VCS_CONFIG_INVALID",
            hint="check sink keys (push, paths, remote) in .ghdag/vcs.yml",
        ) from exc
