"""One-shot trigger API: dispatch a single workflow handler once."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ghdag.config.env import resolve_pipeline_state_dir
from ghdag.core.exceptions import CliUsageError, ConfigError
from ghdag.core.models.workflow import WorkflowConfig

__all__ = ["TriggerResult", "TriggerStatus", "resolve_workflow_handler", "trigger"]


class TriggerStatus(enum.StrEnum):
    """Status of a one-shot trigger."""

    DISPATCHED = "dispatched"
    SKIPPED = "skipped"
    RESET = "reset"


@dataclass(frozen=True)
class TriggerResult:
    """Outcome of a one-shot trigger."""

    status: TriggerStatus
    reason: str | None
    exec_line_count: int
    handler: str
    workflow: str

    def __post_init__(self) -> None:
        if isinstance(self.status, TriggerStatus):
            return
        try:
            converted = TriggerStatus(self.status)
        except ValueError:
            raise ConfigError(
                f"TriggerResult: unknown status {self.status!r}",
                code="TRIGGER_STATUS_INVALID",
                hint="status must be one of: "
                + ", ".join(m.value for m in TriggerStatus),
            ) from None
        object.__setattr__(self, "status", converted)


def resolve_workflow_handler(
    workflows_dir: str | Path,
    *,
    handler: str,
    workflow: str | None = None,
) -> tuple[WorkflowConfig, str]:
    """Load workflows from ``workflows_dir`` and resolve the workflow and handler."""
    from ghdag.workflow.loader import collect_workflows, load_workflows

    workflows_path = Path(workflows_dir)
    if not workflows_path.exists():
        raise CliUsageError(
            f"directory not found: {workflows_path}",
            code="WORKFLOWS_DIR_NOT_FOUND",
            hint="pass --workflows-dir PATH",
        )

    load_result = collect_workflows(workflows_path)
    if load_result.loaded or load_result.failures:
        workflows = list(load_result.loaded.values())
        load_failures = load_result.failures
    else:
        workflows = load_workflows(workflows_path)
        load_failures = []
    if not workflows and not load_failures:
        raise ConfigError(
            "no workflow definitions found",
            code="WORKFLOW_NONE_FOUND",
        )

    if workflow:
        matching = [w for w in workflows if w.name == workflow]
        if matching:
            selected = matching[0]
        else:
            for failure in load_failures:
                if failure.workflow_name == workflow:
                    raise failure.error
            names = ", ".join(w.name for w in workflows)
            raise CliUsageError(
                f"workflow '{workflow}' not found",
                code="WORKFLOW_NOT_FOUND",
                hint=f"available: {names}",
            )
    elif load_failures:
        raise load_failures[0].error
    elif len(workflows) == 1:
        selected = workflows[0]
    else:
        names = ", ".join(w.name for w in workflows)
        raise CliUsageError(
            f"multiple workflows found ({names}), specify --workflow",
            code="WORKFLOW_AMBIGUOUS",
            hint=f"specify --workflow with one of: {names}",
        )

    if handler not in selected.handlers:
        available = ", ".join(selected.handlers.keys())
        raise CliUsageError(
            f"handler '{handler}' not found in workflow '{selected.name}'",
            code="HANDLER_NOT_FOUND",
            hint=f"available: {available}",
        )

    return selected, handler


def trigger(
    issue_number: int,
    handler: str,
    *,
    workflows_dir: str | Path,
    exec_jsonl_path: str | Path,
    workflow: str | None = None,
    state_dir: str | Path | None = None,
    redispatch: bool = False,
    reason: str | None = None,
    forge: Any = None,
) -> TriggerResult:
    """Dispatch ``handler`` once for an issue and return a ``TriggerResult``.

    Does not print and does not exit; errors propagate as exceptions.

    ``.ghdag/`` project settings (forge selection, language pack and so on)
    and the handler's ``context_hook`` resolve against the process working
    directory at call time, the same as ``ghdag trigger``. A relative
    ``state_dir`` and the default ``.pipeline-state`` also resolve against
    the working directory.
    """
    from ghdag.pipeline.llm_pipeline import build_order_builders
    from ghdag.pipeline.task_queue import TaskQueue
    from ghdag.workflow.dispatcher import WorkflowDispatcher

    wf, handler_name = resolve_workflow_handler(
        workflows_dir, handler=handler, workflow=workflow
    )
    handler_config = wf.handlers[handler_name]

    selected_trigger = None
    trigger_rank = 0
    for rank, t in enumerate(wf.triggers):
        if t.handler == handler_name:
            selected_trigger = t
            trigger_rank = rank
            break

    if forge is None:
        from ghdag.forge import get_forges

        forge = get_forges()[0]

    exec_jsonl_resolved = Path(exec_jsonl_path).resolve()
    queue_dir = str(exec_jsonl_resolved.parent)
    state_dir_str = str(resolve_pipeline_state_dir(state_dir, exec_jsonl_resolved))

    order_builders = build_order_builders([wf])
    order_builder = order_builders[wf.name]

    task_queue = TaskQueue(
        state_dir=state_dir_str,
        exec_jsonl_path=str(exec_jsonl_resolved),
        order_builder=order_builder,
        queue_dir=queue_dir,
        order_builders=order_builders,
    )
    dispatcher = WorkflowDispatcher(
        workflows=[wf],
        github_client=forge,
        task_queue=task_queue,
        queue_dir=queue_dir,
    )

    issue = forge.issue_get(issue_number)

    result = dispatcher.dispatch(
        issue,
        wf,
        handler_config,
        trigger=selected_trigger,
        trigger_rank=trigger_rank,
        redispatch=redispatch,
        redispatch_reason=reason,
    )

    return TriggerResult(
        status=TriggerStatus(result.status),
        reason=result.reason or None,
        exec_line_count=len(result.exec_lines),
        handler=handler_name,
        workflow=wf.name,
    )
