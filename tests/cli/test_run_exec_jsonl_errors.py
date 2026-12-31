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


def _marker_task(tmp_path, extra=b""):
    marker = tmp_path / "marker"
    path = tmp_path / "jobs" / "exec.jsonl"
    path.parent.mkdir()
    line = f'{{"uuid":"t1","command":"touch {marker}","depends":[]}}\n'
    path.write_bytes(line.encode() + extra)
    return path, marker


def _run_case(tmp_path, capsys, argv_extra, extra=b""):
    path, marker = _marker_task(tmp_path, extra)
    with pytest.raises(SystemExit) as exc_info:
        main(["run", str(path), *argv_extra])
    out = capsys.readouterr()
    assert not marker.exists()
    assert "Traceback" not in out.out + out.err
    return exc_info.value.code, out


@pytest.mark.parametrize(
    "argv_extra",
    [
        ["--max-concurrency", "0"],
        ["--max-concurrency", "-1"],
        ["--interval-sec", "-1"],
        ["--interval-sec", "nan"],
        ["--interval-sec", "0.009"],
        ["--interval-sec", "inf"],
        ["--task-timeout", "nan"],
        ["--task-timeout", "0"],
        ["--task-timeout", "inf"],
    ],
)
@pytest.mark.parametrize("as_json", [False, True])
def test_range_errors(tmp_path, capsys, argv_extra, as_json):
    import json

    argv = argv_extra + (["--json"] if as_json else [])
    code, out = _run_case(tmp_path, capsys, argv)
    assert code == 2
    if as_json:
        err = json.loads(out.out)["error"]
        assert err["code"] == "DAG_CONFIG_INVALID"
        assert err["hint"]
    else:
        lines = out.err.splitlines()
        line = next(ln for ln in lines if ln.startswith("error[DAG_CONFIG_INVALID]:"))
        assert argv_extra[0] in line and argv_extra[1] in line
        assert any(ln.strip().startswith("hint:") for ln in lines)


@pytest.mark.parametrize(
    "argv_extra",
    [
        ["--max-concurrency", "abc"],
        ["--max-concurrency", "1.5"],
        ["--max-concurrency", "nan"],
        ["--interval-sec", "abc"],
    ],
)
def test_non_numeric_text_stays_cli_usage(tmp_path, capsys, argv_extra):
    code, out = _run_case(tmp_path, capsys, argv_extra)
    assert code == 2
    assert any(line.startswith("error[CLI_USAGE]:") for line in out.err.splitlines())


@pytest.mark.parametrize(
    "option,field,bad",
    [
        ("--max-concurrency", "max_concurrency", "0"),
        ("--interval-sec", "poll_interval", "-1"),
        ("--task-timeout", "task_timeout", "0"),
    ],
)
def test_code_matches_dag_config(tmp_path, capsys, option, field, bad):
    from ghdag.core.exceptions import ConfigError
    from ghdag.dag import DagConfig

    with pytest.raises(ConfigError) as ei:
        DagConfig(exec_jsonl_path=tmp_path / "e.jsonl", **{field: float(bad) if field != "max_concurrency" else int(bad)})
    _, out = _run_case(tmp_path, capsys, [option, bad])
    assert f"error[{ei.value.code}]:" in out.err


@pytest.mark.parametrize("as_json", [False, True])
def test_non_utf8(tmp_path, capsys, as_json):
    import json

    code, out = _run_case(tmp_path, capsys, ["--json"] if as_json else [], b"\xff\n")
    assert code == 1
    if as_json:
        err = json.loads(out.out)["error"]
        assert err["code"] == "EXEC_JSONL_UNREADABLE"
        assert err["hint"]
    else:
        assert out.err.startswith("error[EXEC_JSONL_UNREADABLE]:")
        assert "exec.jsonl" in out.err
        hint = next(ln for ln in out.err.splitlines() if ln.strip().startswith("hint:"))
        assert "UTF-8" in hint


def test_run_option_bounds_and_defaults():
    from ghdag.cli.main import _build_parser

    parser = _build_parser()
    args = parser.parse_args(["run", "x"])
    assert args.max_concurrency is None
    assert args.interval == 1.0
    assert args.task_timeout is None
    args = parser.parse_args(
        ["run", "x", "--max-concurrency", "1", "--interval-sec", "0.01",
         "--task-timeout", "0.01"]
    )
    assert (args.max_concurrency, args.interval, args.task_timeout) == (1, 0.01, 0.01)
