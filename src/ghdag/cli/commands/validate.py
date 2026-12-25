"""ghdag validate command — validate workflow YAML files in a directory."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ghdag.core.exceptions import CliUsageError

if TYPE_CHECKING:
    from ghdag.core.models.workflow import WorkflowConfig


def _redo_entries(
    loaded: dict[Path, WorkflowConfig], workflows_dir: Path
) -> list[dict[str, object]]:
    """One entry per check step (step with ``redo``) of the loaded workflows."""
    from ghdag.pipeline.llm_pipeline import redo_range

    entries: list[dict[str, object]] = []
    for path, wf in loaded.items():
        rel = path.relative_to(workflows_dir) if path.is_relative_to(workflows_dir) else path
        for handler_name, handler in wf.handlers.items():
            steps = handler.steps
            for index, step in enumerate(steps):
                if step.redo is None:
                    continue
                entries.append(
                    {
                        "file": str(rel),
                        "workflow": wf.name,
                        "handler": handler_name,
                        "check": step.id if step.id is not None else f"steps[{index}]",
                        "from": step.redo.from_step,
                        "max": step.redo.max,
                        "range": [
                            steps[i].id if steps[i].id is not None else f"steps[{i}]"
                            for i in redo_range(steps, index)
                        ],
                    }
                )
    return entries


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
    if not workflows_dir.is_dir():
        raise CliUsageError(
            f"not a directory: {workflows_dir}",
            code="WORKFLOWS_DIR_NOT_A_DIRECTORY",
            hint=(
                "pass the directory that contains the workflow files "
                "(<folder>/workflow.yml), not a single file"
            ),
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

    redo_entries = _redo_entries(load_result.loaded, workflows_dir)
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
        if redo_entries:
            payload["redo"] = redo_entries
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for redo in redo_entries:
            range_ids = cast("list[str]", redo["range"])
            print(
                f"{redo['file']}: redo[{redo['handler']}]: check={redo['check']} "
                f"from={redo['from']} max={redo['max']} range={', '.join(range_ids)}"
            )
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
            "(<folder>/workflow.yml)"
        ),
    )
    validate_parser.set_defaults(func=cmd_validate)
    return cast(argparse.ArgumentParser, validate_parser)
