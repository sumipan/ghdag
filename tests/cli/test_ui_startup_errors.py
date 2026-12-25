"""`ghdag ui` startup failures surface as coded CLI errors."""

import logging
import socket

import pytest

import ghdag.ui.server as server_mod
from ghdag.cli.main import main
from ghdag.core.exceptions import InputFileNotFoundError


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _error_line(err):
    lines = [ln for ln in err.splitlines() if ln.startswith("error[")]
    assert len(lines) == 1
    return lines[0]


def test_missing_repo_root(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        main(["ui", "--repo-root", str(tmp_path / "missing")])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert _error_line(err).startswith("error[UI_REPO_ROOT_NOT_FOUND]:")
    assert "hint:" in err
    assert "Traceback" not in err


def test_port_in_use(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        with pytest.raises(SystemExit) as exc_info:
            main(["ui", "--repo-root", str(tmp_path), "--port", str(port)])
    assert exc_info.value.code == 1
    out, err = capsys.readouterr()
    assert _error_line(err).startswith("error[UI_BIND_FAILED]:")
    assert "hint:" in err
    assert "Traceback" not in err
    assert out == ""


def test_missing_static_file(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "_STATIC_DIR", tmp_path)
    with pytest.raises(FileNotFoundError) as exc_info:
        server_mod._read_static("missing.html")
    assert isinstance(exc_info.value, InputFileNotFoundError)
    assert exc_info.value.code == "INPUT_FILE_NOT_FOUND"


def test_successful_startup_output(tmp_path, monkeypatch, capsys):
    def _interrupt(self, *a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(server_mod.HTTPServer, "serve_forever", _interrupt)
    monkeypatch.setattr(server_mod.HTTPServer, "shutdown", lambda self: None)
    server_mod.run_server(repo_root=tmp_path, host="127.0.0.1", port=0)
    out = capsys.readouterr().out
    assert out == f"ghdag ui: http://127.0.0.1:0  (repo: {tmp_path})\n\nShutting down.\n"
