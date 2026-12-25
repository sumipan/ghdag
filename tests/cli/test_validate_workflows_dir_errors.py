"""`ghdag validate` rejects paths that are not directories."""

import json
import logging

import pytest

from ghdag.cli.main import main


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _workflow_file(tmp_path):
    file = tmp_path / "wf" / "workflow.yml"
    file.parent.mkdir()
    file.write_text("name: wf\n")
    return file


def test_file_path_reports_not_a_directory(tmp_path, capsys):
    file = _workflow_file(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        main(["validate", str(file)])
    assert exc_info.value.code == 2
    out, err = capsys.readouterr()
    lines = err.splitlines()
    assert any(
        ln.startswith("error[WORKFLOWS_DIR_NOT_A_DIRECTORY]") and str(file.resolve()) in ln
        for ln in lines
    )
    assert any("hint:" in ln and "directory" in ln for ln in lines)
    assert "validated" not in out


def test_file_path_json(tmp_path, capsys):
    file = _workflow_file(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        main(["validate", str(file), "--json"])
    assert exc_info.value.code == 2
    data = json.loads(capsys.readouterr().out)
    assert list(data) == ["error"]
    assert data["error"]["code"] == "WORKFLOWS_DIR_NOT_A_DIRECTORY"


def test_missing_path_still_not_found(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["validate", str(tmp_path / "missing")])
    assert exc_info.value.code == 2
    assert "error[WORKFLOWS_DIR_NOT_FOUND]" in capsys.readouterr().err


def test_valid_directory_unchanged(tmp_path, capsys):
    main(["validate", str(tmp_path)])
    assert capsys.readouterr().out == "validated 0 file(s), 0 error(s)\n"
