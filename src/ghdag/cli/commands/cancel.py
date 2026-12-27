"""ghdag dag cancel command."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import cast

from ghdag.dag import request_cancel


def cmd_cancel(args) -> None:
    """ghdag dag cancel: create the jobs/cancel/<uuid> control file (does not touch processes)."""
    uuid = args.uuid.strip()
    queue_dir = Path(args.state_dir or "jobs").resolve()
    request_cancel(queue_dir, uuid, require_running=True)
    if getattr(args, "output_json", False):
        print(json.dumps({"uuid": uuid, "cancel_requested": True}, ensure_ascii=False))
        return
    print(f"cancel requested: {uuid}")


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    cancel_parser = subparsers.add_parser(
        "cancel",
        allow_abbrev=False,
        help="Request cancellation of a running DAG task via jobs/cancel/<uuid>",
    )
    cancel_parser.add_argument("uuid", help="Task UUID to cancel")
    cancel_parser.add_argument(
        "--state-dir",
        default=None,
        dest="state_dir",
        metavar="DIR",
        help="State directory containing running/ and cancel/ (default: jobs)",
    )
    cancel_parser.set_defaults(func=cmd_cancel)
    return cast(argparse.ArgumentParser, cancel_parser)
