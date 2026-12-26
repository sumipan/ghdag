"""Summarize task metrics from state_dir/metrics.jsonl.

Entries: ``ghdag metrics`` and ``python -m ghdag.cli.commands.metrics``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from ghdag.cli.main import _GhdagArgumentParser, _print_error
from ghdag.core.exceptions import CliUsageError, GhdagError
from ghdag.metrics.parsers import numeric_or_zero

_NUMERIC_FIELDS = (
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "num_turns",
)


def correlation_group(correlation_id: str | None) -> str | None:
    if correlation_id is None:
        return None
    return ":".join(correlation_id.split(":", 2)[:2])


def _parse_optional_date(value: str | None, flag: str) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CliUsageError(
            f"invalid {flag} date: {value!r} (expected YYYY-MM-DD)",
            code="METRICS_INVALID_DATE",
        ) from exc


def _is_task_row(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    uuid = row.get("uuid")
    timestamp = row.get("timestamp")
    return isinstance(uuid, str) and isinstance(timestamp, str)


def _group_key(row: dict[str, Any], group_by: str) -> Any:
    if group_by == "correlation":
        return correlation_group(row.get("correlation_id"))
    if group_by == "engine":
        return row.get("engine")
    if group_by == "model":
        return row.get("model")
    if group_by == "day":
        return row["timestamp"][:10]
    raise ValueError(f"unknown group_by: {group_by}")


def _new_bucket() -> dict[str, float]:
    return {field: 0.0 for field in _NUMERIC_FIELDS} | {"count": 0.0}


def summarize(
    path: Path,
    *,
    since: date | None,
    until: date | None,
    group_by: str,
) -> dict[str, Any]:
    totals = _new_bucket()
    groups: dict[Any, dict[str, float]] = defaultdict(_new_bucket)

    with path.open(encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not _is_task_row(parsed):
                continue

            day = parsed["timestamp"][:10]
            if since is not None and day < since.isoformat():
                continue
            if until is not None and day > until.isoformat():
                continue

            key = _group_key(parsed, group_by)
            bucket = groups[key]
            bucket["count"] += 1
            totals["count"] += 1
            for field in _NUMERIC_FIELDS:
                amount = numeric_or_zero(parsed.get(field))
                bucket[field] += amount
                totals[field] += amount

    rows: list[dict[str, Any]] = []
    total_cost = totals["cost_usd"]
    for key, bucket in groups.items():
        cost_usd = bucket["cost_usd"]
        if total_cost == 0:
            cost_share = 0.0
        else:
            cost_share = cost_usd / total_cost * 100
        rows.append(
            {
                "key": key,
                "count": int(bucket["count"]),
                "cost_usd": cost_usd,
                "cost_share": cost_share,
                "input_tokens": int(bucket["input_tokens"]),
                "output_tokens": int(bucket["output_tokens"]),
                "cache_read_tokens": int(bucket["cache_read_tokens"]),
                "cache_creation_tokens": int(bucket["cache_creation_tokens"]),
                "num_turns": int(bucket["num_turns"]),
            }
        )

    def sort_key(row: dict[str, Any]) -> tuple[float, float, tuple[bool, str]]:
        key = row["key"]
        key_sort: tuple[bool, str] = (key is None, "" if key is None else str(key))
        return (-row["cost_usd"], -row["count"], key_sort)

    rows.sort(key=sort_key)

    total_out = {
        "count": int(totals["count"]),
        "cost_usd": totals["cost_usd"],
        "input_tokens": int(totals["input_tokens"]),
        "output_tokens": int(totals["output_tokens"]),
        "cache_read_tokens": int(totals["cache_read_tokens"]),
        "cache_creation_tokens": int(totals["cache_creation_tokens"]),
        "num_turns": int(totals["num_turns"]),
    }
    return {"group_by": group_by, "rows": rows, "total": total_out}


def _print_table(result: dict[str, Any]) -> None:
    for row in result["rows"]:
        key = "null" if row["key"] is None else row["key"]
        print(
            f"{key}\t"
            f"count={row['count']}\t"
            f"cost_usd={row['cost_usd']}\t"
            f"cost_share={row['cost_share']:.1f}\t"
            f"input_tokens={row['input_tokens']}\t"
            f"output_tokens={row['output_tokens']}\t"
            f"cache_read_tokens={row['cache_read_tokens']}\t"
            f"cache_creation_tokens={row['cache_creation_tokens']}\t"
            f"num_turns={row['num_turns']}"
        )


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "state_dir",
        help="Directory containing metrics.jsonl (same as ghdag run state_dir)",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Include rows on or after this date (YYYY-MM-DD, recorded timestamp)",
    )
    parser.add_argument(
        "--until",
        default=None,
        help="Include rows on or before this date (YYYY-MM-DD, recorded timestamp)",
    )
    parser.add_argument(
        "--group-by",
        default="correlation",
        choices=("correlation", "engine", "model", "day"),
        dest="group_by",
        help="Aggregation key (default: correlation)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="Emit JSON summary",
    )


def cmd_metrics(args: argparse.Namespace) -> int:
    metrics_path = Path(args.state_dir) / "metrics.jsonl"
    if not metrics_path.is_file():
        raise GhdagError(
            f"metrics file not found: {metrics_path}",
            code="METRICS_NOT_FOUND",
            hint="run ghdag run (or ensure state_dir contains metrics.jsonl)",
        )

    since = _parse_optional_date(args.since, "--since")
    until = _parse_optional_date(args.until, "--until")
    result = summarize(
        metrics_path,
        since=since,
        until=until,
        group_by=args.group_by,
    )

    if args.output_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_table(result)
    return 0


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "metrics",
        allow_abbrev=False,
        help="Summarize metrics.jsonl under a state directory",
    )
    _add_arguments(parser)
    parser.set_defaults(func=cmd_metrics)
    return parser


def main(argv: list[str] | None = None) -> None:
    effective_argv = sys.argv[1:] if argv is None else argv
    output_json = "--json" in effective_argv

    parser = _GhdagArgumentParser(
        prog="python -m ghdag.cli.commands.metrics",
        description="Summarize metrics.jsonl under a ghdag state directory",
    )
    _add_arguments(parser)

    try:
        args = parser.parse_args(argv)
        cmd_metrics(args)
    except GhdagError as exc:
        _print_error(exc, output_json=output_json)
        raise SystemExit(exc.exit_code) from None
    raise SystemExit(0)


if __name__ == "__main__":
    main()
