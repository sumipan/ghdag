"""workflow/dispatcher.py — WorkflowDispatcher: polling + event matching + exec.jsonl enqueue"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from ghdag.core.exceptions import ConfigError, RateLimitError
from ghdag.core.models.workflow import (
    DispatchResult,
    HandlerConfig,
    StepConfig,
    TriggerConfig,
    WorkflowConfig,
)
from ghdag.core.ports.forge import ForgePort
from ghdag.core.timefmt import record_epoch
from ghdag.io.audit import (
    AuditContext,
    append_audit_record,
    now_ts,
    write_rate_limit_audit,
)
from ghdag.io.audit_query import detect_correlation_bursts
from ghdag.io.redact import redact_text
from ghdag.pipeline.llm_pipeline import build_order_builders
from ghdag.pipeline.order import OrderBuilder
from ghdag.pipeline.state import build_idempotency_key
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.loader import (
    collect_workflows,
    report_load_failures,
    workflow_file_paths,
)
from ghdag.workflow.render import build_live_trampoline


class _LiveRenderOrderBuilder:
    """Wrap an OrderBuilder so ``render: live`` steps emit a trampoline order."""

    def __init__(
        self,
        inner: OrderBuilder,
        *,
        template_dir: Path,
        live_templates: set[str],
    ) -> None:
        self._inner = inner
        self._template_dir = template_dir
        self._live_templates = live_templates

    def build_order(self, step_id: str, context: dict[str, str]) -> str:
        if step_id not in self._live_templates:
            return self._inner.build_order(step_id, context)
        template_path = (self._template_dir / f"{step_id}.md").resolve()
        return build_live_trampoline(template_path, context)

_READY_LABEL_RE = re.compile(r"^(.+)([-:])ready$")

logger = logging.getLogger(__name__)

_RATE_LIMIT_THRESHOLD = 100
_BURST_WINDOW_SEC = 600
_BURST_THRESHOLD = 10
_BURST_COOLDOWN_SEC = 3600
_PAUSE_REASON_MAX_CHARS = 500
_CONTEXT_HOOK_STDERR_TAIL = 500


_CONTEXT_HOOK_HINT = "context_hook must exit 0 and print one flat JSON object"


class ContextHookError(ConfigError):
    """Raised when a handler context_hook fails (non-zero exit or invalid stdout)."""

    code = "CONTEXT_HOOK_FAILED"


class WorkflowDispatcher:
    """Watch GitHub Issues in a polling loop, detect Issues matching trigger conditions, and
    run the corresponding handler via exec.jsonl.
    """

    def __init__(
        self,
        workflows: list[WorkflowConfig],
        github_client: ForgePort | list[ForgePort],
        task_queue: TaskQueue,
        queue_dir: str = "queue",
        pause_file: str | Path | None = None,
        workflows_dir: Path | None = None,
    ):
        self._workflows = workflows
        # Accept both a single client and a list of clients.
        # When watching multiple repos, pass one client per repository.
        if isinstance(github_client, (list, tuple)):
            self._githubs: list[ForgePort] = list(github_client)
        else:
            self._githubs = [github_client]
        self._task_queue = task_queue
        self._queue_dir = queue_dir
        self._burst_warned: dict[str, float] = {}
        self._pause_file = Path(pause_file) if pause_file is not None else None
        self._paused = False
        self._base_polling_interval = (
            self._workflows[0].polling_interval if self._workflows else 30
        )
        self._current_polling_interval = self._base_polling_interval
        self._workflows_dir = Path(workflows_dir) if workflows_dir is not None else None
        if self._workflows_dir is not None and self._workflows_dir.exists():
            self._workflows_by_path: dict[Path, WorkflowConfig] = dict(
                collect_workflows(self._workflows_dir).loaded
            )
        else:
            self._workflows_by_path = {}
        self._last_mtime: float = self._get_max_mtime()
        self._consecutive_failures: dict[tuple[int, str], int] = {}
        # Epoch seconds from RateLimitError.reset_at; polls are skipped until then.
        self._rate_limited_until: int | None = None

    def poll_once(self) -> list[dict]:
        """Run one poll. Return the list of matched Issues and actions.

        Fetch open Issues once per repository in bulk and evaluate trigger labels locally.
        If the bulk fetch fails, all triggers for that client are skipped.
        Individual exceptions during label filtering skip only that trigger (per-trigger isolation).

        Returns:
            [{"issue": <number>, "workflow": <name>, "handler": <name>, ...}, ...]
        """
        results: list[dict] = []
        for github in self._githubs:
            try:
                all_open = github.list_all_issues("open")
            except RateLimitError as exc:
                if exc.reset_at is None:
                    logger.info(
                        "poll_once: list_all_issues(open) rate limited (%s) — "
                        "skipping all triggers for this client",
                        exc,
                    )
                    continue
                if (
                    self._rate_limited_until is None
                    or exc.reset_at > self._rate_limited_until
                ):
                    self._rate_limited_until = exc.reset_at
                logger.info(
                    "rate limited: skip poll until %s",
                    record_epoch(self._rate_limited_until),
                )
                continue
            except Exception as exc:
                logger.warning(
                    "poll_once: list_all_issues(open) failed (%s: %s) — "
                    "skipping all triggers for this client"
                    "; check network access to GitHub and the token",
                    type(exc).__name__,
                    exc,
                )
                continue

            all_closed: list[dict] | None = None
            if any(wf.nonterminal_closed is not None for wf in self._workflows):
                try:
                    all_closed = github.list_all_issues("closed")
                except Exception as exc:
                    logger.warning(
                        "poll_once: list_all_issues(closed) failed (%s: %s) — "
                        "skipping nonterminal_closed scans for this client"
                        "; check network access to GitHub and the token",
                        type(exc).__name__,
                        exc,
                    )

            for workflow in self._workflows:
                for trigger_rank, trigger in enumerate(workflow.triggers):
                    handler_name = trigger.handler
                    if handler_name not in workflow.handlers:
                        continue
                    issues: list[dict] = []
                    for issue in all_open:
                        try:
                            label_names = {
                                lb["name"] for lb in issue.get("labels", [])
                            }
                            if trigger.label in label_names:
                                issues.append(issue)
                        except Exception as exc:
                            logger.warning(
                                "poll_once: trigger label=%r in workflow=%r failed "
                                "(%s: %s) — skipping this issue and continuing"
                                "; check the issue and the trigger in that workflow",
                                trigger.label,
                                workflow.name,
                                type(exc).__name__,
                                exc,
                            )
                            continue
                    handler = workflow.handlers[handler_name]
                    for issue in issues:
                        results.append(
                            {
                                "issue": issue["number"],
                                "workflow": workflow.name,
                                "handler": handler_name,
                                "_issue_data": issue,
                                "_workflow": workflow,
                                "_handler": handler,
                                "_trigger": trigger,
                                "_trigger_rank": trigger_rank,
                                "_github": github,
                            }
                        )
                if workflow.nonterminal_closed is not None and all_closed is not None:
                    self._poll_nonterminal_closed(github, workflow, results, all_closed)
        return results

    def dispatch(
        self,
        issue: dict,
        workflow: WorkflowConfig,
        handler: HandlerConfig,
        trigger: TriggerConfig | None = None,
        trigger_rank: int | None = None,
        github: ForgePort | None = None,
        *,
        redispatch: bool = False,
        redispatch_reason: str | None = None,
    ) -> DispatchResult:
        """Run a handler for an Issue.

        Args:
            issue: GitHub Issue dict
            workflow: WorkflowConfig
            handler: HandlerConfig
            trigger: the matching TriggerConfig (resolved from the workflow if omitted)
            trigger_rank: rank within the triggers list (resolved from the workflow if omitted)
            github: the client that fetched this Issue (the first client if omitted)
            redispatch: when True, bump the generation by 1 and start a new run
            redispatch_reason: reason for the redispatch (recorded in audit.jsonl)

        Returns:
            DispatchResult: status is "dispatched" | "skipped" | "reset"
        """
        github = github if github is not None else self._githubs[0]
        issue_number = issue["number"] if isinstance(issue, dict) else issue

        # Resolve trigger / trigger_rank
        if trigger is None or trigger_rank is None:
            trigger, trigger_rank = self._resolve_trigger(workflow, handler)

        # 1. Backward-transition guard
        current_running_rank = self._get_current_running_rank(issue, workflow)
        if current_running_rank is not None and trigger_rank <= current_running_rank:
            logger.info(
                "Backward transition blocked: issue #%d trigger_rank=%d running_rank=%d",
                issue_number, trigger_rank, current_running_rank,
            )
            return DispatchResult(status="skipped", reason="backward transition")

        # 2. reset handler
        if handler.type == "reset":
            if trigger is None:
                return DispatchResult(status="skipped", reason="no trigger for reset")
            self._handle_reset(issue, workflow, trigger, github)
            return DispatchResult(status="reset", reason="reset handler")

        # 3. Idempotency check
        handler_name = trigger.handler if trigger else ""
        generation = 0
        if redispatch:
            generation = self._task_queue.increment_generation(
                workflow.name, handler_name, issue_number,
            )
            reason = redispatch_reason if redispatch_reason else "(no reason)"
            self._append_redispatch_audit(
                workflow_name=workflow.name,
                handler_name=handler_name,
                issue_number=issue_number,
                generation=generation,
                reason=reason,
            )
        else:
            generation = self._task_queue.get_generation(
                workflow.name, handler_name, issue_number,
            )

        idempotency_key = build_idempotency_key(
            workflow.name, handler_name, issue_number, generation,
        )
        if not self._task_queue.check_idempotency(idempotency_key):
            logger.warning(
                "dispatch skipped (already dispatched) — issue=#%d, handler=%s, key=%s\n"
                "  → To retry failed steps: ghdag dag recover --issue %d --handler %s --dry-run\n"
                "  → To start a new run:    ghdag trigger --issue %d --handler %s --redispatch --reason \"...\"",
                issue_number,
                handler_name,
                idempotency_key,
                issue_number,
                handler_name,
                issue_number,
                handler_name,
            )
            return DispatchResult(status="skipped", reason="already dispatched")

        # 4. Fetch Issue context
        if handler.on_trigger and handler.on_trigger.issue_context:
            self._write_design_md(issue, github)

        # 4b. Run context_hook
        workflow_dir = workflow.template_dir
        base_context: dict[str, str] = {
            "issue_number": str(issue_number),
            "workflow_name": workflow.name,
            "handler_name": handler_name,
        }
        if handler.context_hook:
            base_context.update(
                self._run_context_hook(
                    handler.context_hook,
                    issue_number,
                    workflow_dir=workflow_dir,
                )
            )
        if workflow_dir is not None:
            base_context["workflow_dir"] = workflow_dir

        # 5. Enqueue to the pipeline (render: live passes the trampoline as an inline order)
        audit_ctx = AuditContext(source=workflow.name, correlation_id=idempotency_key)
        enqueue_metadata = (
            {"workflow_dir": workflow_dir} if workflow_dir is not None else None
        )
        exec_lines = self._submit_steps(
            workflow=workflow,
            steps=handler.steps,
            base_context=base_context,
            idempotency_key=idempotency_key,
            audit_ctx=audit_ctx,
            enqueue_metadata=enqueue_metadata,
        )

        # 6. Label transition (*-ready / *:ready -> *-running / *:running)
        if trigger:
            m = _READY_LABEL_RE.match(trigger.label)
            if m:
                running_label = f"{m.group(1)}{m.group(2)}running"
                github.update_label(issue_number, trigger.label, running_label)

        return DispatchResult(status="dispatched", exec_lines=exec_lines)

    def _submit_steps(
        self,
        *,
        workflow: WorkflowConfig,
        steps: list[StepConfig],
        base_context: dict[str, str],
        idempotency_key: str,
        audit_ctx: AuditContext,
        enqueue_metadata: dict[str, str] | None = None,
    ) -> list[str]:
        """Submit steps, wrapping the order builder when any step uses render: live."""
        live_templates = {s.template for s in steps if s.render == "live"}
        if not live_templates:
            return self._task_queue.enqueue(
                steps=steps,
                base_context=base_context,
                idempotency_key=idempotency_key,
                audit_context=audit_ctx,
                metadata=enqueue_metadata,
            )

        if workflow.template_dir is None:
            raise ConfigError(
                f"workflow {workflow.name!r} has no template_dir for live render; "
                "load via load_workflows",
                code="WORKFLOW_TEMPLATE_DIR_MISSING",
            )
        template_dir = Path(workflow.template_dir)
        inner = self._task_queue.order_builder_for(workflow.name)
        wrapped = _LiveRenderOrderBuilder(
            inner,
            template_dir=template_dir,
            live_templates=live_templates,
        )
        return self._task_queue.enqueue(
            steps=steps,
            base_context=base_context,
            idempotency_key=idempotency_key,
            audit_context=audit_ctx,
            order_builder=wrapped,
            metadata=enqueue_metadata,
        )

    def run(self, max_iterations: int | None = None) -> None:
        """Start the polling loop. max_iterations=None loops forever."""
        count = 0
        while max_iterations is None or count < max_iterations:
            if self._pause_file is not None and self._pause_file.exists():
                if not self._paused:
                    reason = self._read_pause_reason(self._pause_file)
                    logger.info("dispatcher paused: pause_file=%s", self._pause_file)
                    self._append_dispatcher_audit_event(
                        event="dispatcher_pause",
                        reason=reason,
                    )
                    self._paused = True
                count += 1
                if max_iterations is None or count < max_iterations:
                    time.sleep(self._current_polling_interval)
                continue

            if self._pause_file is not None and self._paused:
                logger.info("dispatcher resumed: pause_file removed: %s", self._pause_file)
                self._append_dispatcher_audit_event(
                    event="dispatcher_resume",
                    reason="pause file removed",
                )
                self._paused = False

            self._maybe_reload_workflows()

            if self._rate_limited_until is not None:
                if time.time() < self._rate_limited_until:
                    logger.info(
                        "rate limited: skip poll until %s",
                        record_epoch(self._rate_limited_until),
                    )
                    count += 1
                    if max_iterations is None or count < max_iterations:
                        time.sleep(self._current_polling_interval)
                    continue
                self._rate_limited_until = None

            matches = self.poll_once()
            self._observe_rate_limit()
            self._observe_correlation_burst()
            for match in matches:
                github = match.get("_github") or self._githubs[0]
                issue_number = match["_issue_data"].get("number", "?")
                handler_name = match.get("handler", "?")
                try:
                    self.dispatch(
                        match["_issue_data"],
                        match["_workflow"],
                        match["_handler"],
                        trigger=match["_trigger"],
                        trigger_rank=match["_trigger_rank"],
                        github=github,
                    )
                    if isinstance(issue_number, int):
                        self._consecutive_failures.pop((issue_number, handler_name), None)
                except RateLimitError as exc:
                    self._append_dispatch_failed_audit(issue_number, handler_name, exc)
                    if exc.reset_at is not None:
                        if (
                            self._rate_limited_until is None
                            or exc.reset_at > self._rate_limited_until
                        ):
                            self._rate_limited_until = exc.reset_at
                        logger.info(
                            "rate limited: skip poll until %s",
                            record_epoch(self._rate_limited_until),
                        )
                        break
                    logger.exception(
                        "dispatch failed: issue #%s handler=%s — skipping",
                        issue_number,
                        handler_name,
                    )
                except Exception as exc:
                    logger.exception(
                        "dispatch failed: issue #%s handler=%s — skipping",
                        issue_number,
                        handler_name,
                    )
                    self._append_dispatch_failed_audit(issue_number, handler_name, exc)
            count += 1
            if max_iterations is None or count < max_iterations:
                time.sleep(self._current_polling_interval)

    def _get_max_mtime(self) -> float:
        """Return max mtime of workflow definition files, or 0.0 if none."""
        if self._workflows_dir is None:
            return 0.0
        paths = workflow_file_paths(self._workflows_dir)
        if not paths:
            return 0.0
        return max(p.stat().st_mtime for p in paths)

    def _maybe_reload_workflows(self) -> None:
        """Reload workflows from disk if any workflow file mtime has changed."""
        if self._workflows_dir is None:
            return
        current_mtime = self._get_max_mtime()
        if current_mtime <= self._last_mtime:
            return
        self._last_mtime = current_mtime
        try:
            result = collect_workflows(self._workflows_dir)
        except Exception as exc:
            logger.warning(
                "workflow reload failed (%s: %s) — fix workflow files and retry",
                type(exc).__name__,
                exc,
            )
            return
        new_by_path = dict(result.loaded)
        for failure in result.failures:
            previous = self._workflows_by_path.get(failure.path)
            if previous is not None:
                new_by_path[failure.path] = previous
        report_load_failures(
            result.failures,
            Path(self._queue_dir) / "audit.jsonl",
            directory=self._workflows_dir,
        )
        self._workflows_by_path = new_by_path
        base = self._workflows_dir.resolve()
        self._workflows = [
            new_by_path[key]
            for path in workflow_file_paths(self._workflows_dir)
            if (key := base / path.relative_to(self._workflows_dir)) in new_by_path
        ]
        self._task_queue.set_order_builders(build_order_builders(self._workflows))
        logger.info("workflows reloaded from %s", self._workflows_dir)

    def _append_dispatch_failed_audit(
        self,
        issue_number: int | str,
        handler_name: str,
        exc: Exception,
    ) -> None:
        if isinstance(issue_number, int):
            key = (issue_number, handler_name)
            self._consecutive_failures[key] = self._consecutive_failures.get(key, 0) + 1
            count = self._consecutive_failures[key]
        else:
            count = 1
        audit_path = Path(self._queue_dir) / "audit.jsonl"
        record = {
            "timestamp": now_ts(),
            "schema_version": 1,
            "event_type": "dispatcher_dispatch_failed",
            "issue_number": issue_number,
            "handler": handler_name,
            "exception_class": type(exc).__name__,
            "exception_message": str(exc)[:200],
            "consecutive_failures": count,
        }
        try:
            append_audit_record(audit_path, record)
        except OSError:
            logger.debug("dispatch_failed audit write failed", exc_info=True)

    def _append_redispatch_audit(
        self,
        *,
        workflow_name: str,
        handler_name: str,
        issue_number: int,
        generation: int,
        reason: str,
    ) -> None:
        audit_path = Path(self._queue_dir) / "audit.jsonl"
        record = {
            "timestamp": now_ts(),
            "schema_version": 1,
            "event_type": "redispatch",
            "workflow": workflow_name,
            "handler": handler_name,
            "issue_number": issue_number,
            "generation": generation,
            "reason": reason,
        }
        try:
            append_audit_record(audit_path, record)
        except OSError:
            logger.debug("redispatch audit write failed", exc_info=True)

    def _append_dispatcher_audit_event(self, *, event: str, reason: str) -> None:
        audit_path = Path(self._queue_dir) / "audit.jsonl"
        record = {
            "timestamp": now_ts(),
            "schema_version": 1,
            "event_type": event,
            "reason": reason,
        }
        try:
            append_audit_record(audit_path, record)
        except OSError:
            logger.debug("dispatcher audit write failed", exc_info=True)

    def _read_pause_reason(self, pause_file: Path) -> str:
        try:
            reason = pause_file.read_text(errors="replace")
        except OSError:
            return "pause file read failed"
        return reason[:_PAUSE_REASON_MAX_CHARS]

    def _observe_rate_limit(self) -> None:
        """Record each client's rate limit from its latest response headers to audit.jsonl.

        Does not call GET /rate_limit. If remaining is at or below the threshold,
        polling_interval is temporarily doubled.
        """
        observed_any = False
        any_low = False
        for github in self._githubs:
            rate = github.get_last_rate_limit()
            if rate is None:
                continue
            remaining = rate.get("remaining")
            limit = rate.get("limit")
            reset = rate.get("reset")
            used = rate.get("used")
            if remaining is None or limit is None or reset is None:
                continue

            observed_any = True
            audit_path = Path(self._queue_dir) / "audit.jsonl"
            write_rate_limit_audit(
                audit_path,
                remaining=remaining,
                limit=limit,
                reset=reset,
                used=used,
            )
            if remaining <= _RATE_LIMIT_THRESHOLD:
                any_low = True
                logger.warning(
                    "GitHub API rate limit low: %d/%d remaining (resets at %d)"
                    "; lower the polling rate or wait for the reset",
                    remaining, limit, reset,
                )

        if observed_any:
            self._current_polling_interval = (
                self._base_polling_interval * 2
                if any_low
                else self._base_polling_interval
            )

    def _observe_correlation_burst(self) -> None:
        """Detect correlation_id bursts from audit.jsonl and emit a warning."""
        try:
            audit_path = Path(self._queue_dir) / "audit.jsonl"
            bursts = detect_correlation_bursts(
                audit_path,
                window_sec=_BURST_WINDOW_SEC,
                threshold=_BURST_THRESHOLD,
            )
            now = time.time()
            for burst in bursts:
                cid = burst["correlation_id"]
                if now - self._burst_warned.get(cid, 0) <= _BURST_COOLDOWN_SEC:
                    continue
                logger.warning(
                    "Correlation burst detected: %s (%d events in %ds, latest=%s)"
                    "; check the issue for workflows that trigger each other",
                    cid,
                    burst["count"],
                    _BURST_WINDOW_SEC,
                    burst["latest_timestamp"],
                )
                self._burst_warned[cid] = now
        except Exception:
            logger.debug("correlation burst observation failed", exc_info=True)

    # --- internal helpers ---

    def _poll_nonterminal_closed(
        self,
        github: ForgePort,
        workflow: WorkflowConfig,
        results: list[dict],
        all_closed: list[dict],
    ) -> None:
        """Detect CLOSED issues with non-terminal labels and run the reopen / trigger action."""
        config = workflow.nonterminal_closed
        if config is None:
            return

        terminal_labels = set(config.terminal_labels)
        action = config.action

        for trigger in workflow.triggers:
            issues: list[dict] = []
            for issue in all_closed:
                try:
                    label_names = {lb["name"] for lb in issue.get("labels", [])}
                    if trigger.label in label_names:
                        issues.append(issue)
                except Exception as exc:
                    logger.warning(
                        "poll_once: nonterminal_closed scan for label=%r in workflow=%r failed "
                        "(%s: %s) — skipping this issue and continuing"
                        "; check the issue and the trigger in that workflow",
                        trigger.label,
                        workflow.name,
                        type(exc).__name__,
                        exc,
                    )
                    continue

            for issue in issues:
                issue_number = issue["number"]
                issue_label_names = {lb["name"] for lb in issue.get("labels", [])}
                if issue_label_names & terminal_labels:
                    continue

                try:
                    comments = github.get_issue_comments(issue_number)
                except Exception as exc:
                    logger.warning(
                        "poll_once: get_issue_comments failed for issue #%d (%s: %s) — skipping"
                        "; check network access to GitHub and the token",
                        issue_number,
                        type(exc).__name__,
                        exc,
                    )
                    continue

                if self._has_nonterminal_closed_marker(comments, action, issue_number):
                    continue

                if action == "reopen":
                    try:
                        github.reopen_issue(issue_number)
                        github.issue_comment(
                            issue_number,
                            self._nonterminal_closed_comment(action, issue_number, "reopened"),
                        )
                    except Exception as exc:
                        logger.warning(
                            "poll_once: reopen failed for issue #%d (%s: %s) — skipping"
                            "; check network access to GitHub and the token",
                            issue_number,
                            type(exc).__name__,
                            exc,
                        )
                    continue

                if action == "trigger":
                    trigger_label = config.trigger
                    if not trigger_label:
                        logger.warning(
                            "poll_once: nonterminal_closed trigger action missing trigger label "
                            "in workflow=%r — skipping issue #%d"
                            "; add the trigger label to the action",
                            workflow.name,
                            issue_number,
                        )
                        continue

                    handler_trigger, handler_rank, handler = self._resolve_trigger_by_label(
                        workflow, trigger_label,
                    )
                    if handler is None or handler_trigger is None or handler_rank is None:
                        logger.warning(
                            "poll_once: nonterminal_closed trigger label=%r not found in workflow=%r "
                            "— skipping issue #%d"
                            "; fix the label or add the trigger to the workflow",
                            trigger_label,
                            workflow.name,
                            issue_number,
                        )
                        continue

                    try:
                        github.issue_comment(
                            issue_number,
                            self._nonterminal_closed_comment(
                                action,
                                issue_number,
                                f"triggering handler {handler_trigger.handler}",
                            ),
                        )
                    except Exception as exc:
                        logger.warning(
                            "poll_once: issue_comment failed for issue #%d (%s: %s) — skipping"
                            "; check network access to GitHub and the token",
                            issue_number,
                            type(exc).__name__,
                            exc,
                        )
                        continue

                    results.append(
                        {
                            "issue": issue_number,
                            "workflow": workflow.name,
                            "handler": handler_trigger.handler,
                            "_issue_data": issue,
                            "_workflow": workflow,
                            "_handler": handler,
                            "_trigger": handler_trigger,
                            "_trigger_rank": handler_rank,
                            "_github": github,
                        }
                    )

    @staticmethod
    def _nonterminal_closed_marker(action: str, issue_number: int) -> str:
        return f"<!-- ghdag:nonterminal_closed:{action}:{issue_number} -->"

    @classmethod
    def _has_nonterminal_closed_marker(
        cls,
        comments: list[dict],
        action: str,
        issue_number: int,
    ) -> bool:
        marker = cls._nonterminal_closed_marker(action, issue_number)
        return any(marker in (comment.get("body") or "") for comment in comments)

    @staticmethod
    def _nonterminal_closed_comment(action: str, issue_number: int, detail: str) -> str:
        return (
            f"⚠️ Nonterminal closed issue detected: {detail} (labels unchanged).\n"
            f"{WorkflowDispatcher._nonterminal_closed_marker(action, issue_number)}"
        )

    @staticmethod
    def _resolve_trigger_by_label(
        workflow: WorkflowConfig,
        trigger_label: str,
    ) -> tuple[TriggerConfig | None, int | None, HandlerConfig | None]:
        for rank, trigger in enumerate(workflow.triggers):
            if trigger.label != trigger_label:
                continue
            handler = workflow.handlers.get(trigger.handler)
            if handler is None:
                return trigger, rank, None
            return trigger, rank, handler
        return None, None, None

    def _resolve_trigger(
        self, workflow: WorkflowConfig, handler: HandlerConfig
    ) -> tuple[TriggerConfig | None, int]:
        """Resolve the trigger and rank for a handler from the workflow."""
        for rank, trigger in enumerate(workflow.triggers):
            if trigger.handler in workflow.handlers:
                if workflow.handlers[trigger.handler] is handler:
                    return trigger, rank
        return None, 0

    def _get_current_running_rank(self, issue: dict, workflow: WorkflowConfig) -> int | None:
        """Return the highest rank among the Issue's current -running labels, or None."""
        issue_label_names = {lb["name"] for lb in issue.get("labels", [])}
        max_rank: int | None = None

        for rank, trigger in enumerate(workflow.triggers):
            m = _READY_LABEL_RE.match(trigger.label)
            if not m:
                continue
            running_label = f"{m.group(1)}{m.group(2)}running"
            if running_label in issue_label_names:
                if max_rank is None or rank > max_rank:
                    max_rank = rank

        return max_rank

    def _write_design_md(self, issue: dict, github: ForgePort) -> None:
        """Write the Issue body + comments to queue/issue-{N}-design.md."""
        issue_number = issue["number"]
        comments = github.get_issue_comments(issue_number)

        lines = [f"# Issue #{issue_number}: {issue.get('title', '')}", ""]
        body = issue.get("body") or ""
        if body:
            lines += [body, ""]

        for comment in comments:
            author = comment.get("author", "")
            created_at = comment.get("created_at", "")
            body_c = comment.get("body", "")
            lines += [f"### {author} ({created_at})", "", body_c, ""]

        design_path = Path(self._queue_dir) / f"issue-{issue_number}-design.md"
        design_path.write_text("\n".join(lines), encoding="utf-8")

    def _handle_reset(
        self,
        issue: dict,
        workflow: WorkflowConfig,
        trigger: TriggerConfig,
        github: ForgePort,
    ) -> None:
        """Delete the idempotency key and clear all labels sharing the trigger label's prefix."""
        issue_number = issue["number"]

        # Delete the idempotency key
        self._task_queue.remove_idempotency_matching(workflow.name, issue_number)

        # Label prefix: label_namespace takes precedence; otherwise extracted from trigger.label
        if workflow.label_namespace:
            prefix = workflow.label_namespace + ":"
        elif ":" in trigger.label:
            prefix = trigger.label.rsplit(":", 1)[0] + ":"
        else:
            prefix = ""

        # Remove all labels with the same prefix
        if prefix:
            issue_label_names = [lb["name"] for lb in issue.get("labels", [])]
            for label in issue_label_names:
                if label.startswith(prefix):
                    github.remove_label(issue_number, label)

    def _run_context_hook(
        self,
        hook_cmd: str,
        issue_number: int,
        *,
        timeout: int = 30,
        workflow_dir: str | None = None,
    ) -> dict[str, str]:
        """Run the context_hook command and return its stdout JSON as a dict.

        Args:
            hook_cmd: shell command string (split with shlex.split)
            issue_number: Issue number (passed as an argument)
            timeout: timeout in seconds
        Returns:
            dict parsed from the hook's stdout JSON (all values converted to str)
        Raises:
            subprocess.TimeoutExpired: if the hook times out
            ContextHookError: if the hook exits non-zero or stdout is not valid JSON
        """
        full_cmd = f"{hook_cmd} {shlex.quote(str(issue_number))}"
        logger.info("Running context_hook: %s", redact_text(full_cmd).text)
        run_kwargs: dict = {
            "shell": True,
            "capture_output": True,
            "text": True,
            "timeout": timeout,
        }
        if workflow_dir is not None:
            run_kwargs["env"] = {**os.environ, "GHDAG_WORKFLOW_DIR": workflow_dir}
        result = subprocess.run(full_cmd, **run_kwargs)
        if result.returncode != 0:
            stderr_tail = redact_text(result.stderr.strip()).text[-_CONTEXT_HOOK_STDERR_TAIL:]
            logger.warning(
                "context_hook failed (rc=%d): %s; fix the context_hook command",
                result.returncode,
                stderr_tail,
            )
            raise ContextHookError(
                f"context_hook failed (rc={result.returncode}): {stderr_tail}",
                hint=_CONTEXT_HOOK_HINT,
            )

        stdout = result.stdout.strip()
        if not stdout:
            return {}

        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as e:
            raise ContextHookError(
                f"context_hook stdout is not valid JSON: {e}",
                hint=_CONTEXT_HOOK_HINT,
            ) from e

        if not isinstance(data, dict):
            raise ContextHookError(
                "context_hook stdout JSON must be an object",
                hint=_CONTEXT_HOOK_HINT,
            )

        return {str(k): str(v) for k, v in data.items()}
