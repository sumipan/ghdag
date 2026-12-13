"""Tests for remote node configuration loading and selection."""

from __future__ import annotations

from pathlib import Path

import pytest

from ghdag.core.exceptions import GhdagError
from ghdag.dag._nodes import NodesFile, NodeSpec, load_nodes, pick_node


def test_load_nodes_reads_valid_file(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#7651 — valid nodes file returns NodeSpec list in file order."""
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {linux: 1, shell: 1}\n"
        "    ssh: build-1\n"
        "    workdir: /srv/a\n"
        "    max_parallel: 1\n"
        "  - name: build-2\n"
        "    labels: {mac: 2}\n"
        "    ssh: build-2\n"
        "    workdir: /srv/b\n"
        "    max_parallel: 2\n",
        encoding="utf-8",
    )
    specs = load_nodes(path)
    assert len(specs) == 2
    assert specs[0] == NodeSpec(
        name="build-1",
        labels=("linux", "shell"),
        ssh="build-1",
        workdir="/srv/a",
        label_limits=(("linux", 1), ("shell", 1)),
        max_parallel=1,
    )
    assert specs[1].name == "build-2"
    assert specs[1].max_parallel == 2


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        (
            "nodes:\n"
            "  - {name: a, labels: {x: 1}, ssh: h, workdir: /w}\n"
            "  - {name: a, labels: {y: 1}, ssh: h2, workdir: /w2}\n",
            "duplicate",
        ),
        (
            "nodes:\n  - {name: a, labels: {}, ssh: h, workdir: /w}\n",
            "labels",
        ),
        (
            "nodes:\n  - {name: a, labels: {x: 1}, ssh: h, workdir: /w, max_parallel: 0}\n",
            "max_parallel",
        ),
    ],
)
def test_load_nodes_rejects_invalid(tmp_path: Path, body: str, needle: str) -> None:
    """Refs sumipan/ghdag#7651 — invalid nodes YAML raises GhdagError exit_code 1."""
    path = tmp_path / "bad.yml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(GhdagError) as exc_info:
        load_nodes(path)
    assert exc_info.value.exit_code == 1
    assert needle in exc_info.value.message.lower()


@pytest.mark.parametrize(
    "labels_yaml",
    [
        "[x]",
        "[]",
        "x",
        "null",
    ],
)
def test_load_nodes_rejects_labels_that_are_not_a_mapping(
    tmp_path: Path, labels_yaml: str
) -> None:
    """Refs #9419 AC1."""
    path = tmp_path / "bad.yml"
    path.write_text(
        "nodes:\n"
        f"  - {{name: a, labels: {labels_yaml}, ssh: h, workdir: /w}}\n",
        encoding="utf-8",
    )
    with pytest.raises(GhdagError) as exc_info:
        load_nodes(path)
    assert exc_info.value.code == "NODES_FILE_INVALID"
    assert "write 'labels: {a: 1}', not 'labels: [a]'" in exc_info.value.message


def test_pick_node_first_free_wait_missing() -> None:
    """Refs sumipan/ghdag#7651 — pick_node returns free node, wait, or missing."""
    nodes = [
        NodeSpec(
            "a",
            ("linux",),
            "h1",
            "/w",
            (("linux", 1),),
            max_parallel=1,
        ),
        NodeSpec(
            "b",
            ("linux", "shell"),
            "h2",
            "/w",
            (("linux", 1), ("shell", 1)),
            max_parallel=2,
        ),
    ]
    assert pick_node(nodes, "linux", {"a": {"linux": 0}}) is nodes[0]
    assert pick_node(nodes, "linux", {"a": {"linux": 1}}) is nodes[1]
    assert pick_node(nodes, "linux", {"a": {"linux": 1}, "b": {"linux": 2}}) == "wait"
    assert pick_node(nodes, "gpu", {}) == "missing"


def test_pick_node_label_limit_full_skips_to_other_label() -> None:
    """Refs #9390 AC1."""
    nodes = [
        NodeSpec(
            "a",
            ("impl", "research"),
            "h",
            "/w",
            (("impl", 1), ("research", 2)),
            max_parallel=3,
        ),
        NodeSpec("b", ("impl",), "h2", "/w", (("impl", 1),), max_parallel=1),
    ]
    busy = {"a": {"impl": 1}}
    assert pick_node(nodes, "impl", busy) is nodes[1]
    assert pick_node(nodes, "research", busy) is nodes[0]


def test_pick_node_zero_limit_is_not_candidate() -> None:
    """Refs #9390 AC3."""
    nodes = [
        NodeSpec(
            "zero",
            ("research",),
            "h0",
            "/w",
            (("impl", 0), ("research", 1)),
        ),
        NodeSpec(
            "one",
            ("impl",),
            "h1",
            "/w",
            (("impl", 1),),
        ),
    ]
    assert pick_node(nodes, "impl", {}) is nodes[1]
    assert pick_node(nodes, "impl", {"one": {"impl": 1}}) == "wait"
    only_zero = [nodes[0]]
    assert pick_node(only_zero, "impl", {}) == "missing"


def test_load_nodes_label_limits_default_max_parallel_is_sum(tmp_path: Path) -> None:
    """Refs #9390 AC6."""
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: sum-default\n"
        "    ssh: h\n"
        "    workdir: /w\n"
        "    labels: {impl: 1, research: 2}\n"
        "  - name: capped\n"
        "    ssh: h\n"
        "    workdir: /w\n"
        "    labels: {impl: 1, research: 2}\n"
        "    max_parallel: 2\n",
        encoding="utf-8",
    )
    specs = load_nodes(path)
    assert specs[0].max_parallel == 3
    assert specs[1].max_parallel == 2
    busy = {"capped": {"impl": 1, "research": 1}}
    assert pick_node([specs[1]], "research", busy) == "wait"


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        (
            "nodes:\n"
            "  - name: a\n"
            "    ssh: h\n"
            "    workdir: /w\n"
            "    labels: {impl: -1}\n",
            "labels",
        ),
        (
            "nodes:\n"
            "  - name: a\n"
            "    local: true\n"
            "    labels: {impl: 1}\n"
            "  - name: b\n"
            "    local: true\n"
            "    labels: {gpu: 1}\n",
            "local",
        ),
        (
            "nodes:\n"
            "  - name: a\n"
            "    local: true\n"
            "    ssh: h\n"
            "    labels: {impl: 1}\n",
            "ssh",
        ),
    ],
)
def test_load_nodes_rejects_invalid_label_limits_and_local(
    tmp_path: Path, body: str, needle: str
) -> None:
    """Refs #9390 AC5."""
    path = tmp_path / "bad.yml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(GhdagError) as exc_info:
        load_nodes(path)
    assert exc_info.value.code == "NODES_FILE_INVALID"
    assert needle in exc_info.value.message.lower()


def test_nodes_file_refresh_updates_in_place(tmp_path: Path) -> None:
    """Refs #9392 — refresh swaps node list contents when the file changes."""
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {linux: 1}\n"
        "    ssh: build-1\n"
        "    workdir: /srv/a\n"
        "    max_parallel: 1\n",
        encoding="utf-8",
    )
    nodes_file = NodesFile(path)
    assert nodes_file.refresh() is False
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {linux: 1}\n"
        "    ssh: build-1\n"
        "    workdir: /srv/a\n"
        "    max_parallel: 2\n",
        encoding="utf-8",
    )
    assert nodes_file.refresh() is True
    assert nodes_file.nodes[0].max_parallel == 2


def test_pick_node_prefers_least_loaded_label_slot() -> None:
    """Refs #9874 AC1."""
    nodes = [
        NodeSpec(
            "a",
            ("impl",),
            "h1",
            "/w",
            (("impl", 4),),
            max_parallel=4,
        ),
        NodeSpec(
            "b",
            ("impl",),
            "h2",
            "/w",
            (("impl", 2),),
            max_parallel=2,
        ),
    ]
    assert pick_node(nodes, "impl", {"a": {"impl": 2}, "b": {"impl": 1}}) is nodes[0]
    assert pick_node(nodes, "impl", {"a": {"impl": 2}, "b": {}}) is nodes[1]
    assert pick_node(nodes, "impl", {"a": {"impl": 1}, "b": {"impl": 1}}) is nodes[0]


def test_pick_node_defers_spill_while_non_spill_has_capacity() -> None:
    """Refs #9874 AC2."""
    spill_first = NodeSpec(
        "spill",
        ("impl",),
        "h0",
        "/w",
        (("impl", 1),),
        spill=True,
    )
    primary = NodeSpec(
        "primary",
        ("impl",),
        "h1",
        "/w",
        (("impl", 1),),
    )
    only_spill = NodeSpec(
        "only",
        ("research",),
        "h2",
        "/w",
        (("research", 1),),
        spill=True,
    )
    nodes = [spill_first, primary]
    assert pick_node(nodes, "impl", {}) is primary
    busy = {"primary": {"impl": 1}}
    assert pick_node(nodes, "impl", busy) is spill_first
    assert pick_node([only_spill], "research", {}) is only_spill


def test_load_nodes_spill_flag(tmp_path: Path) -> None:
    """Refs #9874 AC3."""
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: plain\n"
        "    labels: {impl: 1}\n"
        "    ssh: h\n"
        "    workdir: /w\n"
        "  - name: spill-node\n"
        "    labels: {impl: 1}\n"
        "    ssh: h2\n"
        "    workdir: /w2\n"
        "    spill: true\n",
        encoding="utf-8",
    )
    specs = load_nodes(path)
    assert specs[0].spill is False
    assert specs[1].spill is True


@pytest.mark.parametrize(
    "spill_yaml",
    ["1", '"not-bool"'],
)
def test_load_nodes_rejects_non_boolean_spill(
    tmp_path: Path, spill_yaml: str
) -> None:
    """Refs #9874 AC4."""
    path = tmp_path / "bad.yml"
    path.write_text(
        "nodes:\n"
        f"  - {{name: a, labels: {{impl: 1}}, ssh: h, workdir: /w, spill: {spill_yaml}}}\n",
        encoding="utf-8",
    )
    with pytest.raises(GhdagError) as exc_info:
        load_nodes(path)
    assert exc_info.value.code == "NODES_FILE_INVALID"


@pytest.mark.parametrize(
    "body",
    [
        (
            "nodes:\n"
            "  - {name: a, labels: {impl: 1}, ssh: h, workdir: /w, unavailable_engines: codex}\n"
        ),
        (
            "nodes:\n"
            "  - {name: a, labels: {impl: 1}, ssh: h, workdir: /w, unavailable_engines: [1]}\n"
        ),
        (
            "nodes:\n"
            "  - {name: a, labels: {impl: 1}, ssh: h, workdir: /w, unavailable_engines: [nope]}\n"
        ),
        (
            "nodes:\n"
            "  - {name: a, local: true, labels: {impl: 1}, unavailable_engines: [codex]}\n"
        ),
    ],
    ids=["scalar", "non_string_list", "unknown_engine", "local_with_unavailable"],
)
def test_load_nodes_rejects_invalid_unavailable_engines(
    tmp_path: Path, body: str,
) -> None:
    """Refs #9892 AC10."""
    path = tmp_path / "nodes.yml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(GhdagError) as exc_info:
        load_nodes(path)
    assert exc_info.value.code == "NODES_FILE_INVALID"


def test_load_nodes_reads_optional_gui_session(tmp_path: Path) -> None:
    """Refs #9895 AC1."""
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: plain\n"
        "    labels: {impl: 1}\n"
        "    ssh: h\n"
        "    workdir: /w\n"
        "  - name: gui-node\n"
        "    labels: {impl: 1}\n"
        "    ssh: h2\n"
        "    workdir: /w2\n"
        "    session: gui\n",
        encoding="utf-8",
    )
    specs = load_nodes(path)
    assert specs[0].session is None
    assert specs[1].session == "gui"


@pytest.mark.parametrize(
    "body",
    [
        (
            "nodes:\n"
            "  - {name: a, labels: {impl: 1}, ssh: h, workdir: /w, session: tty}\n"
        ),
        (
            "nodes:\n"
            "  - {name: a, local: true, labels: {impl: 1}, session: gui}\n"
        ),
    ],
    ids=["unsupported_session_value", "gui_on_local_node"],
)
def test_load_nodes_rejects_invalid_session(tmp_path: Path, body: str) -> None:
    """Refs #9895 AC1."""
    path = tmp_path / "nodes.yml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(GhdagError) as exc_info:
        load_nodes(path)
    assert exc_info.value.code == "NODES_FILE_INVALID"
