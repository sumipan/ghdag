"""ghdag audit-query command."""

from __future__ import annotations

import argparse
import sys
from typing import cast

from ghdag.cli.argtypes import number_at_least
from ghdag.core.exceptions import CliUsageError, GhdagError, input_file_unreadable


def cmd_audit_query(args) -> None:
    """ghdag audit-query: query correlated events in audit.jsonl or detect bursts."""
    import json
    from datetime import datetime
    from pathlib import Path

    from ghdag.config.project import resolve_settings
    from ghdag.io.audit_query import (
        detect_correlation_bursts,
        find_audit_gaps,
        read_task_exit_events,
    )

    has_cid = args.correlation_id is not None
    has_burst = args.burst_detect
    has_gaps = args.check_gaps

    if sum((has_cid, has_burst, has_gaps)) > 1:
        raise CliUsageError(
            "--correlation-id, --burst-detect and --check-gaps are mutually exclusive",
            code="AUDIT_QUERY_MODE_CONFLICT",
            hint="example: ghdag audit-query --correlation-id <id>",
        )
    if not (has_cid or has_burst or has_gaps):
        raise CliUsageError(
            "one of --correlation-id, --burst-detect or --check-gaps is required",
            code="AUDIT_QUERY_MODE_REQUIRED",
            hint="example: ghdag audit-query --correlation-id <id>",
        )

    audit_path = Path(
        args.audit_path or resolve_settings().audit_path or "jobs/audit.jsonl"
    )

    if has_burst:
        try:
            bursts = detect_correlation_bursts(
                audit_path,
                window_sec=args.window_sec,
                threshold=args.threshold,
            )
        except GhdagError:
            raise
        except (OSError, UnicodeDecodeError) as exc:
            raise input_file_unreadable(audit_path, exc) from exc
        print(json.dumps(bursts, ensure_ascii=False))
        if bursts:
            sys.exit(1)
        return

    since_epoch = None
    if args.since is not None:
        try:
            since_epoch = datetime.fromisoformat(args.since).timestamp()
        except ValueError as exc:
            raise CliUsageError(
                f"invalid --since datetime: {exc}",
                code="AUDIT_QUERY_INVALID_SINCE",
                hint=(
                    "use an ISO 8601 datetime for --since, "
                    "for example 2026-01-01T00:00:00+00:00"
                ),
            ) from exc

    if has_gaps:
        state_dir = Path(args.state_dir) if args.state_dir else audit_path.parent
        try:
            gaps = find_audit_gaps(audit_path, state_dir=state_dir, since=since_epoch)
        except GhdagError:
            raise
        except (OSError, UnicodeDecodeError) as exc:
            raise input_file_unreadable(audit_path, exc) from exc
        print(json.dumps(gaps, ensure_ascii=False))
        if gaps:
            sys.exit(1)
        return

    try:
        events = read_task_exit_events(
            audit_path,
            correlation_id=args.correlation_id,
            since=since_epoch,
        )
    except GhdagError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise input_file_unreadable(audit_path, exc) from exc
    if getattr(args, "output_json", False):
        print(json.dumps(list(events), ensure_ascii=False))
        return
    for event in events:
        print(json.dumps(event, ensure_ascii=False))


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    audit_query_parser = subparsers.add_parser(
        "audit-query",
        allow_abbrev=False,
        help="Query audit.jsonl for correlation events or burst detection",
    )
    audit_query_parser.add_argument(
        "--correlation-id",
        default=None,
        dest="correlation_id",
        help="Filter events by correlation ID",
    )
    audit_query_parser.add_argument(
        "--burst-detect",
        action="store_true",
        dest="burst_detect",
        help="Detect correlation ID bursts (exit code 1 if found)",
    )
    audit_query_parser.add_argument(
        "--check-gaps",
        action="store_true",
        dest="check_gaps",
        help="Report tasks with missing audit records (exit code 1 if found)",
    )
    audit_query_parser.add_argument(
        "--state-dir",
        default=None,
        dest="state_dir",
        metavar="DIR",
        help=(
            "Queue directory with done/, running/, fanout-pending/ and "
            "quota-waiting/ (check-gaps only; default: parent of the audit path)"
        ),
    )
    audit_query_parser.add_argument(
        "--since",
        default=None,
        help="ISO 8601 datetime filter (correlation-id and check-gaps modes)",
    )
    audit_query_parser.add_argument(
        "--audit-path",
        default=None,
        dest="audit_path",
        help=(
            "Path to audit.jsonl (default: "
            ".ghdag/config.yml audit_path, or jobs/audit.jsonl)"
        ),
    )
    audit_query_parser.add_argument(
        "--window-sec",
        type=number_at_least(float, 0.01),
        default=600.0,
        dest="window_sec",
        help="Burst detection window in seconds (default: 600)",
    )
    audit_query_parser.add_argument(
        "--threshold",
        type=number_at_least(int, 1),
        default=10,
        help="Burst detection threshold (default: 10)",
    )
    audit_query_parser.set_defaults(func=cmd_audit_query)
    return cast(argparse.ArgumentParser, audit_query_parser)
