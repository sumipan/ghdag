"""Tests for ghdag.config.env — environment variable accessors (issue #3039)."""

from __future__ import annotations

import pytest

from ghdag.config import env
from ghdag.core.exceptions import ConfigError


def test_github_token_prefers_github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    monkeypatch.setenv("GH_TOKEN", "legacy")
    assert env.github_token() == "gh-token"


def test_github_token_falls_back_to_gh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "legacy")
    assert env.github_token() == "legacy"


def test_github_token_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert env.github_token() is None


_ENV_ACCESSOR_CASES: list[tuple[str, str, object, object]] = [
  # name, env var, env value (None=unset), expected or exception type
    ("ghdag_forge", "GHDAG_FORGE", None, None),
    ("ghdag_forge", "GHDAG_FORGE", " GitHub ", " GitHub "),
    ("ghdag_forge_root", "GHDAG_FORGE_ROOT", None, None),
    ("ghdag_forge_root", "GHDAG_FORGE_ROOT", "/data", "/data"),
    ("ghdag_exec_jsonl", "GHDAG_EXEC_JSONL", None, None),
    ("ghdag_exec_jsonl", "GHDAG_EXEC_JSONL", "jobs/exec.jsonl", "jobs/exec.jsonl"),
    ("ghdag_quota_view", "GHDAG_QUOTA_VIEW", None, None),
    ("ghdag_quota_view", "GHDAG_QUOTA_VIEW", "", None),
    ("ghdag_quota_view", "GHDAG_QUOTA_VIEW", "/q/view.json", "/q/view.json"),
    ("ghdag_task_records", "GHDAG_TASK_RECORDS", None, None),
    ("ghdag_task_records", "GHDAG_TASK_RECORDS", "", None),
    ("ghdag_task_records", "GHDAG_TASK_RECORDS", "/tmp/r.jsonl", "/tmp/r.jsonl"),
]


@pytest.mark.parametrize(
    ("accessor", "var_name", "var_value", "expected"),
    _ENV_ACCESSOR_CASES,
    ids=[c[0] + "_" + str(c[2]) for c in _ENV_ACCESSOR_CASES],
)
def test_central_env_accessors(
    monkeypatch: pytest.MonkeyPatch,
    accessor: str,
    var_name: str,
    var_value: object,
    expected: object,
) -> None:
    """Refs sumipan/ghdag#7545 — six ghdag-owned env vars via config.env."""
    monkeypatch.delenv(var_name, raising=False)
    if var_value is not None:
        monkeypatch.setenv(var_name, str(var_value))
    fn = getattr(env, accessor)
    if isinstance(expected, type) and issubclass(expected, BaseException):
        with pytest.raises(expected):
            fn()
        return
    assert fn() == expected


@pytest.fixture
def _no_moved_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in env.MOVED_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.usefixtures("_no_moved_env")
def test_reject_moved_env_lists_every_set_name_with_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-2: empty values still count; one error names both variables and destinations.

    Refs #9968.
    """
    monkeypatch.setenv("GHDAG_STATE_DIR", "")
    monkeypatch.setenv("GHDAG_RUN_RECORDER", "")

    with pytest.raises(ConfigError) as exc_info:
        env.reject_moved_env()

    err = exc_info.value
    assert err.code == "ENV_MOVED"
    message = str(err)
    assert "GHDAG_STATE_DIR" in message
    assert "--state-dir" in message
    assert "GHDAG_RUN_RECORDER" in message
    assert "--no-recorder" in message


@pytest.mark.usefixtures("_no_moved_env")
def test_reject_moved_env_passes_when_none_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs #9968 — ENABLE_GIT is not a moved name and does not trigger the error."""
    monkeypatch.setenv("ENABLE_GIT", "1")
    env.reject_moved_env()
