"""`ghdag mcp --repo-root` failures surface as coded CLI errors."""

import json
import logging
import os

import pytest

from ghdag.cli.main import main


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _bad_root(kind, tmp_path):
    if kind == "missing":
        return tmp_path / "missing"
    path = tmp_path / "file.txt"
    path.write_text("x")
    return path


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_bad_repo_root_text(kind, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    before = os.getcwd()
    with pytest.raises(SystemExit) as exc_info:
        main(["mcp", "--repo-root", str(_bad_root(kind, tmp_path))])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.startswith("error[")]
    assert len(lines) == 1
    assert lines[0].startswith("error[MCP_REPO_ROOT_NOT_FOUND]:")
    assert "hint:" in err
    assert "Traceback" not in err
    assert os.getcwd() == before


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_bad_repo_root_json(kind, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    before = os.getcwd()
    with pytest.raises(SystemExit) as exc_info:
        main(["mcp", "--json", "--repo-root", str(_bad_root(kind, tmp_path))])
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    text = captured.err + captured.out
    assert "MCP_REPO_ROOT_NOT_FOUND" in text
    assert os.getcwd() == before
