"""Error shape, exit codes and command order of ``python -m ghdag.github_cli``."""
from __future__ import annotations

import json
import shutil

import pytest

from ghdag import github_cli
from ghdag.core.exceptions import GhdagError, GitHubApiError, GitHubCliError
from ghdag.forge.local import LocalForge


@pytest.fixture
def no_auth(tmp_path, monkeypatch):
    for k in ("GITHUB_TOKEN", "GH_TOKEN", "GHDAG_FORGE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path))
    return tmp_path


def _err(capsys) -> list[str]:
    return capsys.readouterr().err.splitlines()


def test_unknown_command_before_forge(no_auth, capsys):
    assert github_cli.cli_main(["nope"]) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("error[CLI_USAGE]: unknown command: nope")
    assert "GITHUB_TOKEN" not in err


@pytest.mark.parametrize("argv", [["issue", "nope"], ["issue"]])
def test_subcommand_errors_before_forge(no_auth, capsys, argv):
    assert github_cli.cli_main(argv) == 2
    lines = _err(capsys)
    assert lines[0].startswith("error[CLI_USAGE]:")
    assert lines[1].startswith("  hint: available subcommands: issue {")
    assert not any("GITHUB_TOKEN" in line for line in lines)


def test_missing_token_is_coded(no_auth, capsys):
    assert github_cli.cli_main(["issue", "view", "1"]) == 1
    first = _err(capsys)[0]
    assert first.startswith("error[GITHUB_AUTH]:")
    assert "GITHUB_TOKEN is not set" in first


def test_api_unsupported(local, capsys):
    assert github_cli.cli_main(["api", "repos/:owner/:repo/unknown-route"]) == 1
    lines = _err(capsys)
    assert lines[0].startswith("error[GITHUB_CLI_API_UNSUPPORTED]:")
    assert lines[1].startswith("  hint:")


def test_jq_missing(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(GitHubCliError) as ei:
        github_cli.apply_jq({"a": 1}, ".a | length")
    assert ei.value.code == "GITHUB_CLI_JQ_MISSING"
    assert ei.value.hint
    assert isinstance(ei.value, RuntimeError)
    assert isinstance(ei.value, GhdagError)


def test_repo_not_found(monkeypatch, capsys):
    class Stub:
        repo = "o/r"

        def repo_exists(self, _slug):
            return False

    monkeypatch.setattr(github_cli, "get_forge", lambda repo=None: Stub())
    assert github_cli.cli_main(["repo", "view", "o/r"]) == 1
    lines = _err(capsys)
    assert lines[0].startswith("error[GITHUB_CLI_REPO_NOT_FOUND]: repository o/r not found")
    assert lines[1].startswith("  hint:")


def _raising_stub(monkeypatch, exc):
    class Stub:
        repo = "o/r"

        def repo_exists(self, _slug):
            raise exc

    monkeypatch.setattr(github_cli, "get_forge", lambda repo=None: Stub())


@pytest.mark.parametrize("argv", [["repo", "view", "o/r"], ["api", "repos/o/r"]])
def test_repo_lookup_failure_is_not_reported_as_missing(monkeypatch, capsys, argv):
    _raising_stub(monkeypatch, GitHubApiError("boom", status_code=500))
    assert github_cli.cli_main(argv) == 1
    out = capsys.readouterr().err
    lines = out.splitlines()
    assert lines[0].startswith("error[GITHUB_API_ERROR]:")
    assert lines[1].startswith("  hint:")
    assert "not found" not in out


def test_repo_lookup_failure_keeps_existing_hint(monkeypatch, capsys):
    _raising_stub(monkeypatch, GitHubApiError("boom", status_code=500, hint="custom hint"))
    assert github_cli.cli_main(["repo", "view", "o/r"]) == 1
    assert _err(capsys)[1] == "  hint: custom hint"


def test_api_repo_root_not_found(monkeypatch, capsys):
    class Stub:
        repo = "o/r"

        def repo_exists(self, _slug):
            return False

    monkeypatch.setattr(github_cli, "get_forge", lambda repo=None: Stub())
    assert github_cli.cli_main(["api", "repos/o/r"]) == 1
    assert _err(capsys)[0] == "error[GITHUB_API_ERROR]: repository o/r not found"


def test_plain_value_error_is_wrapped(local, monkeypatch, capsys):
    def boom(_client, _args):
        raise ValueError("boom")

    monkeypatch.setitem(github_cli._COMMAND_HANDLERS["issue"], "view", boom)
    assert github_cli.cli_main(["issue", "view", "1"]) == 1
    assert _err(capsys)[0] == "error[GITHUB_CLI_ERROR]: boom"


def test_successful_stdout_unchanged(local, capsys):
    n = LocalForge(local).issue_create("t", "hello body")
    assert github_cli.cli_main(["issue", "view", str(n)]) == 0
    assert capsys.readouterr().out == "hello body\n"
    assert github_cli.cli_main(["issue", "view", str(n), "--json", "number,title"]) == 0
    expected = json.dumps(LocalForge(local).issue_get(n, ["number", "title"]), ensure_ascii=False) + "\n"
    assert capsys.readouterr().out == expected
