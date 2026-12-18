"""Tests for ghdag.pipeline.llm_pipeline — TaskQueue (Issue #203)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from ghdag_pipeline_conftest_helpers import _TEST_AUDIT_CTX, _make_api, _track_build_order

from ghdag.core.models.workflow import RedoConfig, StepConfig
from ghdag.pipeline.llm_pipeline import DependencyError, redo_range
from ghdag.pipeline.task_queue import TaskQueue, validate_depends


class TestAC3DependsValidation:

    def test_circular_dependency_a_b_a_raises_value_error(self):
        """A→B→A circular dependency → ValueError containing 'circular dependency'"""
        api, _, _ = _make_api()
        steps = [
            StepConfig(id="a", template="t", model="m", depends=["b"]),
            StepConfig(id="b", template="t", model="m", depends=["a"]),
        ]
        with pytest.raises(DependencyError, match="circular dependency"):
            api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
_P1_UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_P2_UUID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_P3_UUID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
_TS = "20260523120000"


def _make_api_with_tmpdir(tmp_path):
    """TaskQueue that uses a real tmp_path as queue_dir."""
    order_builder = MagicMock()
    order_builder.build_order.return_value = "order content"
    api = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=tmp_path / "exec.jsonl",
        order_builder=order_builder,
        queue_dir=str(tmp_path),
    )
    return api, api, order_builder


class TestResultContentInjection:
    """Issue #1014: ${dep_id_result_content} context injection."""

    def test_submit_injects_multiple_dep_result_contents(self, tmp_path):
        """AC4: p3 depends on both p1 and p2 → both result_content values are injected."""
        content_p1 = "p1 result"
        content_p2 = "p2 result"
        (tmp_path / f"{_TS}-claude-result-{_P1_UUID}.md").write_text(content_p1, encoding="utf-8")
        (tmp_path / f"{_TS}-claude-result-{_P2_UUID}.md").write_text(content_p2, encoding="utf-8")

        api, _, order_builder = _make_api_with_tmpdir(tmp_path)
        captured = _track_build_order(order_builder)
        steps = [
            StepConfig(id="p1", template="p1", model="claude-sonnet-4-6"),
            StepConfig(id="p2", template="p2", model="claude-sonnet-4-6"),
            StepConfig(id="p3", template="p3", model="claude-sonnet-4-6", depends=["p1", "p2"]),
        ]
        with patch("ghdag.pipeline.task_queue.uuid.uuid4", side_effect=[_P1_UUID, _P2_UUID, _P3_UUID]), \
             patch("ghdag.pipeline.task_queue.file_ts", return_value=_TS):
            api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        p3_ctx = captured[2][1]
        assert p3_ctx["p1_result_content"] == content_p1
        assert p3_ctx["p2_result_content"] == content_p2


class TestEnvPassthroughInAnnotations:
    def test_submit_writes_env_passthrough_to_annotations(self):
        """Non-empty StepConfig.env_passthrough is copied to record annotations."""
        import json as _json

        api, _, _ = _make_api()
        steps = [
            StepConfig(
                template="brushup",
                model="claude-opus-4-6",
                env_passthrough=["MY_TOKEN"],
            ),
        ]
        exec_lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        record = _json.loads(exec_lines[0])
        assert record["annotations"]["env_passthrough"] == ["MY_TOKEN"]


class TestValidateDependsPublic:
    """Issue #6167 — validate_depends is importable and rejects unknown deps."""

    def test_import_validate_depends(self):
        assert callable(validate_depends)


class TestUnknownEngine:
    def test_unknown_engine_raises_engine_model_error(self):
        """#6142: unknown engine → EngineModelError(ENGINE_UNKNOWN), not KeyError."""
        from ghdag.llm.engines import EngineModelError

        api, _, _ = _make_api()
        steps = [
            StepConfig(template="t", model="claude-opus-4-6", engine="nonexistent"),
        ]
        with pytest.raises(EngineModelError) as exc_info:
            api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
        assert exc_info.value.code == "ENGINE_UNKNOWN"
        assert "claude" in (exc_info.value.hint or "")


class TestSubmitFileTimestampTimezone:
    """Refs #6872."""

    def test_submit_file_ts_uses_given_timezone(self, tmp_path):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from ghdag.io.audit import file_ts as audit_file_ts
        from ghdag.pipeline.order import InlineOrderBuilder
        from ghdag.pipeline.task_queue import TaskQueue

        queue = tmp_path / "queue"
        queue.mkdir()
        exec_jsonl = tmp_path / "exec.jsonl"
        exec_jsonl.write_text("", encoding="utf-8")
        fixed = datetime(2024, 7, 4, 16, 0, 0, tzinfo=ZoneInfo("UTC"))
        expected = audit_file_ts("America/New_York", now=fixed)

        def _file_ts(tz_name: str | None) -> str:
            return audit_file_ts(tz_name, now=fixed)

        api = TaskQueue(
            state_dir=tmp_path / "state",
            exec_jsonl_path=exec_jsonl,
            order_builder=InlineOrderBuilder(),
            queue_dir=str(queue),
            timezone="America/New_York",
        )
        steps = [StepConfig(template="run", engine="claude", model="claude-sonnet-4-6")]
        with patch("ghdag.pipeline.task_queue.file_ts", side_effect=_file_ts):
            api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
        orders = list(queue.glob("*-claude-order-*.md"))
        assert len(orders) == 1
        assert orders[0].name.startswith(expected)

    def test_submit_file_ts_defaults_to_machine_timezone(self, tmp_path, monkeypatch):
        import os
        import time
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from ghdag.io.audit import file_ts as audit_file_ts
        from ghdag.pipeline.order import InlineOrderBuilder
        from ghdag.pipeline.task_queue import TaskQueue

        old_tz = os.environ.get("TZ")
        monkeypatch.setenv("TZ", "Pacific/Auckland")
        time.tzset()
        try:
            queue = tmp_path / "queue"
            queue.mkdir()
            exec_jsonl = tmp_path / "exec.jsonl"
            exec_jsonl.write_text("", encoding="utf-8")
            fixed = datetime(2024, 7, 4, 16, 0, 0, tzinfo=ZoneInfo("UTC"))
            expected = audit_file_ts(None, now=fixed)

            def _file_ts(tz_name: str | None) -> str:
                return audit_file_ts(tz_name, now=fixed)

            api = TaskQueue(
                state_dir=tmp_path / "state",
                exec_jsonl_path=exec_jsonl,
                order_builder=InlineOrderBuilder(),
                queue_dir=str(queue),
            )
            steps = [StepConfig(template="run", engine="claude", model="claude-sonnet-4-6")]
            with patch("ghdag.pipeline.task_queue.file_ts", side_effect=_file_ts):
                api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
            orders = list(queue.glob("*-claude-order-*.md"))
            assert len(orders) == 1
            assert orders[0].name.startswith(expected)
        finally:
            if old_tz is None:
                monkeypatch.delenv("TZ", raising=False)
            else:
                monkeypatch.setenv("TZ", old_tz)
            time.tzset()


def _shell(step_id: str, *depends: str, redo: RedoConfig | None = None) -> StepConfig:
    return StepConfig(
        id=step_id, template=step_id, engine="shell", depends=list(depends), redo=redo
    )


class TestRedoRangeValidation:
    """Refs #9995 — redo ranges are checked with the step dependencies."""

    @pytest.mark.parametrize(
        "steps",
        [
            pytest.param(
                [_shell("a"), _shell("b"), _shell("check", "b", redo=RedoConfig("a", 1))],
                id="from-not-an-ancestor",
            ),
            pytest.param(
                [_shell("a"), _shell("check", "a", redo=RedoConfig("missing", 1))],
                id="from-unknown",
            ),
            pytest.param(
                [_shell("a"), _shell("check", "a", redo=RedoConfig("check", 1))],
                id="from-is-the-check-step",
            ),
            pytest.param(
                [
                    _shell("a"),
                    _shell("b", "a"),
                    _shell("c1", "b", redo=RedoConfig("a", 1)),
                    _shell("c2", "c1", redo=RedoConfig("b", 1)),
                ],
                id="overlapping-ranges",
            ),
            pytest.param(
                [
                    _shell("a"),
                    _shell("b", "a"),
                    _shell("check", "b", redo=RedoConfig("a", 1)),
                    _shell("side", "a"),
                ],
                id="side-branch",
            ),
            pytest.param(
                [
                    _shell("a"),
                    _shell("b", "a"),
                    _shell("check", "b", redo=RedoConfig("a", 1)),
                    _shell("side", "b"),
                    _shell("after", "side", "check"),
                ],
                id="side-branch-joined-later",
            ),
        ],
    )
    def test_invalid_redo_is_rejected(self, steps):
        with pytest.raises(DependencyError) as exc:
            validate_depends(steps)
        assert exc.value.code == "STEP_REDO_INVALID"

    @pytest.mark.parametrize(
        "steps",
        [
            pytest.param(
                [
                    _shell("a"),
                    _shell("c1", "a", redo=RedoConfig("a", 1)),
                    _shell("b", "c1"),
                    _shell("c2", "b", redo=RedoConfig("a", 1)),
                ],
                id="nested-ranges",
            ),
            pytest.param(
                [
                    _shell("a"),
                    _shell("b", "a"),
                    _shell("check", "b", redo=RedoConfig("a", 2)),
                    _shell("after", "b", "check"),
                ],
                id="later-step-depends-on-range-and-check",
            ),
            pytest.param(
                [
                    _shell("prep"),
                    _shell("a", "prep"),
                    _shell("check", "a", redo=RedoConfig("a", 1)),
                    _shell("other", "prep"),
                ],
                id="input-before-the-range-shared",
            ),
        ],
    )
    def test_valid_redo_passes(self, steps):
        validate_depends(steps)

    def test_range_lists_from_step_to_check_step_in_step_order(self):
        steps = [
            _shell("prep"),
            _shell("a", "prep"),
            _shell("x", "a"),
            _shell("y", "a"),
            _shell("check", "y", "x", "prep", redo=RedoConfig("a", 1)),
            _shell("after", "check"),
        ]
        assert redo_range(steps, 4) == [1, 2, 3, 4]


class TestRedoAnnotationOnEnqueue:
    """Refs #9995 — the check step's exec record carries annotations.redo."""

    def test_check_step_record_has_max_and_range_others_have_none(self):
        import json as _json

        api, _, _ = _make_api()
        steps = [
            _shell("prep"),
            _shell("a", "prep"),
            _shell("b", "a"),
            _shell("check", "b", redo=RedoConfig("a", 2)),
            _shell("after", "check"),
        ]
        records = [
            _json.loads(line)
            for line in api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
        ]
        uuids = [r["uuid"] for r in records]

        assert records[3]["annotations"]["redo"] == {
            "max": 2,
            "range": [uuids[1], uuids[2], uuids[3]],
        }
        for record in records[:3] + records[4:]:
            assert "redo" not in record["annotations"]

    def test_invalid_redo_is_rejected_before_anything_is_queued(self):
        api, _, _ = _make_api()
        steps = [_shell("a"), _shell("check", redo=RedoConfig("a", 1))]
        with pytest.raises(DependencyError) as exc:
            api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
        assert exc.value.code == "STEP_REDO_INVALID"


def test_external_resume_uuid_is_copied_to_annotations():
    """Refs #10306 AC1 — resume_from_task becomes annotations.resume_from_uuid."""
    import json as _json

    parent_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    api, _, _ = _make_api()
    steps = [
        StepConfig(
            template="t",
            model="m",
            resume_from_task=parent_uuid,
            resume_required=True,
        ),
    ]
    records = [
        _json.loads(line)
        for line in api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
    ]
    annotations = records[0]["annotations"]
    assert annotations["resume_from_uuid"] == parent_uuid
    assert annotations["resume_required"] == "true"


def test_python_resume_sources_are_mutually_exclusive():
    """Refs #10306 AC3 — Python API rejects both resume sources."""
    api, _, _ = _make_api()
    steps = [
        StepConfig(id="a", template="t", model="m"),
        StepConfig(
            id="b",
            template="t",
            model="m",
            depends=["a"],
            resume_from="a",
            resume_from_task="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        ),
    ]
    with pytest.raises(DependencyError) as exc_info:
        api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
    assert exc_info.value.code == "STEP_RESUME_FROM_INVALID"
