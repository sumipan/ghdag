"""--pipeline-state-dir selects the pipeline state; --state-dir stays the queue directory."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pytest

from ghdag.cli.main import _build_parser, main

PIPELINE_COMMANDS = [
    ("watch",),
    ("trigger",),
    ("status",),
    ("dag", "recover"),
    ("mcp",),
]
QUEUE_COMMANDS = [
    ("dag", "cancel"),
    ("quota", "report"),
    ("quota", "clear"),
    ("quota", "drain"),
    ("quota", "resume"),
    ("quota", "status"),
    ("quota", "probe"),
    ("node", "drain"),
    ("node", "resume"),
    ("node", "status"),
    ("audit-query",),
]


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _leaf(path: tuple[str, ...]) -> argparse.ArgumentParser:
    parser = _build_parser()
    for name in path:
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        parser = sub.choices[name]
    return parser


def _options(parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    return {s: a for a in parser._actions for s in a.option_strings}


@pytest.mark.parametrize("path", PIPELINE_COMMANDS)
def test_pipeline_commands_use_pipeline_state_dir(path):
    opts = _options(_leaf(path))
    assert opts["--pipeline-state-dir"].dest == "pipeline_state_dir"
    assert "--state-dir" not in opts


@pytest.mark.parametrize("path", QUEUE_COMMANDS)
def test_queue_commands_keep_state_dir(path):
    assert "--state-dir" in _options(_leaf(path))


def _valid_argv(path: tuple[str, ...], root: Path) -> list[str]:
    exec_jsonl = str(root / "jobs" / "exec.jsonl")
    return {
        ("watch",): ["watch", str(root / "wf"), "--exec-jsonl", exec_jsonl],
        ("trigger",): ["trigger", "1", "--handler", "h", "--exec-jsonl", exec_jsonl],
        ("status",): ["status", "--running", "--exec-jsonl", exec_jsonl],
        ("dag", "recover"): ["dag", "recover", "--issue", "1", "--handler", "h", "--exec-jsonl", exec_jsonl],
        ("mcp",): ["mcp", "--repo-root", str(root)],
    }[path]


@pytest.mark.parametrize("path", PIPELINE_COMMANDS)
@pytest.mark.parametrize("joined", [False, True])
def test_old_flag_is_rejected_with_hint(path, joined, tmp_path, capsys):
    flag = [f"--state-dir={tmp_path}"] if joined else ["--state-dir", str(tmp_path)]
    with pytest.raises(SystemExit) as exc_info:
        main(_valid_argv(path, tmp_path) + flag)
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "error[CLI_USAGE]" in err
    hint = [line for line in err.splitlines() if "hint:" in line]
    assert hint and "--pipeline-state-dir" in hint[0]


@pytest.mark.parametrize("path", PIPELINE_COMMANDS)
def test_old_flag_is_rejected_as_json(path, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(_valid_argv(path, tmp_path) + ["--state-dir", str(tmp_path), "--json"])
    assert exc_info.value.code == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CLI_USAGE"
    assert "--pipeline-state-dir" in error["hint"]


def test_other_unrecognized_option_keeps_generic_hint(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["status", "--running", "--no-such-flag"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "run 'ghdag status --help' for usage" in err
    assert "--pipeline-state-dir" not in err


def _status_argv(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "status", "--issue", "1", "--handler", "h", "--workflow", "w",
        "--exec-jsonl", str(tmp_path / "jobs" / "exec.jsonl"), *extra,
    ]


class _Stop(Exception):
    pass


def test_status_passes_pipeline_state_dir(tmp_path, monkeypatch):
    seen = {}

    def fake(*args, **kwargs):
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr("ghdag.status.issue_status", fake)
    with pytest.raises(_Stop):
        main(_status_argv(tmp_path, "--pipeline-state-dir", str(tmp_path / "state")))
    assert seen["state_dir"] == (tmp_path / "state").resolve()


def test_status_default_state_dir(tmp_path, monkeypatch):
    seen = {}

    def fake(*args, **kwargs):
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr("ghdag.status.issue_status", fake)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(_Stop):
        main(_status_argv(tmp_path))
    assert seen["state_dir"] == (tmp_path / ".pipeline-state").resolve()


@pytest.mark.parametrize(("given", "expected"), [
    (True, "state"),
    (False, "DEFAULT"),
])
def test_recover_state_dir(tmp_path, monkeypatch, given, expected):
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr("ghdag.cli.commands.recover._load_workflow_for_cli", lambda *a, **k: (type("W", (), {"name": "w"})(), "h"))
    monkeypatch.setattr("ghdag.cli.commands.recover.plan_recover", fake)
    argv = ["dag", "recover", "--issue", "1", "--handler", "h", "--exec-jsonl", str(tmp_path / "jobs" / "exec.jsonl")]
    if given:
        argv += ["--pipeline-state-dir", str(tmp_path / "state")]
    with pytest.raises(_Stop):
        main(argv)
    assert seen["state_dir"] == (str(tmp_path / "state") if given else str((tmp_path / ".pipeline-state").resolve()))


@pytest.mark.parametrize(("exec_rel", "flag", "expected"), [
    ("jobs/exec.jsonl", None, ".pipeline-state"),
    ("queue/exec.jsonl", None, ".pipeline-state"),
    ("jobs/exec.jsonl", "state", "state"),
])
def test_mcp_state_dir(tmp_path, monkeypatch, exec_rel, flag, expected):
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr("ghdag.cli.commands.mcp.TaskQueue", fake)
    monkeypatch.chdir(tmp_path)
    argv = ["mcp", "--repo-root", str(tmp_path), "--exec-jsonl", exec_rel]
    if flag:
        argv += ["--pipeline-state-dir", str(tmp_path / flag)]
    with pytest.raises(_Stop):
        main(argv)
    assert seen["state_dir"] == str((tmp_path / expected).resolve())
