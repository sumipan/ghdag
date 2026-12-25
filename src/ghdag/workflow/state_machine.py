"""Config-driven label transition state machine.

Usage:
    python -m ghdag.workflow.state_machine transition --workflow <YAML> <issue_number> <target_label>
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import NoReturn

from ghdag.core.exceptions import (
    CliUsageError,
    ConfigError,
    GhdagError,
    InputFileNotFoundError,
    print_cli_error,
)
from ghdag.core.ports.forge import ForgePort
from ghdag.forge import get_forge
from ghdag.workflow.loader import load_workflow_file


def get_current_phase(
    labels: list[str],
    transitions: dict[str, list[str]],
) -> str | None:
    """Return the last (most advanced) phase label in transitions definition order.

    When labels contain several phase labels, the one that comes last in the insertion
    order of transitions (pipeline progression order) is the current phase. The order of
    the label list does not matter.
    """
    label_set = set(labels)
    current = None
    for phase in transitions:
        if phase in label_set:
            current = phase
    return current


def validate_transition(
    current_labels: list[str],
    target: str,
    transitions: dict[str, list[str]] | None = None,
    reset_label: str | None = None,
) -> tuple[bool, str]:
    """Return (is_valid, reason). Returns (True, "validation skipped") when transitions is None."""
    if transitions is None:
        return True, "validation skipped"

    if reset_label is not None and target == reset_label:
        return True, f"{reset_label} is valid from any state"

    current = get_current_phase(current_labels, transitions)
    if current is None:
        return False, "no phase label: cannot determine the source state"

    allowed = transitions.get(current, [])
    if target in allowed:
        return True, f"{current} -> {target}"

    return False, (
        f"invalid transition: {current} -> {target} is not allowed. "
        f"allowed targets: {allowed}"
    )


def _label_names(client: ForgePort, issue_number: int) -> list[str]:
    data = client.issue_get(issue_number, fields=["labels"])
    return [lbl["name"] for lbl in data.get("labels", [])]


class TransitionRefusedError(ConfigError):
    """A label transition was refused or was not applied (still a ``ValueError``)."""

    code = "TRANSITION_REFUSED"
    exit_code = 1


def transition(
    issue_number: int,
    target: str,
    transitions: dict[str, list[str]],
    reset_label: str | None = None,
) -> None:
    """Transition in 3 steps: validate -> relabel -> verify. Raises TransitionRefusedError (a ValueError) on failure."""
    client = get_forge()
    current_labels = _label_names(client, issue_number)

    valid, reason = validate_transition(
        current_labels, target, transitions, reset_label
    )
    if not valid:
        raise TransitionRefusedError(
            f"#{issue_number}: {reason}",
            hint="check the issue's current phase label and the workflow's transitions",
        )

    current_phase = get_current_phase(current_labels, transitions)
    if current_phase is not None:
        client.issue_update(
            issue_number,
            labels_remove=[current_phase],
            labels_add=[target],
        )
    else:
        client.issue_update(issue_number, labels_add=[target])

    new_labels = _label_names(client, issue_number)
    if target not in new_labels:
        raise TransitionRefusedError(
            f"#{issue_number}: {target} not found after adding the label. "
            f"current labels: {new_labels}",
            hint="the forge did not apply the label; check the issue's labels and retry",
        )


class _UsageParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise CliUsageError(message, hint=f"run '{self.prog} --help' for usage")


def _build_parser() -> argparse.ArgumentParser:
    parser = _UsageParser(
        prog="python -m ghdag.workflow.state_machine",
        description="Config-driven label transition state machine",
    )
    subparsers = parser.add_subparsers(dest="command", parser_class=_UsageParser)

    transition_parser = subparsers.add_parser("transition", help="Transition issue labels")
    transition_parser.add_argument(
        "--workflow", required=True, help="Path to workflow YAML file"
    )
    transition_parser.add_argument("issue_number", type=int)
    transition_parser.add_argument("target_label")
    return parser


def _run(argv: list[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command != "transition":
        raise CliUsageError(
            "a subcommand is required",
            hint=f"run '{parser.prog} --help' for usage",
        )

    workflow_path = Path(args.workflow)
    if not workflow_path.exists():
        raise InputFileNotFoundError(
            f"workflow file not found: {workflow_path}",
            hint=f"check the --workflow path: {workflow_path}",
        )

    if not workflow_path.is_file():
        raise ConfigError(
            f"workflow path is not a regular file: {workflow_path}",
            code="WORKFLOW_NOT_A_FILE",
            hint=f"pass a workflow YAML file to --workflow, not a directory: {workflow_path}",
        )

    config = load_workflow_file(workflow_path)
    if config.transitions is None:
        raise ConfigError(
            f"workflow {config.name} does not define transitions",
            code="WORKFLOW_TRANSITIONS_MISSING",
            hint=f"add a `transitions:` mapping to {workflow_path}",
        )

    try:
        transition(
            args.issue_number,
            args.target_label,
            config.transitions,
            config.reset_label,
        )
    except GhdagError:
        raise
    except (ValueError, RuntimeError) as e:
        raise GhdagError(
            str(e),
            code="TRANSITION_REFUSED",
            hint="check the issue's current phase label and the workflow's transitions",
        ) from e
    print(f"#{args.issue_number}: transitioned to {args.target_label}")
    return 0


def main(argv: list[str] | None = None) -> int:
    effective = sys.argv[1:] if argv is None else argv
    try:
        return _run(list(effective))
    except GhdagError as exc:
        print_cli_error(exc)
        return type(exc).exit_code


if __name__ == "__main__":
    sys.exit(main())
