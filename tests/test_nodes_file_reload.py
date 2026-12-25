"""NodesFile reload and rejected node entry shapes."""

from __future__ import annotations

import json
import os

import pytest

from ghdag.core.exceptions import GhdagError
from ghdag.dag._nodes import NodesFile, load_nodes


def _entry(name: str = "r", **over) -> dict:
    entry = {"name": name, "ssh": "h", "workdir": "/w", "labels": {"x": 1}}
    entry.update(over)
    return entry


def _write(path, nodes) -> None:
    """Write the file and make sure its stamp differs from the previous one."""
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(json.dumps({"nodes": nodes}), encoding="utf-8")
    after = path.stat().st_mtime_ns
    if after == before:
        os.utime(path, ns=(after + 1_000_000, after + 1_000_000))


def test_refresh_without_rewrite_reports_no_change(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, [_entry("a")])
    nf = NodesFile(path)
    assert nf.refresh() is False
    assert [n.name for n in nf.nodes] == ["a"]


def test_refresh_updates_the_same_list_object(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, [_entry("a")])
    nf = NodesFile(path)
    held = nf.nodes
    _write(path, [_entry("a"), _entry("b")])
    assert nf.refresh() is True
    assert [n.name for n in held] == ["a", "b"]


def test_refresh_keeps_nodes_on_invalid_rewrite(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, [_entry("a"), _entry("b")])
    nf = NodesFile(path)
    path.write_text("nodes: 3", encoding="utf-8")
    with pytest.raises(GhdagError):
        nf.refresh()
    assert [n.name for n in nf.nodes] == ["a", "b"]


def test_refresh_reports_same_error_only_once(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, [_entry("a")])
    nf = NodesFile(path)
    path.write_text("nodes: 3", encoding="utf-8")
    with pytest.raises(GhdagError):
        nf.refresh()
    # Different bytes, same error message.
    path.write_text("nodes: 33", encoding="utf-8")
    assert nf.refresh() is False


def test_refresh_recovers_after_valid_rewrite(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, [_entry("a")])
    nf = NodesFile(path)
    path.write_text("nodes: 3", encoding="utf-8")
    with pytest.raises(GhdagError):
        nf.refresh()
    _write(path, [_entry("a"), _entry("c")])
    assert nf.refresh() is True
    assert [n.name for n in nf.nodes] == ["a", "c"]


def test_refresh_after_error_then_valid_then_error_raises_again(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, [_entry("a")])
    nf = NodesFile(path)
    path.write_text("nodes: 3", encoding="utf-8")
    with pytest.raises(GhdagError):
        nf.refresh()
    _write(path, [_entry("a"), _entry("c")])
    assert nf.refresh() is True
    path.write_text("nodes: 3", encoding="utf-8")
    with pytest.raises(GhdagError):
        nf.refresh()


def test_refresh_returns_false_when_file_removed(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, [_entry("a")])
    nf = NodesFile(path)
    path.unlink()
    assert nf.refresh() is False
    assert [n.name for n in nf.nodes] == ["a"]


@pytest.mark.parametrize(
    ("over", "key"),
    [
        ({"name": ""}, "name"),
        ({"ssh": ""}, "ssh"),
        ({"workdir": 5}, "workdir"),
        ({"labels": ["x"]}, "labels"),
        ({"labels": {"": 1}}, "labels"),
        ({"labels": {"x": True}}, "labels"),
        ({"labels": {"x": -1}}, "labels"),
        ({"labels": {"x": 0, "y": 0}}, "labels"),
        ({"max_parallel": True}, "max_parallel"),
        ({"max_parallel": 0}, "max_parallel"),
        ({"session": 3}, "session"),
        ({"session": "tty"}, "session"),
        ({"session": "gui", "local": True, "ssh": None, "workdir": None}, "session"),
        ({"unavailable_engines": "claude"}, "unavailable_engines"),
        ({"unavailable_engines": [""]}, "unavailable_engines"),
        ({"unavailable_engines": ["no-such-engine"]}, "unavailable_engines"),
        (
            {"unavailable_engines": ["claude"], "local": True, "ssh": None, "workdir": None},
            "unavailable_engines",
        ),
        ({"local": "yes"}, "local"),
        ({"local": True}, "local"),
    ],
)
def test_rejected_entry_shapes(tmp_path, over, key):
    entry = _entry(**over)
    for k in [k for k, v in entry.items() if v is None]:
        del entry[k]
    path = tmp_path / "nodes.yaml"
    _write(path, [entry])
    with pytest.raises(GhdagError) as info:
        load_nodes(path)
    assert "nodes[0]" in info.value.message
    assert key in info.value.message


def test_entry_that_is_not_a_mapping_is_rejected(tmp_path):
    path = tmp_path / "nodes.yaml"
    _write(path, ["r"])
    with pytest.raises(GhdagError) as info:
        load_nodes(path)
    assert "nodes[0]" in info.value.message


def test_two_local_nodes_are_rejected(tmp_path):
    path = tmp_path / "nodes.yaml"
    local = {"labels": {"x": 1}, "local": True}
    _write(path, [{"name": "a", **local}, {"name": "b", **local}])
    with pytest.raises(GhdagError) as info:
        load_nodes(path)
    assert "local" in info.value.message
