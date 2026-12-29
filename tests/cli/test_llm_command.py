"""One-shot ``ghdag llm`` through ``main`` with a fake engine CLI alone on ``PATH``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ghdag.cli.main import main
from ghdag.llm import ENGINE_SPECS

FIXTURES = Path(__file__).parent.parent / "fixtures" / "cli_output"
SPEC = next(s for s in ENGINE_SPECS.values() if (FIXTURES / s.name / "success.txt").is_file())
KEYS = {
    "body", "ok", "returncode", "failure_class",
    "engine_used", "model_used", "attempts", "session_id",
}


def _stdout_fixture() -> str:
    text = (FIXTURES / SPEC.name / "success.txt").read_text()
    out = text.split("--- stdout ---\n", 1)[1]
    return out.split("\n--- stderr ---", 1)[0] + "\n"


@pytest.fixture
def bin_dir(tmp_path, monkeypatch):
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", str(path))
    monkeypatch.chdir(tmp_path)
    return path


def _install(bin_dir: Path, body: str) -> None:
    cli = bin_dir / SPEC.cli
    cli.write_text("#!/bin/sh\n/bin/cat > /dev/null\n" + body + "\n")
    cli.chmod(0o755)


def _install_success(bin_dir: Path) -> None:
    out = bin_dir.parent / "out.txt"
    out.write_text(_stdout_fixture())
    _install(bin_dir, f"/bin/cat '{out}'")


def _install_failure(bin_dir: Path) -> None:
    _install(bin_dir, "echo boom >&2\nexit 3")


def _run(tmp_path, *extra) -> int:
    argv = ["llm", "hello", "--engine", SPEC.name, "--audit-path", str(tmp_path / "audit.jsonl")]
    with pytest.raises(SystemExit) as ei:
        main([*argv, *extra])
    return ei.value.code


def test_json_envelope_has_exactly_the_documented_keys(bin_dir, tmp_path, capsys):
    _install_success(bin_dir)
    assert _run(tmp_path, "--json") == 0
    envelope = json.loads(capsys.readouterr().out)
    assert set(envelope) == KEYS
    assert envelope["ok"] is True


def test_engine_exit_code_becomes_command_exit_code(bin_dir, tmp_path):
    _install_success(bin_dir)
    assert _run(tmp_path) == 0
    _install_failure(bin_dir)
    assert _run(tmp_path) == 3


def test_audit_written_on_success_and_not_on_failure(bin_dir, tmp_path):
    audit = tmp_path / "audit.jsonl"
    _install_failure(bin_dir)
    _run(tmp_path)
    assert not audit.exists() or audit.read_text() == ""

    _install_success(bin_dir)
    _run(tmp_path)
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    assert records
    assert any(SPEC.name in json.dumps(r) for r in records)


@pytest.mark.parametrize(
    ("argv", "key"),
    [(["--list-engines"], "engines"), (["--list-models", "--engine", SPEC.name], "models")],
)
def test_list_json_output(argv, key, capsys):
    main(["llm", *argv, "--json"])
    data = json.loads(capsys.readouterr().out)
    assert isinstance(data[key], list)


def test_llm_call_line_carries_result_event_count(bin_dir, tmp_path):
    claude = ENGINE_SPECS["claude"]
    out = tmp_path / "two.out"
    out.write_text(
        '{"type":"result","subtype":"success","result":"one","session_id":"s"}\n'
        '{"type":"result","subtype":"success","result":"two","session_id":"s"}\n'
    )
    cli = bin_dir / claude.cli
    cli.write_text(f"#!/bin/sh\n/bin/cat > /dev/null\n/bin/cat '{out}'\n")
    cli.chmod(0o755)
    audit = tmp_path / "audit.jsonl"
    with pytest.raises(SystemExit) as ei:
        main(["llm", "hello", "--engine", "claude", "--audit-path", str(audit)])
    assert ei.value.code == 0
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    calls = [r for r in records if "llm_call" in json.dumps(r)]
    assert any(r.get("result_event_count") == 2 for r in calls)
