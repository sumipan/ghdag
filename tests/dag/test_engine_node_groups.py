"""DagEngine node_group slot sharing — sumipan/nexus#9391."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from ghdag_dag_conftest_helpers import _make_jsonl_config, _run_engine_with_timeout

from ghdag.dag.engine import DagEngine
from ghdag.io.done import is_done, load_succeeded_from_dir


def _local_impl_nodes(tmp_path: Path) -> Path:
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: controller\n"
        "    local: true\n"
        "    labels: {impl: 1}\n",
        encoding="utf-8",
    )
    return path


def _stamp_cmd(result: Path) -> str:
    return f"date +%s > {result}"


def test_second_group_waits_until_first_group_finishes(tmp_path: Path) -> None:
    """Refs sumipan/nexus#9391 AC2."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True)
    a1_r = jobs / "a1.ts"
    a2_r = jobs / "a2.ts"
    b1_r = jobs / "b1.ts"
    config = _make_jsonl_config(
        tmp_path,
        [
            {
                "uuid": "a1",
                "command": _stamp_cmd(a1_r),
                "depends": [],
                "annotations": {"node_label": "impl", "node_group": "A"},
            },
            {
                "uuid": "a2",
                "command": _stamp_cmd(a2_r),
                "depends": ["a1"],
                "annotations": {"node_label": "impl", "node_group": "A"},
            },
            {
                "uuid": "b1",
                "command": _stamp_cmd(b1_r),
                "depends": [],
                "annotations": {"node_label": "impl", "node_group": "B"},
            },
        ],
        nodes_path=str(_local_impl_nodes(tmp_path)),
        cwd=str(tmp_path),
    )
    hooks = MagicMock()
    hooks.check_rejected.return_value = False
    engine = DagEngine(config, hooks=hooks)
    _run_engine_with_timeout(engine, timeout=10.0)

    assert is_done(config.exec_done_dir, "a1")
    assert is_done(config.exec_done_dir, "a2")
    assert is_done(config.exec_done_dir, "b1")
    succeeded = load_succeeded_from_dir(config.exec_done_dir)
    assert {"a1", "a2", "b1"}.issubset(succeeded)
    assert float(b1_r.read_text().strip()) >= float(a2_r.read_text().strip())


def test_failed_group_releases_slot_after_dep_failed(tmp_path: Path) -> None:
    """Refs sumipan/nexus#9391 AC3."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True)
    b1_r = jobs / "b1.ok"
    config = _make_jsonl_config(
        tmp_path,
        [
            {
                "uuid": "a1",
                "command": "exit 1",
                "depends": [],
                "annotations": {"node_label": "impl", "node_group": "A"},
            },
            {
                "uuid": "a2",
                "command": "echo should-not-run",
                "depends": ["a1"],
                "annotations": {"node_label": "impl", "node_group": "A"},
            },
            {
                "uuid": "b1",
                "command": f"echo ok > {b1_r}",
                "depends": [],
                "annotations": {"node_label": "impl", "node_group": "B"},
            },
        ],
        nodes_path=str(_local_impl_nodes(tmp_path)),
        cwd=str(tmp_path),
    )
    hooks = MagicMock()
    hooks.check_rejected.return_value = False
    engine = DagEngine(config, hooks=hooks)
    _run_engine_with_timeout(engine, timeout=10.0)

    assert is_done(config.exec_done_dir, "a2")
    assert is_done(config.exec_done_dir, "b1")
    succeeded = load_succeeded_from_dir(config.exec_done_dir)
    assert "b1" in succeeded
    assert b1_r.read_text(encoding="utf-8") == "ok\n"
