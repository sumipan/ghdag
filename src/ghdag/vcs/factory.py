"""ghdag.vcs.factory — git sink lookup from ``vcs`` in ``.ghdag/``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from ghdag.config.project import resolve_settings
from ghdag.core.exceptions import ConfigError
from ghdag.vcs.sink import GitSink, NullSink

__all__ = ["get_sink", "git_enabled"]

VCS_CONFIG_KEYS: frozenset[str] = frozenset({"sinks", "audit_path"})
VCS_SINK_KEYS: frozenset[str] = frozenset(
    {"repo_root", "branch", "owner", "allow_prefixes", "remote", "push", "layer"}
)


def git_enabled() -> bool:
    """Return whether sinks write to git (``vcs`` is configured in ``.ghdag/``)."""
    return resolve_settings().git_sink


def _unknown_keys_error(
    unknown_paths: list[str], allowed: frozenset[str], where: str, filename: str
) -> ConfigError:
    return ConfigError(
        f"{filename}: unknown key(s) in {where}: {', '.join(unknown_paths)}.",
        code="VCS_CONFIG_UNKNOWN_KEY",
        hint=f"Allowed: {', '.join(sorted(allowed))}",
    )


def _load_config(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"cannot load vcs config {path}: file is not valid UTF-8: {exc}",
            code="VCS_CONFIG_INVALID",
            hint=f"save {path} as UTF-8",
        ) from exc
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
    unknown = sorted(str(k) for k in data if k not in VCS_CONFIG_KEYS)
    if unknown:
        raise _unknown_keys_error(unknown, VCS_CONFIG_KEYS, "top level", path)
    sinks = data.get("sinks")
    if sinks is None:
        return data
    if not isinstance(sinks, dict):
        raise ConfigError(
            f"sinks must be a mapping in {path}",
            code="VCS_CONFIG_INVALID",
            hint="use a YAML mapping of sink name to sink settings under sinks",
        )
    unknown_sink_keys: list[str] = []
    for sink_name, sink in sinks.items():
        if not isinstance(sink, dict):
            raise ConfigError(
                f"sinks.{sink_name} must be a mapping in {path}",
                code="VCS_CONFIG_INVALID",
                hint=f"use a YAML mapping of sink keys under sinks.{sink_name}",
            )
        unknown_sink_keys.extend(
            f"sinks.{sink_name}.{key}" for key in sink if key not in VCS_SINK_KEYS
        )
    if unknown_sink_keys:
        raise _unknown_keys_error(sorted(unknown_sink_keys), VCS_SINK_KEYS, "sinks", path)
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
            hint="set the required sink keys (repo_root, branch, owner, allow_prefixes) in .ghdag/vcs.yml",
        ) from exc
