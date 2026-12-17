"""Persistent drain and unreachable state for remote execution nodes."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ghdag.io.audit import append_audit_record

logger = logging.getLogger(__name__)

NODE_UNREACHABLE_SEC = 60

__all__ = [
    "NODE_UNREACHABLE_SEC",
    "NodeState",
    "NodeStatus",
    "audit_node_drain_resumed",
    "audit_node_drain_started",
    "audit_node_unreachable",
    "audit_nodes_reload_failed",
]


@dataclass(frozen=True)
class NodeStatus:
    name: str
    state: str
    reason: str | None
    at: str
    until: str | None


@dataclass
class NodeState:
    state_dir: Path
    now_fn: Callable[[], float]
    audit_path: Path

    def __post_init__(self) -> None:
        self._drain_path = self.state_dir / "node-drain.json"
        self._unreach_path = self.state_dir / "node-unreachable.json"
        self._drain_stamp: tuple[int, int] | None = None
        self._unreach_stamp: tuple[int, int] | None = None
        self._drained: dict[str, dict[str, str | None]] = {}
        self._unreachable: dict[str, dict[str, object]] = {}

    def drain(self, name: str, reason: str | None) -> None:
        self._refresh_drain(force=True)
        self._drained[name] = {
            "reason": reason,
            "at": _iso_utc(self.now_fn()),
        }
        self._save_drain()

    def resume(self, name: str) -> bool:
        self._refresh_drain(force=True)
        if name not in self._drained:
            return False
        del self._drained[name]
        self._save_drain()
        return True

    def mark_unreachable(
        self,
        name: str,
        stderr_tail: str,
        *,
        task_uuid: str,
    ) -> None:
        now = self.now_fn()
        until = now + NODE_UNREACHABLE_SEC
        self._refresh_unreachable(force=True)
        self._unreachable[name] = {
            "until": _iso_utc(until),
            "until_ts": until,
            "stderr_tail": stderr_tail,
            "at": _iso_utc(now),
        }
        self._save_unreachable()
        audit_node_unreachable(
            self.audit_path,
            node=name,
            task_uuid=task_uuid,
            stderr_tail=stderr_tail,
            until=_iso_utc(until),
        )

    def excluded(self) -> dict[str, str]:
        self._refresh_drain(force=False)
        self._refresh_unreachable(force=False)
        now = self.now_fn()
        out: dict[str, str] = {}
        for name, entry in self._drained.items():
            reason = entry.get("reason")
            if reason:
                out[name] = f"drained: {reason}"
            else:
                out[name] = "drained"
        for name, uentry in self._unreachable.items():
            until_ts = uentry.get("until_ts")
            if isinstance(until_ts, (int, float)) and now < float(until_ts):
                until_iso = uentry.get("until")
                tail = uentry.get("stderr_tail")
                tail_s = tail if isinstance(tail, str) else ""
                until_s = until_iso if isinstance(until_iso, str) else ""
                out[name] = f"unreachable until {until_s}: {tail_s}"
        return out

    def snapshot(self) -> list[NodeStatus]:
        self._refresh_drain(force=False)
        self._refresh_unreachable(force=False)
        now = self.now_fn()
        items: list[NodeStatus] = []
        for name, entry in sorted(self._drained.items()):
            at = entry.get("at")
            reason = entry.get("reason")
            items.append(
                NodeStatus(
                    name=name,
                    state="drained",
                    reason=reason if isinstance(reason, str) else None,
                    at=at if isinstance(at, str) else "",
                    until=None,
                )
            )
        for name, uentry in sorted(self._unreachable.items()):
            until_ts = uentry.get("until_ts")
            if not isinstance(until_ts, (int, float)) or now >= float(until_ts):
                continue
            u_at = uentry.get("at")
            u_until = uentry.get("until")
            u_tail = uentry.get("stderr_tail")
            items.append(
                NodeStatus(
                    name=name,
                    state="unreachable",
                    reason=u_tail if isinstance(u_tail, str) else None,
                    at=u_at if isinstance(u_at, str) else "",
                    until=u_until if isinstance(u_until, str) else None,
                )
            )
        return items

    def _file_stamp(self, path: Path) -> tuple[int, int] | None:
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _refresh_drain(self, *, force: bool) -> None:
        stamp = self._file_stamp(self._drain_path)
        if not force and stamp == self._drain_stamp:
            return
        self._drain_stamp = stamp
        self._drained = _load_drain(self._drain_path)

    def _refresh_unreachable(self, *, force: bool) -> None:
        stamp = self._file_stamp(self._unreach_path)
        if not force and stamp == self._unreach_stamp:
            return
        self._unreach_stamp = stamp
        self._unreachable = _load_unreachable(self._unreach_path)

    def _save_drain(self) -> None:
        payload = {
            "version": 1,
            "nodes": {
                name: {"reason": entry.get("reason"), "at": entry.get("at")}
                for name, entry in self._drained.items()
            },
        }
        _atomic_write_json(self._drain_path, payload)
        self._drain_stamp = self._file_stamp(self._drain_path)

    def _save_unreachable(self) -> None:
        payload = {
            "version": 1,
            "nodes": {
                name: {
                    "until": entry.get("until"),
                    "stderr_tail": entry.get("stderr_tail"),
                    "at": entry.get("at"),
                }
                for name, entry in self._unreachable.items()
            },
        }
        _atomic_write_json(self._unreach_path, payload)
        self._unreach_stamp = self._file_stamp(self._unreach_path)


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _load_drain(path: Path) -> dict[str, dict[str, str | None]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning(
            "Corrupt node-drain file %s — treating as empty; remove or repair the file",
            path,
        )
        return {}
    if not isinstance(raw, dict):
        logger.warning(
            "Corrupt node-drain file %s — treating as empty; remove or repair the file",
            path,
        )
        return {}
    nodes = raw.get("nodes")
    if not isinstance(nodes, dict):
        return {}
    out: dict[str, dict[str, str | None]] = {}
    for name, entry in nodes.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        reason = entry.get("reason")
        at = entry.get("at")
        if not isinstance(at, str):
            continue
        out[name] = {
            "reason": reason if isinstance(reason, str) or reason is None else None,
            "at": at,
        }
    return out


def _load_unreachable(path: Path) -> dict[str, dict[str, object]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning(
            "Corrupt node-unreachable file %s — treating as empty; remove or repair the file",
            path,
        )
        return {}
    if not isinstance(raw, dict):
        logger.warning(
            "Corrupt node-unreachable file %s — treating as empty; remove or repair the file",
            path,
        )
        return {}
    nodes = raw.get("nodes")
    if not isinstance(nodes, dict):
        return {}
    out: dict[str, dict[str, object]] = {}
    for name, entry in nodes.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        until = entry.get("until")
        at = entry.get("at")
        tail = entry.get("stderr_tail")
        if not isinstance(until, str) or not isinstance(at, str):
            continue
        try:
            until_dt = datetime.fromisoformat(until.replace("Z", "+00:00"))
            until_ts = until_dt.timestamp()
        except ValueError:
            continue
        out[name] = {
            "until": until,
            "until_ts": until_ts,
            "stderr_tail": tail if isinstance(tail, str) else "",
            "at": at,
        }
    return out


def audit_node_drain_started(
    audit_path: Path,
    *,
    node: str,
    reason: str | None,
    observed_at: datetime,
) -> None:
    append_audit_record(
        audit_path,
        {
            "schema_version": 1,
            "event_type": "node_drain_started",
            "node": node,
            "reason": reason,
            "observed_at": observed_at.isoformat(),
            "correlation_id": f"node:{node}",
        },
    )


def audit_node_drain_resumed(
    audit_path: Path,
    *,
    node: str,
    observed_at: datetime,
) -> None:
    append_audit_record(
        audit_path,
        {
            "schema_version": 1,
            "event_type": "node_drain_resumed",
            "node": node,
            "observed_at": observed_at.isoformat(),
            "correlation_id": f"node:{node}",
        },
    )


def audit_node_unreachable(
    audit_path: Path,
    *,
    node: str,
    task_uuid: str,
    stderr_tail: str,
    until: str,
) -> None:
    append_audit_record(
        audit_path,
        {
            "schema_version": 1,
            "event_type": "node_unreachable",
            "node": node,
            "task_uuid": task_uuid,
            "stderr_tail": stderr_tail,
            "until": until,
            "correlation_id": f"node:{node}",
        },
    )


def audit_nodes_reload_failed(
    audit_path: Path,
    *,
    path: str,
    error: str,
    observed_at: datetime,
) -> None:
    append_audit_record(
        audit_path,
        {
            "schema_version": 1,
            "event_type": "nodes_reload_failed",
            "path": path,
            "error": error,
            "observed_at": observed_at.isoformat(),
            "correlation_id": "nodes:reload",
        },
    )
