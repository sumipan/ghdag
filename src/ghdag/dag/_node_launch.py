"""NodeLaunch — node-specific steps around a task launch.

Holds the work that connects node definitions, node groups and node state
to the launch flow: reloading the nodes file, counting busy slots per node,
delivering input files before spawn, acquiring group slots after spawn, and
remembering the remote launch context for exit handling.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from ghdag.core.exceptions import GhdagError

from ._node_groups import NodeGroups
from ._node_state import NodeState, audit_nodes_reload_failed
from ._nodes import NodesFile
from ._process_host import NodeInputError, SshProcessHost, plan_node_inputs
from ._util import _extract_tee_target
from .launch_gates import LaunchPlan
from .models import Task

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NodePrep:
    outcome: Literal["proceed", "fail", "requeue"]
    command: str
    node: str | None
    host: SshProcessHost | None
    message: str | None = None
    group_was_new: bool = False


def _task_uses_node_group(task: Task) -> bool:
    group = task.annotations.get("node_group")
    label = task.annotations.get("node_label")
    return (
        isinstance(group, str)
        and bool(group)
        and isinstance(label, str)
        and bool(label)
    )


class NodeLaunch:
    """Node-specific preparation and bookkeeping for task launches."""

    def __init__(
        self,
        *,
        nodes_file: NodesFile | None,
        node_hosts: dict[str, SshProcessHost],
        node_groups: NodeGroups,
        node_state: NodeState,
        audit_path: Path,
    ) -> None:
        self._nodes_file = nodes_file
        self._node_hosts = node_hosts
        self._node_groups = node_groups
        self._node_state = node_state
        self._audit_path = audit_path
        # uuid -> (command before apply_resume, node group bound by this launch)
        self._remote_launch_ctx: dict[str, tuple[str, str | None]] = {}

    def refresh(self) -> None:
        if self._nodes_file is None:
            return
        try:
            if self._nodes_file.refresh():
                for spec in self._nodes_file.nodes:
                    if spec.local or spec.name in self._node_hosts:
                        continue
                    self._node_hosts[spec.name] = SshProcessHost(spec)
        except GhdagError as exc:
            logger.warning(
                "nodes file reload failed (%s): %s — keeping previous definition",
                self._nodes_file.path,
                exc.message,
            )
            audit_nodes_reload_failed(
                self._audit_path,
                path=str(self._nodes_file.path),
                error=exc.message,
                observed_at=datetime.now(timezone.utc),
            )

    def busy_counts(
        self, placed: Iterable[tuple[str | None, Task]],
    ) -> dict[str, dict[str, int]]:
        counts: dict[str, dict[str, int]] = {}
        for node, task in placed:
            if not node or _task_uses_node_group(task):
                continue
            label = task.annotations.get("node_label")
            if not isinstance(label, str) or not label:
                continue
            node_counts = counts.setdefault(node, {})
            node_counts[label] = node_counts.get(label, 0) + 1
        for node_name, labels in self._node_groups.held_slots().items():
            node_counts = counts.setdefault(node_name, {})
            for label, occupied in labels.items():
                node_counts[label] = node_counts.get(label, 0) + occupied
        return counts

    def release_finished(
        self, tasks: Mapping[str, Task], done: Collection[str],
    ) -> list[str]:
        return self._node_groups.release_finished(tasks, done)

    def prepare(
        self,
        uuid: str,
        task: Task,
        plan: LaunchPlan,
        deps: Sequence[Task],
        cwd: str | None,
    ) -> NodePrep:
        group = plan.node_group
        group_was_new = (
            isinstance(group, str)
            and bool(group)
            and self._node_groups.lookup(group) is None
        )
        node = plan.node
        host = self._node_hosts.get(node) if node is not None else None
        if host is None or node is None:
            return NodePrep(
                "proceed",
                command=task.command,
                node=node,
                host=None,
                group_was_new=group_was_new,
            )
        base_dir = cwd or os.getcwd()
        dep_paths = [
            dep.result_path or _extract_tee_target(dep.command) or ""
            for dep in deps
        ]
        try:
            inputs = plan_node_inputs(task.command, plan.engine, dep_paths, base_dir)
        except NodeInputError as exc:
            return NodePrep(
                "fail",
                command=task.command,
                node=node,
                host=host,
                message=f"cannot deliver {exc.path} to node {node}: {exc.reason}",
                group_was_new=group_was_new,
            )
        push_err = host.push_inputs(uuid, inputs.files)
        if push_err is not None:
            if push_err.unreachable:
                tail = push_err.message
                if ": " in tail:
                    tail = tail.rsplit(": ", 1)[-1]
                self._node_state.mark_unreachable(node, tail, task_uuid=uuid)
                if group_was_new and isinstance(group, str):
                    self._node_groups.discard(group)
                return NodePrep(
                    "requeue",
                    command=task.command,
                    node=node,
                    host=host,
                    group_was_new=group_was_new,
                )
            return NodePrep(
                "fail",
                command=task.command,
                node=node,
                host=host,
                message=push_err.message,
                group_was_new=group_was_new,
            )
        return NodePrep(
            "proceed",
            command=inputs.command,
            node=node,
            host=host,
            group_was_new=group_was_new,
        )

    def abort(self, uuid: str, prep: NodePrep) -> None:
        if prep.host is not None:
            prep.host.release_inputs(uuid)

    def started(
        self,
        uuid: str,
        task: Task,
        prep: NodePrep,
        command_before_resume: str,
    ) -> None:
        group = task.annotations.get("node_group")
        label = task.annotations.get("node_label")
        if (
            isinstance(group, str)
            and group
            and prep.node is not None
            and isinstance(label, str)
            and label
        ):
            self._node_groups.acquire(group, prep.node, label)
        if prep.host is not None:
            self._remote_launch_ctx[uuid] = (
                command_before_resume,
                group if prep.group_was_new and isinstance(group, str) else None,
            )

    def pop_launch_ctx(self, uuid: str) -> tuple[str, str | None] | None:
        return self._remote_launch_ctx.pop(uuid, None)

    def discard_group(self, group: str) -> None:
        self._node_groups.discard(group)
