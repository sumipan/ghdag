"""Tests for ghdag.vcs.factory — get_sink configuration errors."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ghdag.core.exceptions import ConfigError
from ghdag.vcs import LocalGitSink, get_sink


def _write_config(tmp_path: Path, payload: object) -> Path:
    config = tmp_path / "vcs.yaml"
    config.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return config


def test_unknown_sink_name_is_vcs_config_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/ghdag#9153 AC6."""
    LocalGitSink.create(tmp_path, owner="host", allow_prefixes=["journal/"])
    config = _write_config(
        tmp_path,
        {
            "sinks": {
                "notes": {
                    "repo_root": str(tmp_path / "work"),
                    "branch": "main",
                    "owner": "host",
                    "allow_prefixes": ["journal/"],
                    "push": "immediate",
                }
            }
        },
    )
    monkeypatch.setenv("ENABLE_GIT", "1")
    monkeypatch.setenv("GHDAG_VCS_CONFIG", str(config))
    with pytest.raises(ConfigError) as exc_info:
        get_sink("missing")
    assert exc_info.value.code == "VCS_CONFIG_INVALID"
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.hint


def test_invalid_push_policy_is_vcs_config_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/ghdag#9153 AC6."""
    LocalGitSink.create(tmp_path, owner="host", allow_prefixes=["journal/"])
    work = tmp_path / "notes-work"
    work.mkdir(parents=True, exist_ok=True)
    config = _write_config(
        tmp_path,
        {
            "sinks": {
                "notes": {
                    "repo_root": str(work),
                    "branch": "main",
                    "owner": "host",
                    "allow_prefixes": ["journal/"],
                    "push": "bogus",
                }
            }
        },
    )
    monkeypatch.setenv("ENABLE_GIT", "1")
    monkeypatch.setenv("GHDAG_VCS_CONFIG", str(config))
    with pytest.raises(ConfigError) as exc_info:
        get_sink("notes")
    assert exc_info.value.code == "VCS_CONFIG_INVALID"
    assert exc_info.value.hint


def test_non_mapping_vcs_config_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs sumipan/ghdag#9153 AC6."""
    config = _write_config(tmp_path, ["not", "a", "mapping"])
    monkeypatch.setenv("ENABLE_GIT", "1")
    monkeypatch.setenv("GHDAG_VCS_CONFIG", str(config))
    with pytest.raises(ConfigError) as exc_info:
        get_sink("notes")
    assert exc_info.value.code == "VCS_CONFIG_INVALID"
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.hint
