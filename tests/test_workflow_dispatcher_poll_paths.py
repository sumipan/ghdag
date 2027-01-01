"""WorkflowDispatcher failure isolation, rate-limit observation and burst warning.

Real dispatcher, loader, TaskQueue and files under tmp_path. Only the GitHub
boundary is scripted, through small LocalForge subclasses.

Repeat check (the tests must not depend on timing or on other tests):

    for i in $(seq 20); do python -m pytest -q -p no:randomly tests/test_workflow_dispatcher_poll_paths.py || break; done
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from ghdag.core.exceptions import RateLimitError
from ghdag.forge.local import LocalForge
from ghdag.io.audit import append_audit_record, now_ts
from ghdag.pipeline.llm_pipeline import build_order_builders
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.dispatcher import WorkflowDispatcher
from ghdag.workflow.loader import load_workflows

WF = """name: wf
template_dir: templates
polling_interval: {interval}
triggers:
  - label: "p:a-ready"
    handler: h
nonterminal_closed:
  terminal_labels: ["p:done"]
  trigger: "{trigger}"
  action: {action}
handlers:
  h:
    steps:
      - id: s
        template: s
        engine: shell
"""


class ScriptedForge(LocalForge):
    """LocalForge with scripted failures and rate-limit headers."""

    def __init__(self, root):
        super().__init__(root)
        self.rate_limits: list[dict] = []
        self.open_errors: list[Exception | None] = []
        self.closed_errors: list[Exception | None] = []
        self.label_errors: dict[int, Exception] = {}
        self.comments_fail: set[int] = set()
        self.reopen_fail: set[int] = set()
        self.comment_fail: set[int] = set()

    def get_last_rate_limit(self):
        return self.rate_limits.pop(0) if self.rate_limits else None

    def list_all_issues(self, state="open"):
        script = self.open_errors if state == "open" else self.closed_errors
        err = script.pop(0) if script else None
        if err is not None:
            raise err
        return super().list_all_issues(state)

    def update_label(self, number, remove, add):
        if number in self.label_errors:
            raise self.label_errors[number]
        return super().update_label(number, remove, add)

    def get_issue_comments(self, number):
        if number in self.comments_fail:
            raise RuntimeError("comments unavailable")
        return super().get_issue_comments(number)

    def reopen_issue(self, number):
        if number in self.reopen_fail:
            raise RuntimeError("reopen failed")
        return super().reopen_issue(number)

    def issue_comment(self, number, body):
        if number in self.comment_fail:
            raise RuntimeError("comment failed")
        return super().issue_comment(number, body)


@pytest.fixture(autouse=True)
def _no_leaked_threads() -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    leaked = []
    for t in threading.enumerate():
        if t in before:
            continue
        t.join(timeout=1)
        if t.is_alive():
            leaked.append(t.name)
    assert not leaked, f"threads still alive after test: {leaked}"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("GHDAG_QUOTA_VIEW",):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "queue").mkdir()
    sleeps: list[float] = []
    # Patch only the dispatcher module's own `time` name; the shared `time`
    # module (and so every other thread's sleep) stays untouched.
    monkeypatch.setattr(
        "ghdag.workflow.dispatcher.time",
        SimpleNamespace(sleep=sleeps.append, time=time.time),
    )

    def build(*, interval=0, action="reopen", trigger="p:a-ready", forges=None):
        d = tmp_path / "workflows" / "wf"
        (d / "templates").mkdir(parents=True, exist_ok=True)
        (d / "templates" / "s.md").write_text("true\n", encoding="utf-8")
        (d / "workflow.yml").write_text(
            WF.format(interval=interval, action=action, trigger=trigger),
            encoding="utf-8",
        )
        forge = ScriptedForge(tmp_path / "forge")
        workflows = load_workflows(tmp_path / "workflows")
        queue = TaskQueue(
            tmp_path / "state",
            tmp_path / "exec.jsonl",
            queue_dir=str(tmp_path / "queue"),
            order_builders=build_order_builders(workflows),
        )
        disp = WorkflowDispatcher(
            workflows,
            forges(forge) if forges else forge,
            queue,
            queue_dir=str(tmp_path / "queue"),
            pause_file=tmp_path / "pause",
            workflows_dir=tmp_path / "workflows",
        )
        return SimpleNamespace(disp=disp, forge=forge)

    return SimpleNamespace(
        build=build,
        sleeps=sleeps,
        exec=tmp_path / "exec.jsonl",
        audit=tmp_path / "queue" / "audit.jsonl",
    )


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def keys(env):
    return [r.get("idempotency_key") for r in read_jsonl(env.exec)]


def audit_events(env, kind):
    return [r for r in read_jsonl(env.audit) if r.get("event_type") == kind]


def ready(forge):
    return forge.issue_create("t", "b", labels=["p:a-ready"])


def closed_ready(forge):
    n = ready(forge)
    forge.issue_close(n)
    return n


def state(forge, n):
    return forge.issue_get(n)["state"]


# 1
def test_repeated_loop_enqueues_issue_once(env):
    b = env.build()
    n = ready(b.forge)
    b.disp.run(max_iterations=2)
    assert keys(env) == [f"wf:h:{n}"]


# 2
def test_closed_scan_continues_after_comments_read_failure(env):
    b = env.build()
    first, second = closed_ready(b.forge), closed_ready(b.forge)
    b.forge.comments_fail.add(first)
    b.disp.poll_once()
    assert state(b.forge, first) == "closed"
    assert state(b.forge, second) == "open"


def test_closed_scan_reopen_failure_leaves_issue_closed(env):
    b = env.build()
    first, second = closed_ready(b.forge), closed_ready(b.forge)
    b.forge.reopen_fail.add(first)
    assert b.disp.poll_once() == []
    assert state(b.forge, first) == "closed"
    assert state(b.forge, second) == "open"


def test_closed_scan_trigger_comment_failure_yields_no_match(env):
    b = env.build(action="trigger")
    first, second = closed_ready(b.forge), closed_ready(b.forge)
    b.forge.comment_fail.add(first)
    assert [m["issue"] for m in b.disp.poll_once()] == [second]


def test_closed_scan_unknown_trigger_label_yields_no_match(env):
    b = env.build(action="trigger", trigger="p:missing-ready")
    n = closed_ready(b.forge)
    assert b.disp.poll_once() == []
    assert b.forge.get_issue_comments(n) == []


# 3
def test_loop_survives_open_listing_failures(env):
    b = env.build()
    n = ready(b.forge)
    b.forge.open_errors = [RuntimeError("boom"), RateLimitError("slow down"), None]
    b.disp.run(max_iterations=3)
    assert keys(env) == [f"wf:h:{n}"]


def test_closed_listing_failure_does_not_block_open_dispatch(env):
    b = env.build()
    n = ready(b.forge)
    b.forge.closed_errors = [RuntimeError("boom")]
    b.disp.run(max_iterations=1)
    assert keys(env) == [f"wf:h:{n}"]


def test_future_reset_skips_following_iterations(env):
    b = env.build()
    ready(b.forge)
    reset = int(time.time()) + 3600
    b.forge.open_errors = [RateLimitError("limited", reset_at=reset)]
    b.disp.run(max_iterations=3)
    assert keys(env) == []


def test_poll_resumes_after_reset_time_passed(env):
    b = env.build()
    n = ready(b.forge)
    past = int(time.time()) - 1
    b.forge.open_errors = [RateLimitError("limited", reset_at=past)]
    b.disp.run(max_iterations=1)
    assert keys(env) == []
    b.disp.run(max_iterations=1)
    assert keys(env) == [f"wf:h:{n}"]


def test_dispatch_rate_limit_without_reset_continues_with_next_issue(env):
    b = env.build()
    first, second = ready(b.forge), ready(b.forge)
    b.forge.label_errors[first] = RateLimitError("limited")
    b.disp.run(max_iterations=1)
    assert f"wf:h:{second}" in keys(env)
    failed = audit_events(env, "dispatcher_dispatch_failed")
    assert [r["issue_number"] for r in failed] == [first]


def test_dispatch_rate_limit_with_reset_stops_remaining_dispatches(env):
    b = env.build()
    first, second = ready(b.forge), ready(b.forge)
    reset = int(time.time()) + 3600
    b.forge.label_errors[first] = RateLimitError("limited", reset_at=reset)
    b.disp.run(max_iterations=1)
    assert f"wf:h:{second}" not in keys(env)
    failed = audit_events(env, "dispatcher_dispatch_failed")
    assert [r["issue_number"] for r in failed] == [first]


def test_failing_first_client_does_not_hide_second_client_issues(env, tmp_path):
    second_forge = ScriptedForge(tmp_path / "forge2")
    n = ready(second_forge)
    b = env.build(forges=lambda f: [f, second_forge])
    b.forge.open_errors = [RuntimeError("boom")]
    matches = b.disp.poll_once()
    assert [m["issue"] for m in matches] == [n]


# 4
def test_rate_limit_is_recorded_and_drives_interval(env):
    b = env.build(interval=1)
    reset = int(time.time()) + 100
    b.forge.rate_limits = [
        {"remaining": 5, "limit": 5000, "reset": reset, "used": 4995},
        {"remaining": 5000, "limit": 5000, "reset": reset, "used": 0},
        {"remaining": 5000, "limit": 5000, "reset": reset, "used": 0},
    ]
    b.disp.run(max_iterations=3)
    records = audit_events(env, "github_rate_limit")
    assert [r["remaining"] for r in records] == [5, 5000, 5000]
    assert env.sleeps == [2, 1]


def test_rate_limit_without_reset_writes_no_record(env):
    b = env.build()
    b.forge.rate_limits = [{"remaining": 5, "limit": 5000}]
    b.disp.run(max_iterations=1)
    assert audit_events(env, "github_rate_limit") == []


def test_rate_limited_open_listing_logs_info_only(env, caplog):
    b = env.build()
    ready(b.forge)
    b.forge.open_errors = [RateLimitError("slow down")]
    with caplog.at_level(logging.DEBUG, logger="ghdag.workflow.dispatcher"):
        b.disp.poll_once()
    recs = [r for r in caplog.records if "list_all_issues(open) rate limited" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# 5
def test_correlation_burst_warns_once(env, caplog):
    b = env.build()
    for _ in range(12):
        append_audit_record(
            env.audit,
            {
                "event_type": "task_complete",
                "schema_version": 3,
                "timestamp": now_ts(),
                "correlation_id": "burst-cid",
            },
        )
    with caplog.at_level(logging.WARNING, logger="ghdag.workflow.dispatcher"):
        b.disp.run(max_iterations=3)
    warned = [r for r in caplog.records if "burst-cid" in r.getMessage()]
    assert len(warned) == 1
    assert audit_events(env, "correlation_burst") == []
