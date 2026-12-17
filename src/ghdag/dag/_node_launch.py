"""NodeLaunch — node-specific steps around a task launch.

Holds the work that connects node definitions, node groups and node state
to the launch flow: reloading the nodes file, counting busy slots per node,
delivering input files before spawn, acquiring group slots after spawn, and
remembering the remote launch context for exit handling.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from ghdag.core.exceptions import GhdagError
from ghdag.quota import QuotaGate, build_task_view

from ._node_groups import NodeGroups, uses_node_group
from ._node_state import NodeState, audit_nodes_reload_failed
from ._nodes import NodesFile, add_counts
from ._process_host import NodeInputError, SshProcessHost, node_rel_path, plan_node_inputs
from ._util import _extract_tee_target
from .launch_gates import LaunchPlan
from .models import Task
from .redo_manager import ENV_PREVIOUS_RESULT, ENV_REASON_PATH, RedoLaunch

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NodePrep:
    outcome: Literal["proceed", "fail", "requeue"]
    command: str
    node: str | None
    host: SshProcessHost | None
    message: str | None = None
    group_was_new: bool = False
    # GHDAG_REDO_* for a node launch: paths relative to the node workdir.
    redo_env: dict[str, str] | None = None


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
        quota_gate_holder: list[QuotaGate] | None = None,
    ) -> None:
        self._nodes_file = nodes_file
        self._node_hosts = node_hosts
        self._node_groups = node_groups
        self._node_state = node_state
        self._audit_path = audit_path
        self._quota_gate_holder = quota_gate_holder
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
                "nodes file reload failed (%s): %s — fix the nodes file and retry",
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
            if not node or uses_node_group(task):
                continue
            label = task.annotations.get("node_label")
            if not isinstance(label, str) or not label:
                continue
            node_counts = counts.setdefault(node, {})
            node_counts[label] = node_counts.get(label, 0) + 1
        return add_counts(counts, self._node_groups.held_slots())

    def release_finished(
        self, tasks: Mapping[str, Task], done: Collection[str],
    ) -> list[str]:
        return self._node_groups.release_finished(tasks, done)

    def update_startable(
        self, tasks: Mapping[str, Task], done: Collection[str],
    ) -> None:
        self._node_groups.update_startable(tasks, done)

    def prepare(
        self,
        uuid: str,
        task: Task,
        plan: LaunchPlan,
        deps: Sequence[Task],
        cwd: str | None,
        redo: RedoLaunch | None = None,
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
        redo_env: dict[str, str] | None = None
        try:
            if redo is not None:
                redo_env = redo.env()
                for key in (ENV_REASON_PATH, ENV_PREVIOUS_RESULT):
                    path = redo_env.get(key)
                    if path:
                        dep_paths.append(path)
                        redo_env[key] = node_rel_path(path, base_dir)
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
        files_to_push = list(inputs.files)
        view_tmp: Path | None = None
        if self._quota_gate_holder is not None:
            view_rel = f".ghdag/{uuid}.quota-view.json"
            view_payload = build_task_view(
                self._quota_gate_holder[0],
                node=node,
                unavailable_engines=host.node.unavailable_engines,
            )
            fd, view_tmp_name = tempfile.mkstemp(suffix=".quota-view.json")
            view_tmp = Path(view_tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(view_payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            except BaseException:
                view_tmp.unlink(missing_ok=True)
                raise
            files_to_push.append((view_tmp, view_rel))
        try:
            push_err = host.push_inputs(uuid, files_to_push)
        finally:
            if view_tmp is not None:
                view_tmp.unlink(missing_ok=True)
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
            redo_env=redo_env,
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
