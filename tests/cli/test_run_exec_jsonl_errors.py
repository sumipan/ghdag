"""`ghdag run` reports bad exec.jsonl paths as coded CLI errors."""

import logging

import pytest

from ghdag.cli.commands import run as run_module
from ghdag.cli.main import main


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def test_directory_path(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(tmp_path)])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert any(line.startswith("error[EXEC_JSONL_NOT_A_FILE]") for line in err.splitlines())
    assert "hint:" in err
    assert "Traceback" not in err


def test_unopenable_file(tmp_path, capsys, monkeypatch):
    path = tmp_path / "exec.jsonl"
    path.write_text("")

    def fake_open(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(run_module, "open", fake_open, raising=False)
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(path)])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith("error[EXEC_JSONL_UNREADABLE]")
    assert "hint:" in err
    assert "Traceback" not in err


def test_missing_file(tmp_path, capsys):
    path = tmp_path / "missing.jsonl"
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(path)])
    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert f"error[EXEC_JSONL_NOT_FOUND]: file not found: {path}" in err
    assert "hint: create the file" in err


def test_valid_file_reaches_engine(tmp_path, monkeypatch):
    from ghdag.dag.engine import DagEngine

    path = tmp_path / "exec.jsonl"
    path.write_text("")
    calls = []
    monkeypatch.setattr(DagEngine, "run", lambda self, *a, **k: calls.append(1))
    main(["run", str(path), "--no-recorder"])
    assert len(calls) == 1
