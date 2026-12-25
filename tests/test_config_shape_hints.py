"""Eager sink shape checks in the vcs file and hints for models-file structure errors."""

from __future__ import annotations

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.llm._config import ConfigLoadError, load_engine_models
from ghdag.vcs.factory import get_sink
from ghdag.vcs.sink import GitSink

GOOD = "  a:\n    repo_root: /tmp/a\n    branch: main\n    owner: o\n    allow_prefixes: [notes/]\n"


def _write(tmp_path, monkeypatch, body: str) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".ghdag").mkdir()
    (tmp_path / ".ghdag" / "vcs.yml").write_text("sinks:\n" + GOOD + body, encoding="utf-8")


B_FULL = {
    "repo_root": "/tmp/b",
    "branch": "main",
    "owner": "o",
    "allow_prefixes": "[notes/]",
}


def _sink_b(**over) -> str:
    vals = {**B_FULL, **over}
    return "  b:\n" + "".join(f"    {k}: {v}\n" for k, v in vals.items() if v is not ...)


def test_missing_required_key_in_other_sink(tmp_path, monkeypatch) -> None:
    _write(tmp_path, monkeypatch, _sink_b(repo_root=...))
    with pytest.raises(ConfigError) as ei:
        get_sink("a")
    assert ei.value.code == "VCS_CONFIG_INVALID"
    assert "sinks.b.repo_root" in ei.value.hint


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("branch", "5"),
        ("owner", "[x]"),
        ("allow_prefixes", "x/"),
        ("allow_prefixes", "[1]"),
        ("remote", "1"),
        ("layer", "2"),
        ("push", "null"),
        ("branch", "true"),
    ],
)
def test_wrong_type_in_other_sink(tmp_path, monkeypatch, key, value) -> None:
    _write(tmp_path, monkeypatch, _sink_b(**{key: value}))
    with pytest.raises(ConfigError) as ei:
        get_sink("a")
    assert ei.value.code == "VCS_CONFIG_INVALID"
    assert f"sinks.b.{key}" in ei.value.hint


def test_unknown_key_wins_over_missing_key(tmp_path, monkeypatch) -> None:
    _write(tmp_path, monkeypatch, _sink_b(repo_root=...) + "    bogus: 1\n")
    with pytest.raises(ConfigError) as ei:
        get_sink("a")
    assert ei.value.code == "VCS_CONFIG_UNKNOWN_KEY"


def test_null_layer_and_remote_still_load(tmp_path, monkeypatch) -> None:
    _write(tmp_path, monkeypatch, _sink_b(layer="null", remote="null"))
    assert isinstance(get_sink("a"), GitSink)
    assert isinstance(get_sink("b"), GitSink)


@pytest.mark.parametrize(
    "text",
    [
        "- a\n",
        "other: 1\n",
        "engines: [a]\n",
        "engines: {claude: opus}\n",
        "engines: {claude: [1]}\n",
    ],
)
def test_models_structure_errors_have_hints(tmp_path, text) -> None:
    f = tmp_path / "models.yml"
    f.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigLoadError) as ei:
        load_engine_models(config_path=str(f))
    assert ei.value.code == "LLM_MODELS_CONFIG_INVALID"
    assert ei.value.hint
