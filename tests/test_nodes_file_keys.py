import pytest

from ghdag.cli.main import main
from ghdag.core.exceptions import GhdagError
from ghdag.dag._nodes import NODE_KEYS, NODES_FILE_KEYS, NodeSpec, load_nodes

_ENTRY = "  - {name: a, labels: {x: 1}, ssh: h, workdir: /w}\n"


def _write(tmp_path, text):
    p = tmp_path / "nodes.yml"
    p.write_text(text)
    return p


def test_key_constants():
    assert NODES_FILE_KEYS == frozenset({"nodes"})
    assert NODE_KEYS == frozenset(
        {
            "name",
            "labels",
            "ssh",
            "workdir",
            "max_parallel",
            "local",
            "spill",
            "unavailable_engines",
            "session",
        }
    )


def test_unknown_top_level_key(tmp_path):
    p = _write(tmp_path, "nodes:\n" + _ENTRY + "bogus: 1\n")
    with pytest.raises(GhdagError) as ei:
        load_nodes(p)
    exc = ei.value
    assert exc.code == "NODES_FILE_UNKNOWN_KEY" and exc.exit_code == 1
    assert "bogus" in exc.message and str(p) in exc.message
    assert "nodes" in exc.hint


def test_unknown_entry_key(tmp_path):
    p = _write(
        tmp_path,
        "nodes:\n" + _ENTRY + "  - {name: b, labels: {x: 1}, ssh: h, workdir: /w, max_paralel: 1}\n",
    )
    with pytest.raises(GhdagError) as ei:
        load_nodes(p)
    exc = ei.value
    assert exc.code == "NODES_FILE_UNKNOWN_KEY"
    assert "nodes[1].max_paralel" in exc.message
    assert all(k in exc.hint for k in NODE_KEYS)


def test_all_entry_keys_load(tmp_path):
    p = _write(
        tmp_path,
        """nodes:
  - name: remote
    labels: {impl: 2}
    ssh: host
    workdir: /w
    max_parallel: 3
    spill: true
    unavailable_engines: [codex]
    session: gui
  - name: here
    labels: {review: 1}
    local: true
""",
    )
    specs = load_nodes(p)
    assert specs[0] == NodeSpec(
        name="remote",
        labels=("impl",),
        ssh="host",
        workdir="/w",
        label_limits=(("impl", 2),),
        max_parallel=3,
        spill=True,
        unavailable_engines=("codex",),
        session="gui",
    )
    assert specs[1].name == "here" and specs[1].local is True


def test_node_drain_cli_reports_unknown_key(tmp_path, capsys):
    p = _write(tmp_path, "nodes:\n" + _ENTRY.rstrip("\n").replace("}", ", spil: true}") + "\n")
    with pytest.raises(SystemExit) as ei:
        main(
            [
                "node",
                "drain",
                "a",
                "--nodes",
                str(p),
                "--state-dir",
                str(tmp_path / "state"),
            ]
        )
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "error[NODES_FILE_UNKNOWN_KEY]:" in err and "hint:" in err
