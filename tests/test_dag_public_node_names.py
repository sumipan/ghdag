"""Tests for public node-management exports on ghdag.dag."""

from __future__ import annotations

import ast
from pathlib import Path

import ghdag.dag
from ghdag.dag import (
    NodeState,
    audit_node_drain_resumed,
    audit_node_drain_started,
    load_nodes,
)


def test_dag_exports_node_names() -> None:
    expected = {
        "NodeState": NodeState,
        "audit_node_drain_resumed": audit_node_drain_resumed,
        "audit_node_drain_started": audit_node_drain_started,
        "load_nodes": load_nodes,
    }
    for name, obj in expected.items():
        assert name in ghdag.dag.__all__
        assert getattr(ghdag.dag, name) is obj


def test_cli_node_command_has_no_private_dag_imports() -> None:
    node_py = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "ghdag"
        / "cli"
        / "commands"
        / "node.py"
    )
    tree = ast.parse(node_py.read_text(encoding="utf-8"), filename=str(node_py))
    private_imports = [
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module is not None
        and node.module.startswith("ghdag.dag._")
    ]
    assert private_imports == []
