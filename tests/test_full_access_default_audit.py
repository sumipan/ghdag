"""A record queued without a permission is marked, warned about and listed in the audit log."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from ghdag.core.capabilities import DANGEROUS_FULL_ACCESS, PERMISSIONS
from ghdag.core.command import get_command_adapter, render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.workflow import StepConfig
from ghdag.io import exec_jsonl
from ghdag.io.audit import AuditContext
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue

LOGGER = "ghdag.io.exec_jsonl"


@pytest.fixture
def queue(tmp_path: Path) -> TaskQueue:
    (tmp_path / "queue").mkdir()
    return TaskQueue(
        tmp_path / "state",
        tmp_path / "exec.jsonl",
        order_builder=InlineOrderBuilder(),
        queue_dir=str(tmp_path / "queue"),
    )


def _build(engine: str, uuid: str, **kw) -> dict:
    return get_command_adapter(engine).build_exec_record(
        uuid=uuid, order_path="/tmp/order.md", result_path=None,
        model="sonnet", depends=[], **kw,
    )


def _audit(tmp_path: Path) -> list[dict]:
    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    recs = [json.loads(x) for x in lines if x.strip()]
    return [r for r in recs if r["event_type"] == "task_enqueued"]


def _warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


def test_default_permission_is_marked_warned_and_audited(queue, tmp_path, caplog):
    rec = _build("claude", "u-marked")
    assert rec["annotations"] == {"full_access_default_applied": True}
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue.enqueue_records([rec])
    warns = _warnings(caplog)
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert "u-marked" in msg and "claude" in msg
    lines = _audit(tmp_path)
    assert len(lines) == 1
    assert lines[0]["full_access_default_uuids"] == ["u-marked"]


def test_command_is_unchanged():
    rec = _build("claude", "u1")
    expected = render_exec_command(
        ENGINE_SPECS["claude"], order_path="/tmp/order.md", model="sonnet",
        prompt=None, permission=None,
    )
    assert rec["command"] == expected
    assert "--dangerously-skip-permissions" in rec["command"]


@pytest.mark.parametrize("permission", [PERMISSIONS["text_only"], DANGEROUS_FULL_ACCESS])
def test_explicit_permission_is_not_marked(queue, tmp_path, caplog, permission):
    rec = _build("claude", "u-explicit", permission=permission)
    assert rec["annotations"] == {}
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue.enqueue_records([rec])
    assert _warnings(caplog) == []
    assert "full_access_default_uuids" not in _audit(tmp_path)[0]


def test_shell_without_permission_is_not_marked(queue, tmp_path, caplog):
    rec = _build("shell", "u-shell")
    assert rec["annotations"] == {}
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue.enqueue_records([rec])
    assert _warnings(caplog) == []
    assert "full_access_default_uuids" not in _audit(tmp_path)[0]


def test_enqueue_step_without_permission_uses_text_only(queue, tmp_path, caplog):
    step = StepConfig(template="hello", id="a", model="sonnet")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue.enqueue(
            [step], {}, audit_context=AuditContext(),
        )
    rec = json.loads((tmp_path / "exec.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert rec["annotations"]["safe_default_preset"] == "text_only"
    line = _audit(tmp_path)[0]
    assert rec["uuid"] in line["default_permission_uuids"]
    assert "full_access_default_uuids" not in line
    assert _warnings(caplog) == []


def test_batch_lists_only_marked_record(queue, tmp_path, caplog):
    marked = _build("claude", "u-marked")
    safe = _build("claude", "u-safe", permission=PERMISSIONS["text_only"])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue.enqueue_records([marked, safe])
    assert len(_warnings(caplog)) == 1
    assert _audit(tmp_path)[0]["full_access_default_uuids"] == ["u-marked"]


def test_no_warning_when_append_raises(queue, caplog):
    queue.enqueue_records([_build("claude", "u-dup")])
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        with pytest.raises(exec_jsonl.DuplicateTaskError):
            queue.enqueue_records([_build("claude", "u-dup")])
    assert _warnings(caplog) == []
