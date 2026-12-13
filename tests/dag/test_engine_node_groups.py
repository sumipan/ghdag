"""DagEngine node_group slot sharing."""

from __future__ import annotations

import json
import sys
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


_STAMP_SCRIPT = (
    "import sys, time\n"
    "start = time.time()\n"
    "time.sleep(0.3)\n"
    "end = time.time()\n"
    "with open(sys.argv[1], 'w', encoding='utf-8') as f:\n"
    "    f.write(f'{start} {end}')\n"
)


def _stamp_cmd(tmp_path: Path, result: Path) -> str:
    script = tmp_path / "stamp.py"
    if not script.exists():
        script.write_text(_STAMP_SCRIPT, encoding="utf-8")
    return f"{sys.executable} {script} {result}"


def _read_span(result: Path) -> tuple[float, float]:
    start, end = result.read_text(encoding="utf-8").split()
    return float(start), float(end)


def test_second_group_waits_until_first_group_finishes(tmp_path: Path) -> None:
    """AC2."""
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
                "command": _stamp_cmd(tmp_path, a1_r),
                "depends": [],
                "annotations": {"node_label": "impl", "node_group": "A"},
            },
            {
                "uuid": "a2",
                "command": _stamp_cmd(tmp_path, a2_r),
                "depends": ["a1"],
                "annotations": {"node_label": "impl", "node_group": "A"},
            },
            {
                "uuid": "b1",
                "command": _stamp_cmd(tmp_path, b1_r),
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
    a_start, _ = _read_span(a1_r)
    _, a_end = _read_span(a2_r)
    b_start, b_end = _read_span(b1_r)
    # Group B's first stage must not run while group A still has stages left
    # (including the gap between a1 finishing and a2 starting).
    assert b_start >= a_end or b_end <= a_start


def test_failed_group_releases_slot_after_dep_failed(tmp_path: Path) -> None:
    """AC3."""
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


_FAR_FUTURE_LAST_USED = 4102444800.0


def _append_launch_log_cmd(log: Path, uuid: str) -> str:
    return f"echo {uuid} >> {log}"


def test_released_group_runs_before_later_group_in_exec_file(tmp_path: Path) -> None:
    """Refs #9874 AC8."""
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True)
    order_log = jobs / "launch-order.txt"
    ng_path = jobs / "node-groups.json"
    ng_path.write_text(
        json.dumps(
            {
                "version": 1,
                "groups": {
                    "A": {
                        "node": "controller",
                        "label": "impl",
                        "holding": False,
                        "last_used": _FAR_FUTURE_LAST_USED,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    config = _make_jsonl_config(
        tmp_path,
        [
            {
                "uuid": "b-new",
                "command": _append_launch_log_cmd(order_log, "b-new"),
                "depends": [],
                "annotations": {"node_label": "impl", "node_group": "B"},
            },
            {
                "uuid": "a-retry",
                "command": _append_launch_log_cmd(order_log, "a-retry"),
                "depends": [],
                "annotations": {"node_label": "impl", "node_group": "A"},
            },
        ],
        nodes_path=str(_local_impl_nodes(tmp_path)),
        cwd=str(tmp_path),
    )
    hooks = MagicMock()
    hooks.check_rejected.return_value = False
    engine = DagEngine(config, hooks=hooks)
    _run_engine_with_timeout(engine, timeout=10.0)

    assert is_done(config.exec_done_dir, "a-retry")
    assert is_done(config.exec_done_dir, "b-new")
    lines = order_log.read_text(encoding="utf-8").splitlines()
    assert lines.index("a-retry") < lines.index("b-new")
