"""ghdag validate command — validate workflow YAML files in a directory."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import cast

from ghdag.core.exceptions import CliUsageError


def cmd_validate(args) -> None:
    """Load every workflow YAML in workflows_dir and report validation errors."""
    from ghdag.workflow.loader import collect_workflows

    workflows_dir = Path(args.workflows_dir).resolve()
    if not workflows_dir.exists():
        raise CliUsageError(
            f"directory not found: {workflows_dir}",
            code="WORKFLOWS_DIR_NOT_FOUND",
            hint="pass the path to a directory containing workflow YAML files",
        )

    load_result = collect_workflows(workflows_dir)
    errors: list[dict[str, object]] = []
    workflow_names = [wf.name for wf in load_result.loaded.values()]
    for failure in load_result.failures:
        rel = failure.path.relative_to(workflows_dir)
        err = failure.error
        entry: dict[str, object] = {
            "file": str(rel),
            "code": err.code,
            "message": err.message,
        }
        if err.hint is not None:
            entry["hint"] = err.hint
        errors.append(entry)

    n_files = len(load_result.loaded) + len(load_result.failures)
    n_errors = len(errors)
    valid = n_errors == 0

    if args.output_json:
        payload = {
            "valid": valid,
            "files": n_files,
            "workflows": workflow_names,
            "errors": errors,
        }
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for error_entry in errors:
            file_name = error_entry["file"]
            code = error_entry["code"]
            message = error_entry["message"]
            print(f"{file_name}: error[{code}]: {message}")
            hint = error_entry.get("hint")
            if hint:
                print(f"  hint: {hint}")
        print(f"validated {n_files} file(s), {n_errors} error(s)")

    if n_errors > 0:
        raise SystemExit(3)


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    validate_parser = subparsers.add_parser(
        "validate",
        allow_abbrev=False,
        help="Validate workflow YAML files in a directory",
    )
    validate_parser.add_argument(
        "workflows_dir",
        help=(
            "Directory containing workflow definitions "
            "(top-level *.yml / *.yaml or */workflow.yml)"
        ),
    )
    validate_parser.set_defaults(func=cmd_validate)
    return cast(argparse.ArgumentParser, validate_parser)
