"""ghdag node CLI."""

from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path

import pytest

from ghdag.cli.commands.node import cmd_node_drain, cmd_node_resume, cmd_node_status
from ghdag.core.exceptions import GhdagError


def _nodes_file(tmp_path: Path) -> Path:
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {impl: 1}\n"
        "    ssh: build-1\n"
        "    workdir: /srv/w\n",
        encoding="utf-8",
    )
    return path


def test_node_drain_status_resume_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refs #9392 AC3."""
    state_dir = tmp_path / "state"
    nodes = _nodes_file(tmp_path)
    cmd_node_drain(
        Namespace(
            name="build-1",
            nodes=str(nodes),
            reason="maint",
            state_dir=str(state_dir),
        )
    )
    capsys.readouterr()
    cmd_node_status(Namespace(state_dir=str(state_dir)))
    out = json.loads(capsys.readouterr().out)
    assert len(out["nodes"]) == 1
    entry = out["nodes"][0]
    assert entry["name"] == "build-1"
    assert entry["state"] == "drained"
    assert entry["reason"] == "maint"
    assert entry["at"]

    capsys.readouterr()
    cmd_node_resume(Namespace(name="build-1", state_dir=str(state_dir)))
    released = json.loads(capsys.readouterr().out)
    assert released["released"] is True

    capsys.readouterr()
    cmd_node_status(Namespace(state_dir=str(state_dir)))
    empty = json.loads(capsys.readouterr().out)
    assert empty["nodes"] == []


def test_node_drain_unknown_name_fails(tmp_path: Path) -> None:
    """Refs #9392 AC4."""
    state_dir = tmp_path / "state"
    nodes = _nodes_file(tmp_path)
    with pytest.raises(GhdagError) as exc_info:
        cmd_node_drain(
            Namespace(
                name="missing",
                nodes=str(nodes),
                reason=None,
                state_dir=str(state_dir),
            )
        )
    assert exc_info.value.code == "NODE_UNKNOWN"
    assert not (state_dir / "node-drain.json").exists()
