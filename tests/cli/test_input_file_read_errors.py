"""metrics, audit-query and status report unreadable input files as coded errors."""

import json

import pytest

from ghdag.cli.commands import metrics as metrics_module
from ghdag.cli.main import main


def _status_args(path, *extra):
    return [
        "status", "--issue", "1", "--handler", "h", "--workflow", "w",
        "--exec-jsonl", str(path), *extra,
    ]  # fmt: skip


def test_metrics_not_utf8(tmp_path, capsys):
    (tmp_path / "metrics.jsonl").write_bytes(b"\xff\xfe\n")
    main(["metrics", str(tmp_path)])
    err = capsys.readouterr().err
    assert "metrics.jsonl" in err
    assert "skipped 1 unreadable" in err
    assert "line 1" in err
    assert "Traceback" not in err


def test_metrics_unreadable_file(tmp_path, capsys):
    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can read any file")
    path = tmp_path / "metrics.jsonl"
    path.write_text('{"uuid": "a", "timestamp": "2026-01-01T00:00:00"}\n')
    path.chmod(0)
    try:
        with pytest.raises(SystemExit) as exc_info:
            main(["metrics", str(tmp_path)])
    finally:
        path.chmod(0o644)
    assert exc_info.value.code != 0
    err = capsys.readouterr().err
    assert err.startswith("error[INPUT_FILE_UNREADABLE]:")


def test_audit_query_directory(tmp_path, capsys):
    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(SystemExit) as exc_info:
        main(["audit-query", "--burst-detect", "--audit-path", str(directory)])
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert captured.err.startswith("error[INPUT_FILE_UNREADABLE]:")
    assert str(directory) in captured.err
    assert "hint:" in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""


def test_status_directory(tmp_path, capsys):
    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(SystemExit) as exc_info:
        main(_status_args(directory))
    assert exc_info.value.code != 0
    err = capsys.readouterr().err
    assert err.startswith("error[INPUT_FILE_UNREADABLE]:")
    assert "hint:" in err
    assert "Traceback" not in err


def test_status_directory_json(tmp_path, capsys):
    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(SystemExit) as exc_info:
        main(_status_args(directory, "--json"))
    assert exc_info.value.code != 0
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "INPUT_FILE_UNREADABLE"
    assert error["hint"]


def test_value_error_is_not_converted(tmp_path, monkeypatch):
    (tmp_path / "metrics.jsonl").write_text("")

    def boom(*args, **kwargs):
        raise ValueError("bug")

    monkeypatch.setattr(metrics_module, "summarize", boom)
    with pytest.raises(ValueError):
        main(["metrics", str(tmp_path)])
