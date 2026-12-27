"""ghdag status command — show the current state of an Issue / running tasks."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import cast

from ghdag.config.env import resolve_pipeline_state_dir
from ghdag.core.exceptions import CliUsageError, GhdagError, input_file_unreadable


def _hint_if_state_dir_missing(state_dir: Path) -> None:
    if not state_dir.is_dir():
        print(
            f"hint: pipeline state directory not found: {state_dir}; "
            "generation 0 is assumed. Pass --pipeline-state-dir PATH if the state "
            "lives elsewhere.",
            file=sys.stderr,
        )


def cmd_status(args) -> None:
    """ghdag status: print the Issue DAG state or the list of running tasks."""
    from ghdag.status import issue_status, running_tasks

    if not args.issue_number and not args.running:
        raise CliUsageError(
            "specify --issue N and/or --running",
            code="STATUS_TARGET_REQUIRED",
            hint="example: ghdag status --running",
        )

    exec_jsonl = Path(args.exec_jsonl or "jobs/exec.jsonl").resolve()
    queue_dir = exec_jsonl.parent
    queue_state_dir = queue_dir
    done_dir = Path(args.done_dir).resolve() if args.done_dir else queue_state_dir / "done"
    running_dir = (
        Path(args.running_dir).resolve()
        if args.running_dir
        else queue_state_dir / "running"
    )
    state_dir = resolve_pipeline_state_dir(args.pipeline_state_dir, exec_jsonl).resolve()
    audit_path = Path(args.audit_path).resolve() if args.audit_path else None

    if args.running and not args.issue_number:
        try:
            tasks = running_tasks(running_dir)
        except GhdagError:
            raise
        except (OSError, UnicodeDecodeError) as exc:
            raise input_file_unreadable(exec_jsonl, exc) from exc
        payload = [asdict(t) for t in tasks]
        if args.output_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if not tasks:
                print("(no running tasks)")
            for t in tasks:
                print(
                    f"{t.uuid} engine={t.engine or '-'} pid={t.pid or '-'} "
                    f"started_at={t.started_at} elapsed_sec={t.elapsed_sec:.1f}"
                )
        return

    if not args.handler or not args.workflow:
        raise CliUsageError(
            "--handler and --workflow are required with --issue",
            code="STATUS_HANDLER_WORKFLOW_REQUIRED",
            hint="pass both --handler NAME and --workflow NAME with --issue",
        )

    running_uuids: set[str] = set()
    if running_dir.is_dir():
        running_uuids = {p.stem for p in running_dir.glob("*.json")}

    try:
        status = issue_status(
            args.issue_number,
            handler=args.handler,
            workflow=args.workflow,
            exec_jsonl_path=exec_jsonl,
            state_dir=state_dir,
            done_dir=done_dir,
            running_uuids=running_uuids,
            audit_path=audit_path,
            running_dir=running_dir,
        )
        running_tasks_list = running_tasks(running_dir) if args.running else []
    except GhdagError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise input_file_unreadable(exec_jsonl, exc) from exc

    _hint_if_state_dir_missing(state_dir)

    if args.output_json:
        body: dict[str, object] = {
            "generation": status.generation,
            "running": status.running,
            "steps": [asdict(s) for s in status.steps],
            "orphan_uuids": status.orphan_uuids,
        }
        if args.running:
            body["running_tasks"] = [asdict(t) for t in running_tasks_list]
        print(json.dumps(body, ensure_ascii=False, indent=2))
        return

    print(f"generation: {status.generation}")
    print(f"running: {status.running}")
    print(f"orphan_uuids: {', '.join(status.orphan_uuids) or '-'}")
    for step in status.steps:
        deps = ", ".join(step.depends) if step.depends else "-"
        extra = f" blocked_by={step.blocked_by}" if step.blocked_by else ""
        print(
            f"  {step.step_name} uuid={step.uuid} status={step.status} "
            f"depends=[{deps}]{extra}"
        )

    if args.running:
        print("")
        print(f"running tasks: {len(running_tasks_list)}")
        for t in running_tasks_list:
            print(
                f"  {t.uuid} engine={t.engine or '-'} "
                f"elapsed_sec={t.elapsed_sec:.1f}"
            )


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    status_parser = subparsers.add_parser(
        "status",
        allow_abbrev=False,
        help="Show Issue DAG status or running tasks (JSON-friendly)",
    )
    status_parser.add_argument(
        "--issue",
        type=int,
        default=None,
        dest="issue_number",
        metavar="N",
        help="Issue number to inspect",
    )
    status_parser.add_argument(
        "--handler",
        default=None,
        help="Handler name (required with --issue, e.g. impl)",
    )
    status_parser.add_argument(
        "--workflow",
        default=None,
        help="Workflow name (required with --issue, e.g. my-workflow)",
    )
    status_parser.add_argument(
        "--running",
        action="store_true",
        help="List tasks from jobs/running (alone or with --issue)",
    )
    status_parser.add_argument(
        "--exec-jsonl",
        default=None,
        dest="exec_jsonl",
        metavar="PATH",
        help="Path to exec.jsonl (default: jobs/exec.jsonl)",
    )
    status_parser.add_argument(
        "--pipeline-state-dir",
        dest="pipeline_state_dir",
        default=None,
        metavar="PATH",
        help="Pipeline state directory, the TaskQueue state (default: derived from --exec-jsonl parent's parent / .pipeline-state)",
    )
    status_parser.add_argument(
        "--done-dir",
        default=None,
        metavar="PATH",
        help="Done directory (default: <exec.jsonl parent>/done)",
    )
    status_parser.add_argument(
        "--running-dir",
        default=None,
        metavar="PATH",
        help="Running directory (default: <exec.jsonl parent>/running)",
    )
    status_parser.add_argument(
        "--audit-path",
        default=None,
        metavar="PATH",
        help="Optional audit.jsonl for started_at / elapsed_sec on completed steps",
    )
    status_parser.set_defaults(func=cmd_status)
    return cast(argparse.ArgumentParser, status_parser)
