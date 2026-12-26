"""``ghdag node drain / resume / status`` run through ``main``."""

from __future__ import annotations

import json

import pytest

from ghdag.cli.main import main

NODES_YAML = "nodes:\n  - {name: alpha, labels: {x: 1}, ssh: host, workdir: /w}\n"


@pytest.fixture
def env(tmp_path):
    nodes = tmp_path / "nodes.yml"
    nodes.write_text(NODES_YAML)
    return nodes, tmp_path / "state"


def _run(capsys, *argv) -> dict:
    main(["node", *argv])
    return json.loads(capsys.readouterr().out)


def test_drain_unknown_node_fails_and_writes_no_state(env, capsys):
    nodes, state = env
    with pytest.raises(SystemExit) as ei:
        main(["node", "drain", "ghost", "--nodes", str(nodes), "--state-dir", str(state)])
    assert ei.value.code == 1
    assert "error[NODE_UNKNOWN]" in capsys.readouterr().err
    assert not (state / "node-drain.json").exists()


def test_drain_status_resume_status_round_trip(env, capsys):
    nodes, state = env
    sd = ["--state-dir", str(state)]
    _run(capsys, "drain", "alpha", "--nodes", str(nodes), "--reason", "maintenance", *sd)

    listed = _run(capsys, "status", *sd)["nodes"]
    assert [(n["name"], n["state"], n["reason"]) for n in listed] == [
        ("alpha", "drained", "maintenance")
    ]

    _run(capsys, "resume", "alpha", *sd)
    assert _run(capsys, "status", *sd)["nodes"] == []


def test_resume_reports_whether_a_drain_was_released(env, capsys):
    nodes, state = env
    sd = ["--state-dir", str(state)]
    _run(capsys, "drain", "alpha", "--nodes", str(nodes), *sd)
    assert _run(capsys, "resume", "alpha", *sd)["released"] is True
    assert _run(capsys, "resume", "alpha", *sd)["released"] is False
