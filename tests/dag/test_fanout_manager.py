"""Tests for ghdag.dag.engine — §5.4 acceptance criteria."""

from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from ghdag_dag_conftest_helpers import (
    _make_config,
)

from ghdag.core.models.metrics import TaskMetrics
from ghdag.io.audit import file_ts as audit_file_ts


class TestFanOutManagerUnit:
    """FanOutManager unit tests (acceptance criteria)."""



    def test_prompt_child_rejects_inherited_argv_engine(self, tmp_path):
        """Refs sumipan/ghdag#8976 AC7."""
        import pytest

        from ghdag.dag.fanout import FanoutError, FanOutItem, FanOutSpec
        from ghdag.dag.fanout_manager import FanOutManager
        from ghdag.dag.hooks import DagHooks
        from ghdag.dag.models import Task

        config = _make_config(tmp_path, "")
        appended: list[str] = []
        fm = FanOutManager(
            config,
            MagicMock(spec=DagHooks),
            lambda line, _parent: appended.append(line),
            lambda _: None,
        )
        task = Task(uuid="parent", command="bash -c true", engine="shell")
        spec = FanOutSpec(children=[FanOutItem(id="a", prompt="x")])
        metrics = TaskMetrics(
            uuid="parent",
            engine="shell",
            model=None,
            wall_time_sec=1.0,
            token_count=None,
            status="success",
            started_at=1_700_000_000.0,
            finished_at=1_700_000_000.0,
        )
        with pytest.raises(FanoutError, match="prompt children require an LLM engine"):
            fm.spawn("parent", task, spec, metrics, queue_dir=tmp_path / "jobs")
        assert appended == []

    def test_cursor_child_does_not_inherit_parent_model(self, tmp_path):
        import json

        from ghdag.dag.fanout import FanOutItem, FanOutSpec
        from ghdag.dag.fanout_manager import FanOutManager
        from ghdag.dag.hooks import DagHooks
        from ghdag.dag.models import Task

        queue = tmp_path / "jobs"
        queue.mkdir()
        config = _make_config(tmp_path, "")
        parent_uuid = "parent"
        task = Task(
            uuid=parent_uuid,
            command="true",
            engine="claude",
            model="claude-sonnet-4-6",
        )
        spec = FanOutSpec(children=[FanOutItem(id="a", prompt="x", engine="cursor")])
        metrics = TaskMetrics(
            uuid=parent_uuid,
            engine="claude",
            model="claude-sonnet-4-6",
            wall_time_sec=1.0,
            token_count=None,
            status="success",
            started_at=1_700_000_000.0,
            finished_at=1_700_000_000.0,
        )
        lines: list[str] = []
        fm2 = FanOutManager(
            config,
            MagicMock(spec=DagHooks),
            lambda line, _p: lines.append(line),
            lambda _: None,
        )
        fm2.spawn(parent_uuid, task, spec, metrics, queue_dir=queue)
        record = json.loads(lines[0])
        assert record["engine"] == "cursor"
        assert record["model"] is None

    def test_invalid_later_child_does_not_append_earlier_sibling(self, tmp_path):
        import pytest

        from ghdag.dag.fanout import FanoutError, FanOutItem, FanOutSpec
        from ghdag.dag.fanout_manager import FanOutManager
        from ghdag.dag.hooks import DagHooks
        from ghdag.dag.models import Task

        config = _make_config(tmp_path, "")
        appended: list[str] = []
        fm = FanOutManager(
            config,
            MagicMock(spec=DagHooks),
            lambda line, _parent: appended.append(line),
            lambda _: None,
        )
        task = Task(uuid="parent", command="true", engine="claude")
        spec = FanOutSpec(
            children=[
                FanOutItem(id="a", command="echo a"),
                FanOutItem(
                    id="b",
                    prompt="do b",
                    engine="claude",
                    model="definitely-not-supported",
                ),
            ]
        )
        metrics = TaskMetrics(
            uuid="parent",
            engine="claude",
            model=None,
            wall_time_sec=1.0,
            token_count=None,
            status="success",
            started_at=1_700_000_000.0,
            finished_at=1_700_000_000.0,
        )

        with pytest.raises(FanoutError):
            fm.spawn("parent", task, spec, metrics, queue_dir=tmp_path / "jobs")

        assert appended == []
        assert not fm.is_pending("parent")


    def test_fanout_child_order_ts_uses_config_timezone(self, tmp_path):
        """Refs #6872."""
        from ghdag.dag.fanout import FanOutItem, FanOutSpec
        from ghdag.dag.fanout_manager import FanOutManager
        from ghdag.dag.hooks import DagHooks
        from ghdag.dag.models import Task

        queue = tmp_path / "jobs"
        queue.mkdir()
        config = _make_config(tmp_path, "", timezone="America/New_York")
        hooks = MagicMock(spec=DagHooks)
        fm = FanOutManager(
            config, hooks, lambda line, parent: None, lambda _: None
        )
        parent_uuid = "parent"
        task = Task(
            uuid=parent_uuid,
            command="claude -p < order.md",
            engine="claude",
            model="claude-sonnet-4-6",
        )
        spec = FanOutSpec(children=[FanOutItem(id="a", prompt="do a")])
        t = 1_700_000_000.0
        metrics = TaskMetrics(
            uuid=parent_uuid,
            engine="claude",
            model="claude-sonnet-4-6",
            wall_time_sec=1.0,
            token_count=None,
            status="success",
            started_at=t,
            finished_at=t,
        )
        fixed = datetime(2024, 7, 4, 16, 0, 0, tzinfo=ZoneInfo("UTC"))
        expected = audit_file_ts("America/New_York", now=fixed)

        def _file_ts(tz_name: str | None) -> str:
            return audit_file_ts(tz_name, now=fixed)

        child_uuid = f"{parent_uuid}--fo--a"
        with patch("ghdag.dag.fanout_manager.file_ts", side_effect=_file_ts):
            fm.spawn(parent_uuid, task, spec, metrics, queue_dir=queue)
        order_files = list(queue.glob(f"*-claude-order-{child_uuid}.md"))
        assert len(order_files) == 1
        assert order_files[0].name.startswith(expected)

    def test_fanout_children_inherit_workflow_dir(self, tmp_path):
        """Refs sumipan/ghdag#9063 AC8."""
        import json

        from ghdag.dag.fanout import FanOutItem, FanOutSpec
        from ghdag.dag.fanout_manager import FanOutManager
        from ghdag.dag.hooks import DagHooks
        from ghdag.dag.models import Task

        queue = tmp_path / "jobs"
        queue.mkdir()
        config = _make_config(tmp_path, "")
        lines: list[str] = []
        fm = FanOutManager(
            config,
            MagicMock(spec=DagHooks),
            lambda line, _p: lines.append(line),
            lambda _: None,
        )
        wf_dir = "/abs/workflows/investigation/templates"
        parent_uuid = "parent"
        task = Task(
            uuid=parent_uuid,
            command="true",
            engine="claude",
            model="claude-sonnet-4-6",
            annotations={"workflow_dir": wf_dir},
        )
        spec = FanOutSpec(
            children=[
                FanOutItem(id="cmd", command="echo cmd"),
                FanOutItem(id="prompt", prompt="do prompt"),
            ]
        )
        metrics = TaskMetrics(
            uuid=parent_uuid,
            engine="claude",
            model="claude-sonnet-4-6",
            wall_time_sec=1.0,
            token_count=None,
            status="success",
            started_at=1_700_000_000.0,
            finished_at=1_700_000_000.0,
        )
        fm.spawn(parent_uuid, task, spec, metrics, queue_dir=queue)
        assert len(lines) == 2
        for line in lines:
            record = json.loads(line)
            assert record["annotations"]["workflow_dir"] == wf_dir

    def test_children_inherit_node_label_and_group(self, tmp_path):
        """AC8."""
        import json

        from ghdag.dag.fanout import FanOutItem, FanOutSpec
        from ghdag.dag.fanout_manager import FanOutManager
        from ghdag.dag.hooks import DagHooks
        from ghdag.dag.models import Task

        queue = tmp_path / "jobs"
        queue.mkdir()
        config = _make_config(tmp_path, "")
        lines: list[str] = []
        fm = FanOutManager(
            config,
            MagicMock(spec=DagHooks),
            lambda line, _p: lines.append(line),
            lambda _: None,
        )
        parent_uuid = "parent"
        task = Task(
            uuid=parent_uuid,
            command="true",
            engine="claude",
            model="claude-sonnet-4-6",
            annotations={"node_label": "impl", "node_group": "issue-g"},
        )
        spec = FanOutSpec(
            children=[
                FanOutItem(id="cmd", command="echo cmd"),
                FanOutItem(id="prompt", prompt="do prompt"),
            ]
        )
        metrics = TaskMetrics(
            uuid=parent_uuid,
            engine="claude",
            model="claude-sonnet-4-6",
            wall_time_sec=1.0,
            token_count=None,
            status="success",
            started_at=1_700_000_000.0,
            finished_at=1_700_000_000.0,
        )
        fm.spawn(parent_uuid, task, spec, metrics, queue_dir=queue)
        assert len(lines) == 2
        for line in lines:
            record = json.loads(line)
            assert record["annotations"]["node_label"] == "impl"
            assert record["annotations"]["node_group"] == "issue-g"


def test_metrics_dict_round_trip_keeps_usage_breakdown() -> None:
    """Refs #10305 AC5 — fanout parent metrics preserve usage breakdown fields."""
    from ghdag.dag.fanout_manager import FanOutManager

    original = TaskMetrics(
        uuid="parent",
        engine="claude",
        model=None,
        wall_time_sec=1.0,
        token_count=3645,
        status="success",
        started_at=1_700_000_000.0,
        finished_at=1_700_000_001.0,
        input_tokens=2,
        output_tokens=3643,
        num_turns=7,
        session_id="sess-1",
    )
    restored = FanOutManager._metrics_from_dict(
        FanOutManager._metrics_to_dict(original)
    )
    assert restored == original


def test_metrics_dict_round_trip_preserves_token_count_version() -> None:
    """Refs #10348 AC2."""
    from ghdag.dag.fanout_manager import FanOutManager

    original = TaskMetrics(
        uuid="parent",
        engine="claude",
        model=None,
        wall_time_sec=1.0,
        token_count=10,
        status="success",
        started_at=1_700_000_000.0,
        finished_at=1_700_000_001.0,
        token_count_version=2,
    )
    restored = FanOutManager._metrics_from_dict(
        FanOutManager._metrics_to_dict(original)
    )
    assert restored is not None
    assert restored.token_count_version == 2


def test_metrics_from_dict_without_token_count_version_is_none() -> None:
    """Refs #10348 AC2."""
    from ghdag.dag.fanout_manager import FanOutManager

    restored = FanOutManager._metrics_from_dict(
        {
            "uuid": "parent",
            "wall_time_sec": 1.0,
            "status": "success",
            "started_at": 1_700_000_000.0,
            "finished_at": 1_700_000_001.0,
            "token_count": 10,
        }
    )
    assert restored is not None
    assert restored.token_count_version is None


def test_fanout_child_failure_copies_parent_token_count_version(tmp_path) -> None:
    """Refs #10348 AC6."""
    from unittest.mock import MagicMock

    from ghdag.core.models.metrics import FailureClass
    from ghdag.core.vocabulary import DONE_FANOUT_CHILD_FAILED
    from ghdag.dag.fanout_manager import FanOutManager
    from ghdag.dag.hooks import DagHooks
    from ghdag.dag.models import Task

    config = _make_config(tmp_path, "")
    hooks = MagicMock(spec=DagHooks)
    fm = FanOutManager(
        config,
        hooks,
        lambda _line, _parent: None,
        lambda _: None,
    )
    parent_uuid = "parent-ver"
    child_uuids = {f"{parent_uuid}--fo--c1", f"{parent_uuid}--fo--c2"}
    fm._pending[parent_uuid] = set(child_uuids)
    fm._tasks[parent_uuid] = Task(uuid=parent_uuid, command="true")
    fm._metrics[parent_uuid] = TaskMetrics(
        uuid=parent_uuid,
        engine="claude",
        model=None,
        wall_time_sec=1.0,
        token_count=100,
        status="success",
        started_at=1_700_000_000.0,
        finished_at=1_700_000_001.0,
        token_count_version=2,
    )

    known_done = set(child_uuids)
    known_succeeded = {f"{parent_uuid}--fo--c2"}
    fm.check_completions(known_done, known_succeeded)

    hooks.on_task_failure.assert_called_once()
    failure_metrics = hooks.on_task_failure.call_args[0][4]
    assert failure_metrics.token_count == 100
    assert failure_metrics.token_count_version == 2
    assert failure_metrics.failure_class == FailureClass.FANOUT_CHILD_FAILED
    assert hooks.on_task_failure.call_args[0][3] == DONE_FANOUT_CHILD_FAILED
