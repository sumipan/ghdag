"""ghdag node drain / resume / status commands."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from ghdag.config.env import state_dir as resolve_state_dir
from ghdag.core.exceptions import GhdagError
from ghdag.dag._node_state import (
    NodeState,
    audit_node_drain_resumed,
    audit_node_drain_started,
)
from ghdag.dag._nodes import load_nodes


def _resolve_state_dir(state_dir: str | None) -> Path:
    if state_dir:
        return Path(state_dir)
    return resolve_state_dir("jobs")


def _audit_path(state_dir: Path) -> Path:
    return state_dir / "audit.jsonl"


def _node_state(state_dir: str | None) -> NodeState:
    d = _resolve_state_dir(state_dir)
    return NodeState(d, lambda: datetime.now(timezone.utc).timestamp(), _audit_path(d))


def cmd_node_drain(args: argparse.Namespace) -> None:
    nodes_path = Path(args.nodes)
    try:
        specs = load_nodes(nodes_path)
    except GhdagError as exc:
        raise GhdagError(
            exc.message,
            code=exc.code,
            hint=f"check nodes file {nodes_path}",
        ) from exc
    names = {spec.name for spec in specs}
    if args.name not in names:
        raise GhdagError(
            f"unknown node {args.name!r}",
            code="NODE_UNKNOWN",
            hint=f"expected one of: {', '.join(sorted(names))}",
        )
    state = _node_state(args.state_dir)
    state.drain(args.name, args.reason)
    now = datetime.now(timezone.utc)
    audit_node_drain_started(
        state.audit_path,
        node=args.name,
        reason=args.reason,
        observed_at=now,
    )
    payload = _status_payload(state)
    print(json.dumps(payload, ensure_ascii=False))


def cmd_node_resume(args: argparse.Namespace) -> None:
    state = _node_state(args.state_dir)
    released = state.resume(args.name)
    if released:
        audit_node_drain_resumed(
            state.audit_path,
            node=args.name,
            observed_at=datetime.now(timezone.utc),
        )
    payload = _status_payload(state)
    payload["released"] = released
    print(json.dumps(payload, ensure_ascii=False))


def cmd_node_status(args: argparse.Namespace) -> None:
    state = _node_state(args.state_dir)
    print(json.dumps(_status_payload(state), ensure_ascii=False))


def _status_payload(state: NodeState) -> dict:
    return {
        "nodes": [
            {
                "name": item.name,
                "state": item.state,
                "reason": item.reason,
                "at": item.at,
                "until": item.until,
            }
            for item in state.snapshot()
        ],
    }


def add_parser(subparsers: argparse._SubParsersAction) -> None:
    node_parser = subparsers.add_parser(
        "node",
        allow_abbrev=False,
        help="Remote node drain and status",
    )
    node_sub = node_parser.add_subparsers(title="node subcommands", dest="node_cmd")
    node_sub.required = True

    drain_parser = node_sub.add_parser(
        "drain",
        allow_abbrev=False,
        help="Exclude a node from new task launches",
    )
    drain_parser.add_argument("name", help="Node name from the nodes file")
    drain_parser.add_argument(
        "--nodes",
        required=True,
        help="Path to nodes YAML (validates the node name)",
    )
    drain_parser.add_argument("--reason", default=None, help="Why the node is drained")
    drain_parser.add_argument(
        "--state-dir",
        dest="state_dir",
        default=None,
        help="State directory (default: jobs/)",
    )
    drain_parser.set_defaults(func=cmd_node_drain)

    resume_parser = node_sub.add_parser(
        "resume",
        allow_abbrev=False,
        help="Allow a drained node to receive tasks again",
    )
    resume_parser.add_argument("name", help="Node name")
    resume_parser.add_argument(
        "--state-dir",
        dest="state_dir",
        default=None,
        help="State directory (default: jobs/)",
    )
    resume_parser.set_defaults(func=cmd_node_resume)

    status_parser = node_sub.add_parser(
        "status",
        allow_abbrev=False,
        help="Show drained and unreachable nodes",
    )
    status_parser.add_argument(
        "--state-dir",
        dest="state_dir",
        default=None,
        help="State directory (default: jobs/)",
    )
    status_parser.set_defaults(func=cmd_node_status)
