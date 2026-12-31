"""ghdag.vcs.factory — git sink lookup from ``vcs`` in ``.ghdag/``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from ghdag.config.project import resolve_settings
from ghdag.core.exceptions import ConfigError
from ghdag.vcs.sink import GitSink, NullSink

__all__ = ["get_sink", "git_enabled"]

VCS_CONFIG_KEYS: frozenset[str] = frozenset({"sinks"})
VCS_SINK_KEYS: frozenset[str] = frozenset(
    {"repo_root", "branch", "owner", "allow_prefixes", "remote", "push", "layer"}
)
_VCS_SINK_REQUIRED: tuple[str, ...] = ("repo_root", "branch", "owner", "allow_prefixes")
# key -> (accepts None, expected-form hint)
_VCS_SINK_STR_KEYS: dict[str, tuple[bool, str]] = {
    "repo_root": (False, "set a string path (required)"),
    "branch": (False, "set a string branch name (required)"),
    "owner": (False, "set a string owner (required)"),
    "remote": (True, "use a string remote name or omit it"),
    "layer": (True, "use a string layer name or omit it"),
    "push": (False, "use a string push spec, e.g. push: auto"),
}


def git_enabled() -> bool:
    """Return whether sinks write to git (``vcs`` is configured in ``.ghdag/``)."""
    return resolve_settings().git_sink


def _unknown_keys_error(
    unknown_paths: list[str],
    allowed: frozenset[str],
    where: str,
    filename: str,
    extra_hint: str = "",
) -> ConfigError:
    return ConfigError(
        f"{filename}: unknown key(s) in {where}: {', '.join(unknown_paths)}.",
        code="VCS_CONFIG_UNKNOWN_KEY",
        hint=f"Allowed: {', '.join(sorted(allowed))}{extra_hint}",
    )


def _invalid_sink(message: str, hint: str, path: str) -> ConfigError:
    return ConfigError(f"{path}: {message}", code="VCS_CONFIG_INVALID", hint=hint)


def _check_sink_shape(sink_name: Any, sink: dict[str, Any], path: str) -> None:
    """Raise ``ConfigError`` for the first missing required key or wrongly typed value."""
    for key in _VCS_SINK_REQUIRED:
        if key not in sink:
            where = f"sinks.{sink_name}.{key}"
            if key == "allow_prefixes":
                hint = f"{where}: use a list of strings, e.g. [notes/] (required)"
            else:
                hint = f"{where}: {_VCS_SINK_STR_KEYS[key][1]}"
            raise _invalid_sink(f"{where} is required", hint, path)
    for key, value in sink.items():
        where = f"sinks.{sink_name}.{key}"
        if key == "allow_prefixes":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise _invalid_sink(
                    f"{where} must be a list of strings",
                    f"{where}: use a list of strings, e.g. [notes/]",
                    path,
                )
        elif key in _VCS_SINK_STR_KEYS:
            nullable, expected = _VCS_SINK_STR_KEYS[key]
            if not (isinstance(value, str) or (nullable and value is None)):
                raise _invalid_sink(f"{where} must be a string", f"{where}: {expected}", path)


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
            hint="use a YAML mapping with a sinks key",
        )
    unknown = sorted(str(k) for k in data if k not in VCS_CONFIG_KEYS)
    if unknown:
        extra = (
            ". Write audit_path in .ghdag/config.yml instead."
            if "audit_path" in unknown
            else ""
        )
        raise _unknown_keys_error(unknown, VCS_CONFIG_KEYS, "top level", path, extra)
    if "sinks" not in data:
        return data
    sinks = data["sinks"]
    if not isinstance(sinks, dict):
        raise ConfigError(
            f"sinks must be a mapping in {path}",
            code="VCS_CONFIG_INVALID",
            hint=(
                "sinks: {<sink name>: {repo_root: <path>, branch: <branch>, "
                "owner: <owner>, allow_prefixes: [<prefix>/]}}, or remove the sinks key"
            ),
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
    for sink_name, sink in sinks.items():
        _check_sink_shape(sink_name, sink, path)
    return data


def get_sink(name: str) -> GitSink | NullSink:
    """Return the sink named ``name``.

    ``NullSink`` when ``.ghdag/`` has no ``vcs`` config;
    ``ConfigError`` when the config has no ``sinks.<name>`` entry.
    """
    settings = resolve_settings()
    audit_path = Path(settings.audit_path) if settings.audit_path else None
    config_path = settings.vcs_config
    if config_path is None:
        return NullSink(name, reason="no vcs in .ghdag/", audit_path=audit_path)

    data = _load_config(config_path)
    sinks = data.get("sinks") or {}
    if not isinstance(sinks, dict) or name not in sinks:
        raise ConfigError(
            f"sink {name!r} is not defined in {config_path}",
            code="VCS_CONFIG_INVALID",
            hint="add the sink name under sinks in .ghdag/vcs.yml",
        )
    try:
        return GitSink(**dict(sinks[name]), name=name, audit_path=audit_path)
    except TypeError as exc:
        raise ConfigError(
            f"invalid config for sink {name!r} in {config_path}: {exc}",
            code="VCS_CONFIG_INVALID",
            hint="set the required sink keys (repo_root, branch, owner, allow_prefixes) in .ghdag/vcs.yml",
        ) from exc
