"""Default pipeline state directory: derived from --exec-jsonl for status and dag recover."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from ghdag.cli.main import main
from ghdag.config.env import resolve_pipeline_state_dir

WF = """name: wf
template_dir: templates
triggers:
  - label: "go"
    handler: h
handlers:
  h:
    steps:
      - id: s
        template: s
        engine: shell
"""


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _layout(tmp_path: Path, *, with_state: bool = True, generation: int | None = 1):
    root = tmp_path / "X"
    (root / "jobs").mkdir(parents=True)
    (root / "jobs" / "exec.jsonl").write_text("", encoding="utf-8")
    state = root / ".pipeline-state"
    if with_state:
        state.mkdir()
        if generation is not None:
            (state / "generations.json").write_text(
                json.dumps({"wf:h:7": generation}), encoding="utf-8"
            )
    other = tmp_path / "other"
    other.mkdir()
    wfdir = tmp_path / "workflows"
    (wfdir / "wf" / "templates").mkdir(parents=True)
    (wfdir / "wf" / "templates" / "s.md").write_text("true\n")
    (wfdir / "wf" / "workflow.yml").write_text(WF, encoding="utf-8")
    return root, other, wfdir, state


def _status_argv(root: Path, *extra: str) -> list[str]:
    return [
        "status", "--issue", "7", "--handler", "h", "--workflow", "wf",
        "--exec-jsonl", str(root / "jobs" / "exec.jsonl"), *extra,
    ]


def _recover_argv(root: Path, wfdir: Path) -> list[str]:
    return [
        "dag", "recover", "--issue", "7", "--handler", "h", "--dry-run",
        "--workflows-dir", str(wfdir),
        "--exec-jsonl", str(root / "jobs" / "exec.jsonl"),
    ]


def _run(capsys, argv):
    try:
        main(argv)
        code = 0
    except SystemExit as exc:
        code = exc.code or 0
    out = capsys.readouterr()
    return code, out.out, out.err


def test_resolve_explicit_wins(tmp_path):
    assert resolve_pipeline_state_dir("s", tmp_path / "jobs" / "exec.jsonl") == Path("s")


def test_resolve_jobs_parent(tmp_path):
    got = resolve_pipeline_state_dir(None, tmp_path / "jobs" / "exec.jsonl")
    assert got == tmp_path.resolve() / ".pipeline-state"


def test_resolve_non_jobs_parent(tmp_path):
    p = tmp_path / "queue" / "exec.jsonl"
    assert resolve_pipeline_state_dir(None, p) == Path(".") / ".pipeline-state"
    assert resolve_pipeline_state_dir(None, p, base_dir=tmp_path) == tmp_path / ".pipeline-state"


def test_status_reads_state_next_to_exec_jsonl(tmp_path, monkeypatch, capsys):
    root, other, _, _ = _layout(tmp_path)
    monkeypatch.chdir(other)
    code, out, err = _run(capsys, _status_argv(root))
    assert code == 0
    assert "generation: 1" in out
    assert "hint:" not in err


def test_recover_reads_state_next_to_exec_jsonl(tmp_path, monkeypatch, capsys):
    root, other, wfdir, _ = _layout(tmp_path)
    monkeypatch.chdir(other)
    code, out, err = _run(capsys, _recover_argv(root, wfdir))
    assert code == 0
    assert "generation: 1" in out
    assert "hint:" not in err


@pytest.mark.parametrize("command", ["status", "recover"])
def test_missing_dir_prints_hint_only(tmp_path, monkeypatch, capsys, command):
    root, other, wfdir, state = _layout(tmp_path, with_state=False)
    monkeypatch.chdir(other)

    def argv():
        return _status_argv(root) if command == "status" else _recover_argv(root, wfdir)

    code, out, err = _run(capsys, argv())
    hint_lines = [ln for ln in err.splitlines() if ln.startswith("hint:")]
    assert len(hint_lines) == 1
    assert str(state.resolve()) in hint_lines[0]
    assert "--pipeline-state-dir" in hint_lines[0]

    state.mkdir()
    code2, out2, err2 = _run(capsys, argv())
    assert "hint:" not in err2
    assert (code, out) == (code2, out2)


def test_status_running_alone_prints_no_hint(tmp_path, monkeypatch, capsys):
    root, other, _, _ = _layout(tmp_path, with_state=False)
    monkeypatch.chdir(other)
    code, _, err = _run(
        capsys, ["status", "--running", "--exec-jsonl", str(root / "jobs" / "exec.jsonl")]
    )
    assert code == 0
    assert "hint:" not in err
