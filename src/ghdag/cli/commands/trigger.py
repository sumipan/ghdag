"""ghdag trigger command."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import cast


def _load_workflow_for_cli(args, *, workflows_path: Path):
    from ghdag.workflow.oneshot import resolve_workflow_handler

    return resolve_workflow_handler(workflows_path, handler=args.handler, workflow=args.workflow)


def cmd_trigger(args) -> None:
    """ghdag trigger: run a handler one-shot against an Issue."""
    from ghdag.workflow import trigger

    result = trigger(
        args.issue_number,
        args.handler,
        workflows_dir=Path(args.workflows_dir),
        exec_jsonl_path=Path(args.exec_jsonl),
        workflow=args.workflow,
        state_dir=args.pipeline_state_dir if isinstance(args.pipeline_state_dir, str) else None,
        redispatch=args.redispatch,
        reason=args.reason,
    )

    if args.output_json:
        payload = {
            "issue": args.issue_number,
            "handler": result.handler,
            "status": result.status,
            "reason": result.reason,
            "exec_lines": result.exec_line_count,
        }
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"trigger: issue #{args.issue_number} handler={result.handler} → {result.status}")
        if result.reason:
            print(f"  reason: {result.reason}")
        if result.status == "dispatched":
            print(f"  exec_lines: {result.exec_line_count} step(s)")

    if result.status != "dispatched":
        sys.exit(1)


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    trigger_parser = subparsers.add_parser(
        "trigger",
        allow_abbrev=False,
        help="Trigger a workflow handler for a specific issue (one-shot dispatch)",
    )
    trigger_parser.add_argument("issue_number", type=int, help="GitHub Issue number")
    trigger_parser.add_argument(
        "--handler",
        required=True,
        help="Handler name to execute (e.g. 'impl', 'brushup')",
    )
    trigger_parser.add_argument(
        "--workflows-dir",
        default="workflows",
        dest="workflows_dir",
        metavar="PATH",
        help="Path to workflows YAML directory (default: workflows)",
    )
    trigger_parser.add_argument(
        "--exec-jsonl",
        default="jobs/exec.jsonl",
        dest="exec_jsonl",
        metavar="PATH",
        help="Output path for exec.jsonl (default: jobs/exec.jsonl)",
    )
    trigger_parser.add_argument(
        "--workflow",
        default=None,
        metavar="NAME",
        help="Workflow name (auto-detected if only one workflow exists)",
    )
    trigger_parser.add_argument(
        "--redispatch",
        action="store_true",
        help="Increment generation and start a new handler run",
    )
    trigger_parser.add_argument(
        "--reason",
        default=None,
        help="Reason for redispatch (recorded in audit.jsonl)",
    )
    trigger_parser.add_argument(
        "--pipeline-state-dir",
        dest="pipeline_state_dir",
        default=None,
        metavar="PATH",
        help="Pipeline state directory, the TaskQueue state (default: derived from --exec-jsonl parent's parent / .pipeline-state)",
    )
    trigger_parser.set_defaults(func=cmd_trigger)
    return cast(argparse.ArgumentParser, trigger_parser)
