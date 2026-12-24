import json
from datetime import datetime, timezone

import pytest

from ghdag.cli.main import main
from ghdag.config import env
from ghdag.core.exceptions import ConfigError
from ghdag.llm import registry as llm_registry


def test_reject_moved_env_names_exec_jsonl(monkeypatch):
    monkeypatch.setenv("GHDAG_EXEC_JSONL", "/tmp/exec.jsonl")
    with pytest.raises(ConfigError) as ei:
        env.reject_moved_env()
    assert ei.value.code == "ENV_MOVED"
    assert "GHDAG_EXEC_JSONL" in ei.value.message
    assert "--exec-jsonl" in ei.value.message


def test_exec_jsonl_helper_removed():
    assert "ghdag_exec_jsonl" not in env.__all__
    assert not hasattr(env, "ghdag_exec_jsonl")


def _write_running_marker(path, uuid: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).isoformat()
    path.write_text(
        json.dumps({"started_at": started, "engine": "claude", "pid": 1}),
        encoding="utf-8",
    )


def test_status_default_path(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GHDAG_EXEC_JSONL", raising=False)
    monkeypatch.chdir(tmp_path)
    _write_running_marker(tmp_path / "jobs" / "running" / "u1.json", "u1")
    main(["status", "--running", "--json"])
    payload = json.loads(capsys.readouterr().out)
    uuids = [t["uuid"] for t in payload]
    assert "u1" in uuids


def test_status_exec_jsonl_flag(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GHDAG_EXEC_JSONL", raising=False)
    monkeypatch.chdir(tmp_path)
    queue = tmp_path / "q"
    _write_running_marker(queue / "running" / "u2.json", "u2")
    main(
        [
            "status",
            "--running",
            "--json",
            "--exec-jsonl",
            str(queue / "exec.jsonl"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    uuids = [t["uuid"] for t in payload]
    assert "u2" in uuids


def test_status_stops_when_env_set(monkeypatch, capsys):
    monkeypatch.setenv("GHDAG_EXEC_JSONL", "/tmp/exec.jsonl")
    llm_registry._LOAD_COMPLETE = False
    with pytest.raises(SystemExit) as se:
        main(["status", "--running", "--json"])
    assert se.value.code == 3
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert "ENV_MOVED" in out
