"""Tests for nonterminal_closed detection in WorkflowDispatcher — Issue #2870.

Updated for #3070: poll uses list_all_issues batch fetch + local label filter.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ghdag.core.models.workflow import (
    HandlerConfig,
    NonterminalClosedConfig,
    StepConfig,
    TriggerConfig,
    WorkflowConfig,
)
from ghdag.core.ports.forge import ForgePort
from ghdag.forge.local import LocalForge
from ghdag.github_client import GitHubClient
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.dispatcher import WorkflowDispatcher
from ghdag.workflow.loader import _parse


def _local_forge(tmp_path: Path) -> LocalForge:
    root = tmp_path / "forge"
    root.mkdir()
    subprocess.run(
        "git init && git config user.email disp@test && git config user.name disp "
        "&& printf init > README && git add README && git commit -m init && git branch -M main",
        cwd=root,
        shell=True,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return LocalForge(root, repo="local/test")


def _make_workflow(
    *,
    triggers: list[str] | None = None,
    nonterminal_closed: NonterminalClosedConfig | None = None,
    handler_name: str = "impl",
) -> WorkflowConfig:
    trigger_labels = triggers or ["host:develop-done"]
    return WorkflowConfig(
        name="host",
        triggers=[
            TriggerConfig(label=lb, handler=handler_name if lb.endswith("done") else "merge")
            for lb in trigger_labels
        ]
        if len(trigger_labels) > 1
        else [TriggerConfig(label=trigger_labels[0], handler=handler_name)],
        handlers={
            handler_name: HandlerConfig(
                steps=[StepConfig(template="impl", model="claude-opus-4-6")],
            ),
            "merge": HandlerConfig(
                steps=[StepConfig(template="merge", model="claude-opus-4-6")],
            ),
        },
        polling_interval=30,
        nonterminal_closed=nonterminal_closed,
    )


def _make_dispatcher(workflow: WorkflowConfig, forge: LocalForge, tmp_path: Path):
    order_builder = MagicMock()
    order_builder.build_order.return_value = "order content"
    task_queue = MagicMock(spec=TaskQueue)
    task_queue.check_idempotency.return_value = True
    task_queue.get_generation.return_value = 0
    task_queue.order_builder_for.return_value = order_builder
    task_queue.enqueue.return_value = ['{"uuid": "u"}']
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    dispatcher = WorkflowDispatcher(
        workflows=[workflow],
        github_client=forge,
        task_queue=task_queue,
        queue_dir=str(queue_dir),
    )
    dispatcher._write_design_md = MagicMock()
    return dispatcher, forge, task_queue


def _comment_bodies(forge: LocalForge, issue_number: int) -> list[str]:
    return [c["body"] for c in forge.get_issue_comments(issue_number)]


class TestReopenAction:
    def test_closed_nonterminal_issue_is_reopened(self, tmp_path: Path):
        config = NonterminalClosedConfig(
            action="reopen",
            terminal_labels=["host:merge-done", "host:rejected"],
        )
        workflow = _make_workflow(nonterminal_closed=config)
        forge = _local_forge(tmp_path)
        issue_no = forge.issue_create(
            title="closed develop",
            body="body",
            labels=["host:develop-done"],
        )
        forge.issue_close(issue_no)

        dispatcher, forge, _ = _make_dispatcher(workflow, forge, tmp_path)
        results = dispatcher.poll_once()

        assert forge.issue_get(issue_no, fields=["state"])["state"].lower() == "open"
        marker = f"<!-- ghdag:nonterminal_closed:reopen:{issue_no} -->"
        assert any(marker in body for body in _comment_bodies(forge, issue_no))
        assert results == []


class TestIdempotency:
    def test_marker_prevents_duplicate_reopen(self, tmp_path: Path):
        config = NonterminalClosedConfig(
            action="reopen",
            terminal_labels=["host:merge-done"],
        )
        workflow = _make_workflow(nonterminal_closed=config)
        forge = _local_forge(tmp_path)
        issue_no = forge.issue_create(
            title="closed develop",
            body="body",
            labels=["host:develop-done"],
        )
        forge.issue_close(issue_no)
        forge.issue_comment(
            issue_no,
            f"<!-- ghdag:nonterminal_closed:reopen:{issue_no} -->",
        )

        dispatcher, forge, _ = _make_dispatcher(workflow, forge, tmp_path)
        dispatcher.poll_once()
        dispatcher.poll_once()

        assert forge.issue_get(issue_no, fields=["state"])["state"].lower() == "closed"


class TestTriggerAction:
    def test_trigger_action_dispatches_handler_while_issue_stays_closed(self, tmp_path: Path):
        config = NonterminalClosedConfig(
            action="trigger",
            trigger="host:merge-ready",
            terminal_labels=["host:merge-done"],
        )
        workflow = _make_workflow(
            triggers=["host:develop-done", "host:merge-ready"],
            nonterminal_closed=config,
        )
        forge = _local_forge(tmp_path)
        issue_no = forge.issue_create(
            title="closed develop",
            body="body",
            labels=["host:develop-done"],
        )
        forge.issue_close(issue_no)

        dispatcher, forge, _ = _make_dispatcher(workflow, forge, tmp_path)
        matches = dispatcher.poll_once()

        assert len(matches) == 1
        assert matches[0]["issue"] == issue_no
        assert matches[0]["handler"] == "merge"
        assert matches[0]["_trigger"].label == "host:merge-ready"
        assert forge.issue_get(issue_no, fields=["state"])["state"].lower() == "closed"
        marker = f"<!-- ghdag:nonterminal_closed:trigger:{issue_no} -->"
        assert any(marker in body for body in _comment_bodies(forge, issue_no))

        result = dispatcher.dispatch(
            matches[0]["_issue_data"],
            matches[0]["_workflow"],
            matches[0]["_handler"],
            trigger=matches[0]["_trigger"],
            trigger_rank=matches[0]["_trigger_rank"],
            github=forge,
        )
        assert result.status == "dispatched"


class TestLoaderParse:
    def test_parse_nonterminal_closed(self):
        data = {
            "name": "host",
            "triggers": [{"label": "host:develop-done", "handler": "impl"}],
            "handlers": {
                "impl": {"steps": [{"template": "impl", "model": "claude-opus-4-6"}]},
            },
            "nonterminal_closed": {
                "action": "reopen",
                "terminal_labels": ["host:merge-done"],
            },
        }
        config = _parse(data)
        assert config.nonterminal_closed is not None
        assert config.nonterminal_closed.action == "reopen"
        assert config.nonterminal_closed.terminal_labels == ["host:merge-done"]
        assert config.nonterminal_closed.trigger is None


class TestReopenIssue:
    def test_github_client_reopen_issue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = GitHubClient(token="token", repo="owner/repo")
        captured: dict[str, object] = {}

        def fake_request(method, path, **kwargs):
            captured["method"] = method
            captured["path"] = path
            captured["body"] = kwargs.get("body")
            return {}

        monkeypatch.setattr(client, "_request", fake_request)
        client.reopen_issue(123)
        assert captured["method"] == "PATCH"
        assert captured["path"].endswith("/issues/123")
        assert captured["body"] == {"state": "open"}

    def test_github_client_satisfies_reopen_issue_port(self) -> None:
        client = GitHubClient(token="token", repo="owner/repo")
        assert hasattr(client, "reopen_issue")
        assert isinstance(client, ForgePort)
