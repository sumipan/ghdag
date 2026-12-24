"""Real-runner behaviour of the skip_downstream reply-block signal."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid as uuid_mod
from pathlib import Path

import pytest

from ghdag.cleanup.orchestrator import cleanup_queue
from ghdag.cli.commands.run import _HookChain
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.engine import DagConfig, DagEngine
from ghdag.dag.hooks import DefaultHooks
from ghdag.io.done import done_failure_class
from ghdag.status import issue_status
from ghdag.ui.dashboard import aggregate_task_status

SKIP_FENCE = (
    "```ghdag\nstatus: ok\nskip_downstream: true\nreason: no new items to process\n```\n"
)
WORKFLOW = "wf"
HANDLER = "h"
ISSUE = 7
KEY = f"{WORKFLOW}:{HANDLER}:{ISSUE}"


class RecordingHooks(AuditHooks):
    def __init__(self, audit_path: Path | None = None) -> None:
        super().__init__(audit_path)
        self.calls: dict[str, list[tuple]] = {}

    def _record(self, name: str, *args) -> None:
        self.calls.setdefault(name, []).append(args)

    def started(self) -> set[str]:
        return {args[0] for args in self.calls.get("on_task_start", [])}

    def on_task_start(self, uuid, task):
        self._record("on_task_start", uuid)
        super().on_task_start(uuid, task)

    def on_task_success(self, uuid, task, metrics):
        self._record("on_task_success", uuid)
        super().on_task_success(uuid, task, metrics)

    def on_task_failure(self, uuid, task, returncode, stderr_text, metrics):
        self._record("on_task_failure", uuid)
        super().on_task_failure(uuid, task, returncode, stderr_text, metrics)

    def on_task_empty_result(self, uuid, task, stderr_text, metrics):
        self._record("on_task_empty_result", uuid)
        super().on_task_empty_result(uuid, task, stderr_text, metrics)

    def on_task_dep_failed(self, uuid, task, failed_dep):
        self._record("on_task_dep_failed", uuid, failed_dep)
        super().on_task_dep_failed(uuid, task, failed_dep)

    def on_task_skipped_by_upstream(self, uuid, task, source_uuid, reason):
        self._record("on_task_skipped_by_upstream", uuid, source_uuid, reason)
        super().on_task_skipped_by_upstream(uuid, task, source_uuid, reason)


class HooksWithoutSkipMethod:
    """A hooks object that lacks on_task_skipped_by_upstream."""

    def __init__(self) -> None:
        self._default = DefaultHooks()

    def __getattr__(self, name: str):
        if name == "on_task_skipped_by_upstream":
            raise AttributeError(name)
        return getattr(self._default, name)


class Queue:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.exec_jsonl = root / "exec.jsonl"
        self.done_dir = root / "done"
        self.audit = root / "audit.jsonl"
        self.records: list[dict] = []

    def result_path(self, uuid: str) -> Path:
        return self.root / f"20260101000000-shell-result-{uuid}.md"

    def add(
        self,
        name: str,
        *,
        depends: list[str] | None = None,
        body: str | None = "done\n",
        exit_code: int = 0,
        delay: float = 0.0,
    ) -> str:
        uuid = str(uuid_mod.uuid4())
        result = self.result_path(uuid)
        parts = []
        if delay:
            parts.append(f"sleep {delay}")
        if body is not None:
            src = self.root / f"{name}.body"
            src.write_text(body, encoding="utf-8")
            parts.append(f"cp {src} {result}")
        parts.append(f"exit {exit_code}")
        self.records.append(
            {
                "uuid": uuid,
                "command": " && ".join(parts),
                "depends": depends or [],
                "result_path": str(result),
                "idempotency_key": KEY,
                "annotations": {"step_name": name},
            }
        )
        return uuid

    def write(self) -> None:
        self.exec_jsonl.write_text(
            "".join(json.dumps(r) + "\n" for r in self.records), encoding="utf-8"
        )

    def marker(self, uuid: str) -> str | None:
        path = self.done_dir / uuid
        return path.read_text(encoding="utf-8") if path.exists() else None

    def run(self, hooks, timeout: float = 20.0) -> None:
        self.write()
        config = DagConfig(
            exec_jsonl_path=self.exec_jsonl,
            poll_interval=0.05,
            launch_stagger=0.0,
            audit_path=self.audit,
        )
        engine = DagEngine(config, hooks)
        thread = threading.Thread(target=engine.run, daemon=True)
        thread.start()
        uuids = [r["uuid"] for r in self.records]
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if all((self.done_dir / u).exists() for u in uuids):
                    break
                time.sleep(0.05)
        finally:
            engine._shutdown = True
            thread.join(timeout=10)
        missing = [u for u in uuids if not (self.done_dir / u).exists()]
        assert not missing, f"tasks without done marker: {missing}"

    def audit_events(self, event_type: str) -> list[dict]:
        if not self.audit.exists():
            return []
        events = [json.loads(line) for line in self.audit.read_text().splitlines() if line]
        return [e for e in events if e.get("event_type") == event_type]


@pytest.fixture
def queue(tmp_path: Path) -> Queue:
    return Queue(tmp_path)


def test_signal_skips_direct_and_transitive_dependents(queue: Queue) -> None:
    check = queue.add("check", body="nothing to do\n" + SKIP_FENCE)
    direct = queue.add("direct", depends=[check])
    transitive = queue.add("transitive", depends=[direct])
    other = queue.add("other")
    mixed = queue.add("mixed", depends=[direct, other])
    hooks = RecordingHooks(queue.audit)

    queue.run(hooks)

    skipped = {direct, transitive, mixed}
    assert queue.marker(check) == "0"
    assert queue.marker(other) == "0"
    for uuid in skipped:
        assert queue.marker(uuid) == "SKIPPED_BY_UPSTREAM"
        assert not queue.result_path(uuid).exists()
    assert hooks.started() == {check, other}
    assert {args[0] for args in hooks.calls["on_task_success"]} == {check, other}

    skip_calls = hooks.calls["on_task_skipped_by_upstream"]
    assert sorted(args[0] for args in skip_calls) == sorted(skipped)
    for _uuid, source, reason in skip_calls:
        assert source == check
        assert reason == "no new items to process"
    assert "on_task_failure" not in hooks.calls
    assert "on_task_dep_failed" not in hooks.calls

    events = queue.audit_events("task_skipped_by_upstream")
    assert sorted(e["uuid"] for e in events) == sorted(skipped)
    for event in events:
        assert event["source_uuid"] == check
        assert event["reason"] == "no new items to process"
        assert event["status"] == "skipped_by_upstream"
        assert event["failure_class"] is None
        assert event["correlation_id"] == KEY

    summary = aggregate_task_status(queue.audit)
    assert summary["by_status"].get("skipped_by_upstream") == len(skipped)


def test_issue_status_reports_only_success_and_skipped(queue: Queue) -> None:
    check = queue.add("check", body=SKIP_FENCE)
    a = queue.add("a", depends=[check])
    queue.add("b", depends=[a])
    hooks = RecordingHooks(queue.audit)

    queue.run(hooks)

    status = issue_status(
        ISSUE,
        handler=HANDLER,
        workflow=WORKFLOW,
        exec_jsonl_path=queue.exec_jsonl,
        state_dir=queue.root,
        done_dir=queue.done_dir,
        audit_path=queue.audit,
    )
    by_name = {s.step_name: s for s in status.steps}
    assert by_name["check"].status == "success"
    assert by_name["a"].status == "skipped"
    assert by_name["b"].status == "skipped"
    assert all(s.failure_class is None for s in status.steps)
    assert done_failure_class("SKIPPED_BY_UPSTREAM") is None
    assert "on_task_failure" not in hooks.calls
    assert "on_task_dep_failed" not in hooks.calls


def test_failed_dependency_wins_over_skip(queue: Queue) -> None:
    check = queue.add("check", body=SKIP_FENCE)
    skipped = queue.add("skipped", depends=[check])
    late_fail = queue.add("late_fail", body=None, exit_code=1, delay=0.6)
    with_signal = queue.add("with_signal", depends=[check, late_fail])
    with_skipped = queue.add("with_skipped", depends=[skipped, late_fail])
    hooks = RecordingHooks(queue.audit)

    queue.run(hooks)

    assert queue.marker(skipped) == "SKIPPED_BY_UPSTREAM"
    assert queue.marker(late_fail) != "0"
    assert queue.marker(with_signal) == "DEP_FAILED"
    assert queue.marker(with_skipped) == "DEP_FAILED"
    assert [args[0] for args in hooks.calls["on_task_skipped_by_upstream"]] == [skipped]
    assert {args[0] for args in hooks.calls["on_task_dep_failed"]} == {
        with_signal,
        with_skipped,
    }


def test_without_signal_success_chain_is_unchanged(queue: Queue) -> None:
    a = queue.add("a", body="plain\n```ghdag\nstatus: ok\n```\n")
    b = queue.add("b", depends=[a])
    c = queue.add("c", depends=[b])
    hooks = RecordingHooks(queue.audit)

    queue.run(hooks)

    assert [queue.marker(u) for u in (a, b, c)] == ["0", "0", "0"]
    assert hooks.started() == {a, b, c}
    assert "on_task_skipped_by_upstream" not in hooks.calls
    assert queue.audit_events("task_skipped_by_upstream") == []


def test_without_signal_failure_chain_gives_dep_failed(queue: Queue) -> None:
    a = queue.add("a", body=None, exit_code=1)
    b = queue.add("b", depends=[a])
    c = queue.add("c", depends=[b])
    hooks = RecordingHooks(queue.audit)

    queue.run(hooks)

    assert queue.marker(a) != "0"
    assert queue.marker(b) == "DEP_FAILED"
    assert queue.marker(c) == "DEP_FAILED"
    assert hooks.started() == {a}
    assert "on_task_skipped_by_upstream" not in hooks.calls


def test_hooks_without_method_used_directly(queue: Queue) -> None:
    check = queue.add("check", body=SKIP_FENCE)
    a = queue.add("a", depends=[check])

    queue.run(HooksWithoutSkipMethod())

    assert queue.marker(check) == "0"
    assert queue.marker(a) == "SKIPPED_BY_UPSTREAM"


def test_hooks_without_method_inside_hook_chain(queue: Queue) -> None:
    check = queue.add("check", body=SKIP_FENCE)
    a = queue.add("a", depends=[check])
    recorder = RecordingHooks(queue.audit)

    queue.run(_HookChain([HooksWithoutSkipMethod(), recorder]))

    assert queue.marker(a) == "SKIPPED_BY_UPSTREAM"
    assert recorder.calls["on_task_skipped_by_upstream"] == [
        (a, check, "no new items to process")
    ]
    assert len(queue.audit_events("task_skipped_by_upstream")) == 1


def _age(paths: list[Path], days: float) -> None:
    ts = time.time() - days * 86400
    for path in paths:
        os.utime(path, (ts, ts))


def test_cleanup_archives_run_with_skipped_tasks(queue: Queue, tmp_path: Path) -> None:
    check = queue.add("check", body=SKIP_FENCE)
    queue.add("a", depends=[check])
    queue.run(RecordingHooks(queue.audit))
    _age([queue.result_path(check)], days=2)

    result = cleanup_queue(
        queue.root,
        tmp_path / "archive",
        queue.done_dir,
        queue.exec_jsonl,
        cutoff_days=1,
        orphan_days=7,
    )

    assert result.archived_done == 1
    assert not queue.result_path(check).exists()


def test_cleanup_keeps_dep_failed_group(queue: Queue, tmp_path: Path) -> None:
    failing = queue.add("failing", body="partial\n", exit_code=1)
    queue.add("a", depends=[failing])
    queue.run(RecordingHooks(queue.audit))
    _age([queue.result_path(failing)], days=2)

    result = cleanup_queue(
        queue.root,
        tmp_path / "archive",
        queue.done_dir,
        queue.exec_jsonl,
        cutoff_days=1,
        orphan_days=7,
    )

    assert result.archived_done == 0
    assert queue.result_path(failing).exists()


def test_cleanup_detects_orphan_and_dead(tmp_path: Path) -> None:
    orphan = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    dead = "11111111-2222-3333-4444-555555555555"
    result_file = tmp_path / f"20260101000000-shell-result-{orphan}.md"
    result_file.write_text("orphan\n", encoding="utf-8")
    _age([result_file], days=10)
    rows = [
        {
            "uuid": orphan,
            "command": "true",
            "depends": [],
            "result_path": str(result_file),
            "idempotency_key": "wf:h:7",
        },
        {
            "uuid": dead,
            "command": "true",
            "depends": [],
            "result_path": str(tmp_path / "missing.md"),
            "idempotency_key": "wf:h:7",
        },
    ]
    exec_jsonl = tmp_path / "exec.jsonl"
    exec_jsonl.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    done_dir = tmp_path / "done"
    done_dir.mkdir()
    result = cleanup_queue(
        tmp_path,
        tmp_path / "archive",
        done_dir,
        exec_jsonl,
        cutoff_days=1,
        orphan_days=7,
        auto_repair=False,
    )
    assert result.detections == [
        f"[cleanup] ORPHAN detected: uuid={orphan}, files=['result'], age=10d (use --auto-repair to fix)",
        f"[cleanup] DEAD_ENTRY detected: uuid={dead} (use --auto-repair to fix)",
    ]
    assert result.detected_orphan == 1 and result.detected_dead == 1
