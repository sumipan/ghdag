"""Persistent node-group bindings for co-located multi-step work."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from ghdag.dag.models import Task

logger = logging.getLogger(__name__)

NODE_GROUP_TTL_SEC = 30 * 24 * 3600


def uses_node_group(task: Task) -> bool:
    group = task.annotations.get("node_group")
    label = task.annotations.get("node_label")
    return (
        isinstance(group, str)
        and bool(group)
        and isinstance(label, str)
        and bool(label)
    )


@dataclass(frozen=True)
class GroupBinding:
    node: str
    label: str
    holding: bool
    last_used: float


class NodeGroups:
    def __init__(self, path: Path, now_fn: Callable[[], float]) -> None:
        self._path = path
        self._now_fn = now_fn
        self._groups: dict[str, GroupBinding] = {}
        self._startable_groups: set[str] = set()
        self._load()

    def lookup(self, group: str) -> GroupBinding | None:
        return self._groups.get(group)

    def discard(self, group: str) -> None:
        if group not in self._groups:
            return
        del self._groups[group]
        self._save()

    def acquire(self, group: str, node: str, label: str) -> None:
        now = self._now_fn()
        existing = self._groups.get(group)
        if existing is None:
            binding = GroupBinding(
                node=node, label=label, holding=True, last_used=now,
            )
        else:
            binding = GroupBinding(
                node=existing.node,
                label=existing.label,
                holding=True,
                last_used=now,
            )
        self._groups[group] = binding
        self._save()

    def release_finished(
        self,
        tasks: Mapping[str, Task],
        done: Collection[str],
    ) -> list[str]:
        released: list[str] = []
        now = self._now_fn()
        changed = False

        expired = [
            name
            for name, binding in self._groups.items()
            if not binding.holding and now - binding.last_used > NODE_GROUP_TTL_SEC
        ]
        for name in expired:
            del self._groups[name]
            changed = True

        for name, binding in list(self._groups.items()):
            if not binding.holding:
                continue
            members = [
                uid
                for uid, task in tasks.items()
                if uses_node_group(task) and task.annotations.get("node_group") == name
            ]
            if all(uid in done for uid in members):
                self._groups[name] = GroupBinding(
                    node=binding.node,
                    label=binding.label,
                    holding=False,
                    last_used=binding.last_used,
                )
                released.append(name)
                changed = True

        if changed:
            self._save()
        return released

    def held_slots(self) -> dict[str, dict[str, int]]:
        counts: dict[str, dict[str, int]] = {}
        for binding in self._groups.values():
            if not binding.holding:
                continue
            node_counts = counts.setdefault(binding.node, {})
            node_counts[binding.label] = node_counts.get(binding.label, 0) + 1
        return counts

    def update_startable(
        self,
        tasks: Mapping[str, Task],
        done: Collection[str],
    ) -> None:
        done_set = set(done)
        startable: set[str] = set()
        for _uid, task in tasks.items():
            if not uses_node_group(task):
                continue
            group = task.annotations["node_group"]
            if _uid in done_set:
                continue
            if all(dep in done_set for dep in task.depends):
                startable.add(group)
        self._startable_groups = startable

    def waiting_slots(self) -> dict[str, dict[str, int]]:
        counts: dict[str, dict[str, int]] = {}
        for name in self._startable_groups:
            binding = self._groups.get(name)
            if binding is None or binding.holding:
                continue
            node_counts = counts.setdefault(binding.node, {})
            node_counts[binding.label] = node_counts.get(binding.label, 0) + 1
        return counts

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning(
                "Corrupt node-groups file %s — starting empty; remove or repair the file",
                self._path,
            )
            return
        if not isinstance(raw, dict):
            logger.warning(
                "Corrupt node-groups file %s — starting empty; remove or repair the file",
                self._path,
            )
            return
        groups = raw.get("groups")
        if not isinstance(groups, dict):
            return
        for name, entry in groups.items():
            if not isinstance(name, str) or not isinstance(entry, dict):
                continue
            node = entry.get("node")
            label = entry.get("label")
            holding = entry.get("holding")
            last_used = entry.get("last_used")
            if (
                not isinstance(node, str)
                or not isinstance(label, str)
                or not isinstance(holding, bool)
                or not isinstance(last_used, (int, float))
            ):
                continue
            self._groups[name] = GroupBinding(
                node=node,
                label=label,
                holding=holding,
                last_used=float(last_used),
            )

    def _save(self) -> None:
        payload = {
            "version": 1,
            "groups": {
                name: {
                    "node": binding.node,
                    "label": binding.label,
                    "holding": binding.holding,
                    "last_used": binding.last_used,
                }
                for name, binding in self._groups.items()
            },
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=self._path.parent,
            prefix=f".{self._path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
