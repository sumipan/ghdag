"""workflow/loader.py — directory YAML loading and validation"""

from __future__ import annotations

import logging
import re
import shlex
import shutil
import string
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from ghdag.core.capabilities import PERMISSIONS
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import ConfigError, InputFileNotFoundError
from ghdag.core.models.workflow import (
    HANDLER_KEYS,
    NONTERMINAL_CLOSED_KEYS,
    ON_TRIGGER_KEYS,
    ORDER_TEMPLATE_STEP_SUFFIXES,
    ORDER_TEMPLATE_VARIABLES,
    REDO_KEYS,
    STEP_KEYS,
    TRIGGER_KEYS,
    WORKFLOW_KEYS,
    HandlerConfig,
    NonterminalClosedConfig,
    OnTriggerConfig,
    RedoConfig,
    StepConfig,
    TriggerConfig,
    WorkflowConfig,
)

logger = logging.getLogger(__name__)

_ROUTE_ITEM_KEYS = frozenset({"engine", "model"})
_STEP_TEMPLATE_KEY_EXAMPLES = {
    "node_label": "'gpu' or '${node}'",
    "node_group": "'impl' or '${pipeline_id}'",
}


def _validate_step_template_key(
    key: str,
    value: object,
    *,
    handler_name: str,
    step_index: int,
    filename: str,
) -> None:
    code = f"STEP_{key.upper()}_INVALID"
    hint = f"{key} must be a non-empty string, e.g. {_STEP_TEMPLATE_KEY_EXAMPLES[key]}"
    where = f"handler '{handler_name}' step[{step_index}].{key}"
    if not isinstance(value, str):
        raise ValidationError(
            f"{where} must be a string: {filename}", code=code, hint=hint,
        )
    tmpl = string.Template(value)
    if not tmpl.is_valid():
        raise ValidationError(
            f"{where} has invalid template syntax: {filename}", code=code, hint=hint,
        )
    if not tmpl.get_identifiers() and not value.strip():
        raise ValidationError(
            f"{where} must not be empty: {filename}", code=code, hint=hint,
        )


def _step_primary_engine(step: dict) -> str:
    route = step.get("route")
    if isinstance(route, list) and route:
        first = route[0]
        if isinstance(first, dict) and "engine" in first:
            return str(first["engine"])
    return str(step.get("engine", "claude"))


def _validate_step_engine_model(
    *,
    engine: str,
    has_model: bool,
    handler_name: str,
    step_index: int,
    filename: str,
    path_suffix: str,
) -> None:
    if engine not in ENGINE_SPECS:
        raise ValidationError(
            f"handler '{handler_name}' step[{step_index}]{path_suffix} "
            f"has unknown engine {engine!r}: {filename}",
            code="STEP_ENGINE_UNKNOWN",
            hint=f"available engines: {', '.join(sorted(ENGINE_SPECS))}",
        )
    if ENGINE_SPECS[engine].model_flag is not None and not has_model:
        step_id = path_suffix or str(step_index)
        raise ValidationError(
            f"handler '{handler_name}' step[{step_index}]{path_suffix} "
            f"requires 'model': {filename}",
            code="STEP_MODEL_REQUIRED",
            hint=f"every non-shell step needs model: {step_id}",
        )


class ValidationError(ConfigError):
    """Raised when workflow YAML fails validation."""

    code = "WORKFLOW_INVALID"


def _type_error(
    filename: str,
    path: str,
    expected: str,
    value: object,
    hint: str,
    code: str = "WORKFLOW_INVALID",
) -> ValidationError:
    return ValidationError(
        f"{filename}: {path} must be {expected} (got {type(value).__name__})",
        code=code,
        hint=hint,
    )


def _require_str(
    value: object, *, path: str, filename: str, hint: str, code: str = "WORKFLOW_INVALID"
) -> None:
    if not isinstance(value, str):
        raise _type_error(filename, path, "a string", value, hint, code)


def _require_mapping(value: object, *, path: str, filename: str, hint: str) -> None:
    if not isinstance(value, dict):
        raise _type_error(filename, path, "a mapping", value, hint)


def _require_str_list(value: object, *, path: str, filename: str, hint: str) -> None:
    if not isinstance(value, list):
        raise _type_error(filename, path, "a list of strings", value, hint)
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise _type_error(filename, f"{path}[{index}]", "a string", item, hint)


def _require_keys_str(
    mapping: dict, keys: Iterable[str], *, path: str, filename: str, hints: dict[str, str]
) -> None:
    for key in keys:
        if key in mapping:
            _require_str(
                mapping[key],
                path=f"{path}.{key}" if path else key,
                filename=filename,
                hint=hints[key],
            )


_TRIGGER_HINT = "triggers: [{label: <label>, handler: <handler name>}]"
_HANDLER_HINT = (
    "handlers: {<name>: {steps: [{template: <name>, model: <model>}]}} "
    "or {<name>: {type: reset}}"
)
_STEP_STR_HINTS = {
    "id": "id: <step id>",
    "template": "template: <name>",
    "model": "model: <model id>",
    "engine": "engine: <engine>",
    "resume_from": "resume_from: <step id>",
    "render": "render: frozen or render: live",
}
_STEP_LIST_HINTS = {
    "depends": "depends: [<step id>, ...]",
    "env_passthrough": "env_passthrough: [<VARIABLE>, ...]",
}
_TOP_STR_HINTS = {
    "name": "name: <workflow name>",
    "template_dir": "template_dir: <string>",
    "label_namespace": "label_namespace: <string>",
    "reset_label": "reset_label: <string>",
}


@dataclass(frozen=True)
class WorkflowLoadFailure:
    path: Path
    workflow_name: str | None
    error: ValidationError


@dataclass(frozen=True)
class WorkflowLoadResult:
    loaded: dict[Path, WorkflowConfig]
    failures: list[WorkflowLoadFailure]


def _peek_workflow_name(path: Path) -> str | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        return None
    if isinstance(data, dict):
        name = data.get("name")
        if isinstance(name, str):
            return name
    return None


def workflow_file_paths(directory: Path) -> list[Path]:
    """Return workflow definition paths under directory in loader order."""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    nested: list[Path] = []
    for child in sorted(directory.iterdir()):
        if not child.is_dir():
            continue
        candidate = child / "workflow.yml"
        if candidate.is_file():
            nested.append(candidate)
    return nested


def _flat_file_failures(directory: Path) -> list[WorkflowLoadFailure]:
    """Report top-level *.yml / *.yaml as misplaced workflow definitions."""
    directory = Path(directory)
    base = directory.resolve()
    failures: list[WorkflowLoadFailure] = []
    for path in sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml")):
        stem = path.stem
        hint = f"move {path.name} to {stem}/workflow.yml"
        err = ValidationError(
            f"workflow definition must be in a folder as workflow.yml, not {path.name}",
            code="WORKFLOW_FILE_MISPLACED",
            hint=hint,
        )
        failures.append(
            WorkflowLoadFailure(
                path=base / path.name,
                workflow_name=_peek_workflow_name(path),
                error=err,
            )
        )
    return failures


def _workflow_relative_key(base: Path, path: Path, directory: Path) -> Path:
    return base / path.relative_to(directory)


def _duplicate_workflow_names(
    loaded: dict[Path, WorkflowConfig],
) -> dict[str, list[Path]]:
    by_name: dict[str, list[Path]] = {}
    for path, config in loaded.items():
        by_name.setdefault(config.name, []).append(path)
    return {
        name: sorted(paths)
        for name, paths in by_name.items()
        if len(paths) >= 2
    }


def _duplicate_name_error(
    name: str,
    paths: list[Path],
    *,
    directory: Path,
) -> ValidationError:
    base = directory.resolve()
    rel_paths = [
        str(p.relative_to(base)) for p in sorted(paths, key=lambda p: str(p.relative_to(base)))
    ]
    joined = ", ".join(rel_paths)
    return ValidationError(
        f"workflow name {name!r} is defined in more than one file: {joined}",
        code="WORKFLOW_NAME_DUPLICATE",
        hint=(
            "keep one definition per workflow name; "
            f"remove or rename all but one of: {joined}"
        ),
    )


def _apply_duplicate_name_failures(
    loaded: dict[Path, WorkflowConfig],
    failures: list[WorkflowLoadFailure],
    *,
    directory: Path,
) -> None:
    for name, paths in _duplicate_workflow_names(loaded).items():
        err = _duplicate_name_error(name, paths, directory=directory)
        for path in paths:
            loaded.pop(path, None)
            failures.append(
                WorkflowLoadFailure(path=path, workflow_name=name, error=err)
            )


def collect_workflows(directory: str | Path) -> WorkflowLoadResult:
    """Load each workflow file independently, collecting validation failures."""
    directory = Path(directory)
    if not directory.exists():
        raise InputFileNotFoundError(
            f"Directory not found: {directory}",
            hint="Check the path exists and is a directory",
        )

    base = directory.resolve()
    loaded: dict[Path, WorkflowConfig] = {}
    failures: list[WorkflowLoadFailure] = list(_flat_file_failures(directory))
    for path in workflow_file_paths(directory):
        resolved_path = _workflow_relative_key(base, path, directory)
        try:
            loaded[resolved_path] = load_workflow_file(path)
        except ValidationError as exc:
            failures.append(
                WorkflowLoadFailure(
                    path=resolved_path,
                    workflow_name=_peek_workflow_name(path),
                    error=exc,
                )
            )
    _apply_duplicate_name_failures(loaded, failures, directory=directory)
    return WorkflowLoadResult(loaded=loaded, failures=failures)


def report_load_failures(
    failures: list[WorkflowLoadFailure],
    audit_path: Path,
    *,
    directory: Path,
) -> None:
    """Log and audit each workflow load failure."""
    from ghdag.io.audit import write_workflow_load_failed_audit

    base = directory.resolve()
    for failure in failures:
        rel = failure.path.relative_to(base)
        err = failure.error
        hint = err.hint or "fix the workflow file"
        logger.warning(
            "workflow load failed (%s): %s (%s)",
            rel,
            err.message,
            hint,
        )
        write_workflow_load_failed_audit(
            audit_path,
            file=str(rel),
            workflow=failure.workflow_name,
            code=err.code,
            message=err.message,
            hint=err.hint,
        )


def load_workflows(directory: str | Path) -> list[WorkflowConfig]:
    """Load folder workflow.yml definitions under the given directory.

    Args:
        directory: directory containing one folder per workflow, each with workflow.yml
    Returns:
        list of WorkflowConfig
    Raises:
        InputFileNotFoundError: directory does not exist (a FileNotFoundError)
        ValidationError: YAML parse error or missing required fields
    """
    directory = Path(directory)
    if not directory.exists():
        raise InputFileNotFoundError(
            f"Directory not found: {directory}",
            hint="Check the path exists and is a directory",
        )

    flat_failures = _flat_file_failures(directory)
    if flat_failures:
        raise flat_failures[0].error

    base = directory.resolve()
    loaded: dict[Path, WorkflowConfig] = {}
    for path in workflow_file_paths(directory):
        resolved_path = _workflow_relative_key(base, path, directory)
        loaded[resolved_path] = load_workflow_file(path)
    duplicates = _duplicate_workflow_names(loaded)
    if duplicates:
        for path in workflow_file_paths(directory):
            resolved_path = _workflow_relative_key(base, path, directory)
            config = loaded.get(resolved_path)
            if config is not None and config.name in duplicates:
                raise _duplicate_name_error(
                    config.name,
                    duplicates[config.name],
                    directory=directory,
                )
    return [
        loaded[_workflow_relative_key(base, path, directory)]
        for path in workflow_file_paths(directory)
        if _workflow_relative_key(base, path, directory) in loaded
    ]


def load_workflow_file(path: str | Path) -> WorkflowConfig:
    """Load and validate one workflow YAML file."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise InputFileNotFoundError(
            f"workflow file not found: {path}",
            hint="check the path; a workflow lives at <dir>/<folder>/workflow.yml",
        ) from e
    except UnicodeDecodeError as e:
        raise ValidationError(
            f"YAML parse error ({path}): file is not valid UTF-8: {e}",
            code="WORKFLOW_YAML_PARSE",
            hint=f"save {path} as UTF-8",
        ) from e
    except yaml.YAMLError as e:
        raise ValidationError(
            f"YAML parse error ({path.name}): {e}",
            code="WORKFLOW_YAML_PARSE",
            hint="fix the YAML syntax at the reported line; see ghdag schema show workflow-config",
        ) from e

    if not isinstance(data, dict):
        raise ValidationError(
            f"YAML root must be a mapping: {path.name}",
            hint="the file must be a mapping with name, triggers and handlers; see ghdag schema show workflow-config",
        )

    workflow_dir = path.parent.resolve()
    filename = path.name
    _validate(data, filename)
    config = _parse(data, workflow_dir=workflow_dir)
    _validate_handler_depends(config, filename)
    _validate_references(config, workflow_dir=workflow_dir)
    return config


def _validate_handler_depends(config: WorkflowConfig, filename: str) -> None:
    from ghdag.pipeline.llm_pipeline import DependencyError, validate_depends

    for handler_name, handler in config.handlers.items():
        try:
            validate_depends(handler.steps)
        except DependencyError as exc:
            raise ValidationError(
                f"{filename}: handler '{handler_name}': {exc.message}",
                code=exc.code,
                hint=exc.hint,
            ) from exc


def _reject_unknown_keys(
    mapping: dict, allowed: frozenset[str], path: str, filename: str
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        unknown_paths = ", ".join(f"{path}.{key}" for key in unknown)
        allowed_hint = ", ".join(sorted(allowed))
        raise ValidationError(
            f"{filename}: unknown key(s) in {path}: {unknown_paths}.",
            code="WORKFLOW_UNKNOWN_KEY",
            hint=f"Allowed: {allowed_hint}",
        )


def _validate_step_redo(redo: object, *, path: str, filename: str) -> None:
    """Check the shape of a step's ``redo: {from: <step id>, max: <int >= 1>}``."""
    if not isinstance(redo, dict):
        raise ValidationError(
            f"{filename}: {path} must be a mapping with 'from' and 'max'",
            code="STEP_REDO_INVALID",
            hint="redo: {from: <step id>, max: 1} (from names an earlier step id; max is an integer >= 1)",
        )
    _reject_unknown_keys(redo, REDO_KEYS, path, filename)
    from_step = redo.get("from")
    if not isinstance(from_step, str) or not from_step:
        raise ValidationError(
            f"{filename}: {path}.from is required and must be a step id",
            code="STEP_REDO_INVALID",
            hint="redo: {from: <step id>, max: 1} (from names an earlier step id; max is an integer >= 1)",
        )
    max_redo = redo.get("max")
    if not isinstance(max_redo, int) or isinstance(max_redo, bool) or max_redo < 1:
        raise ValidationError(
            f"{filename}: {path}.max must be an integer >= 1 (got {max_redo!r})",
            code="STEP_REDO_INVALID",
            hint="redo: {from: <step id>, max: 1} (from names an earlier step id; max is an integer >= 1)",
        )


def _validate(data: dict, filename: str) -> None:
    """Check for required fields."""
    _reject_unknown_keys(data, WORKFLOW_KEYS, "workflow", filename)
    if "name" not in data:
        raise ValidationError(
            f"'name' field is required: {filename}",
            hint="add a top-level key: name: <workflow name>",
        )
    _require_keys_str(
        data, ("name", "template_dir", "label_namespace", "reset_label"),
        path="", filename=filename, hints=_TOP_STR_HINTS,
    )
    if "triggers" in data and not isinstance(data["triggers"], list):
        raise _type_error(filename, "triggers", "a list", data["triggers"], _TRIGGER_HINT)
    if "polling_interval" in data:
        pi = data["polling_interval"]
        if not isinstance(pi, int) or isinstance(pi, bool) or pi < 0:
            raise _type_error(
                filename, "polling_interval", "an integer >= 0", pi,
                "polling_interval: <seconds, integer >= 0> (default 30)",
            )
    if "transitions" in data:
        transitions = data["transitions"]
        hint = "transitions: {<label>: [<label>, ...]}"
        _require_mapping(transitions, path="transitions", filename=filename, hint=hint)
        for label, targets in transitions.items():
            _require_str_list(
                targets, path=f"transitions.{label}", filename=filename, hint=hint
            )
    if "triggers" not in data or not data["triggers"]:
        raise ValidationError(
            f"'triggers' field is required and must not be empty: {filename}",
            hint="triggers: [{label: <label>, handler: <handler name>}]",
        )
    if "handlers" not in data or data["handlers"] is None:
        raise ValidationError(
            f"'handlers' field is required: {filename}",
            hint="handlers: {<handler name>: {steps: [{template: <name>, model: <model>}]}}",
        )

    # validate each trigger entry
    for i, trigger in enumerate(data["triggers"]):
        if not isinstance(trigger, dict):
            raise ValidationError(
                f"triggers[{i}] must be a mapping: {filename}",
                hint="triggers: [{label: <label>, handler: <handler name>}]",
            )
        _reject_unknown_keys(trigger, TRIGGER_KEYS, f"triggers[{i}]", filename)
        if "label" not in trigger:
            raise ValidationError(
                f"triggers[{i}] requires 'label': {filename}",
                hint="triggers: [{label: <label>, handler: <handler name>}]",
            )
        if "handler" not in trigger:
            raise ValidationError(
                f"triggers[{i}] requires 'handler': {filename}",
                hint="triggers: [{label: <label>, handler: <handler name>}]",
            )
        for tkey in ("label", "handler"):
            _require_str(
                trigger[tkey], path=f"triggers[{i}].{tkey}", filename=filename,
                hint=_TRIGGER_HINT,
            )

    # validate each handler entry
    handlers = data["handlers"]
    if not isinstance(handlers, dict):
        raise ValidationError(
            f"'handlers' must be a mapping: {filename}",
            hint="handlers: {<handler name>: {steps: [{template: <name>, model: <model>}]}}",
        )

    for handler_name, handler_data in handlers.items():
        handler_path = f"handlers.{handler_name}"
        if not isinstance(handler_data, dict):
            raise ValidationError(
                f"{filename}: handler '{handler_name}' ({handler_path}) must be a mapping "
                f"(got {type(handler_data).__name__})",
                hint=_HANDLER_HINT,
            )
        _reject_unknown_keys(handler_data, HANDLER_KEYS, handler_path, filename)
        _require_keys_str(
            handler_data, ("type", "context_hook"), path=handler_path, filename=filename,
            hints={"type": "type: reset", "context_hook": "context_hook: <shell command>"},
        )
        if "on_trigger" in handler_data:
            on_trigger = handler_data["on_trigger"]
            on_trigger_path = f"{handler_path}.on_trigger"
            _require_mapping(
                on_trigger, path=on_trigger_path, filename=filename,
                hint="on_trigger: {issue_context: true}",
            )
            _reject_unknown_keys(on_trigger, ON_TRIGGER_KEYS, on_trigger_path, filename)
            if "issue_context" in on_trigger and not isinstance(
                on_trigger["issue_context"], bool
            ):
                raise _type_error(
                    filename, f"{on_trigger_path}.issue_context", "a boolean",
                    on_trigger["issue_context"],
                    "issue_context: true or issue_context: false",
                )
        if (
            handler_data.get("type") == "reset"
            and "steps" in handler_data
            and not isinstance(handler_data["steps"], list)
        ):
            raise _type_error(
                filename, f"{handler_path}.steps", "a list", handler_data["steps"],
                "steps: [{template: <name>, model: <model>}] (or set type: reset)",
            )

        # reset handlers do not require steps
        handler_type = handler_data.get("type")
        if handler_type == "reset":
            continue

        steps = handler_data.get("steps")
        if steps is None:
            raise ValidationError(
                f"handler '{handler_name}' requires 'steps': {filename}",
                hint="steps: [{template: <name>, model: <model>}] (or set type: reset)",
            )
        if not isinstance(steps, list):
            raise ValidationError(
                f"handler '{handler_name}' 'steps' must be a list: {filename}",
                hint="steps: [{template: <name>, model: <model>}] (or set type: reset)",
            )

        step_engine_by_id: dict[str, str] = {}
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}] must be a mapping: {filename}",
                    hint="each step is a mapping such as {template: <name>, model: <model>}",
                )
            _reject_unknown_keys(
                step,
                STEP_KEYS,
                f"{handler_path}.steps[{i}]",
                filename,
            )
            if "template" not in step:
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}] requires 'template': {filename}",
                    code="STEP_TEMPLATE_REQUIRED",
                    hint="add template: <name> (read from <template_dir>/<name>.md)",
                )
            step_path = f"{handler_path}.steps[{i}]"
            _require_keys_str(
                step,
                ("id", "template", "model", "engine", "resume_from", "render"),
                path=step_path, filename=filename, hints=_STEP_STR_HINTS,
            )
            if "permission" in step:
                _require_str(
                    step["permission"], path=f"{step_path}.permission", filename=filename,
                    hint=f"permission: <preset> ({', '.join(sorted(PERMISSIONS))})",
                )
            for lkey, lhint in _STEP_LIST_HINTS.items():
                if lkey in step:
                    _require_str_list(
                        step[lkey], path=f"{step_path}.{lkey}", filename=filename, hint=lhint
                    )
            has_route = "route" in step
            has_engine = "engine" in step
            has_model = "model" in step
            if has_route and (has_engine or has_model):
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}] must not set 'route' "
                    f"together with 'engine' or 'model': {filename}",
                    code="STEP_ROUTE_INVALID",
                    hint="use route: [{engine: <engine>, model: <model>}] or engine/model on the step, not both",
                )
            render = step.get("render", "frozen")
            if has_route and render == "live":
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].render=live cannot be used "
                    f"with 'route': {filename}",
                    code="STEP_ROUTE_INVALID",
                    hint="remove route or set render: frozen",
                )
            route_data = step.get("route")
            if has_route:
                if not isinstance(route_data, list) or len(route_data) == 0:
                    raise ValidationError(
                        f"handler '{handler_name}' step[{i}].route must be a "
                        f"non-empty list: {filename}",
                        code="STEP_ROUTE_INVALID",
                        hint="route: [{engine: <engine>, model: <model>}, ...]",
                    )
                for j, item in enumerate(route_data):
                    if not isinstance(item, dict):
                        raise ValidationError(
                            f"handler '{handler_name}' step[{i}].route[{j}] "
                            f"must be a mapping: {filename}",
                            code="STEP_ROUTE_INVALID",
                            hint="route: [{engine: <engine>, model: <model>}, ...]",
                        )
                    unknown_route = sorted(set(item) - _ROUTE_ITEM_KEYS)
                    if unknown_route:
                        unknown_paths = ", ".join(unknown_route)
                        raise ValidationError(
                            f"handler '{handler_name}' step[{i}].route[{j}] "
                            f"has unknown key(s): {unknown_paths}: {filename}",
                            code="STEP_ROUTE_INVALID",
                            hint="route: [{engine: <engine>, model: <model>}, ...]",
                        )
                    route_hint = "route: [{engine: <engine>, model: <model>}, ...]"
                    if "engine" not in item:
                        raise ValidationError(
                            f"{filename}: {step_path}.route[{j}] requires 'engine'",
                            code="STEP_ROUTE_INVALID",
                            hint=route_hint,
                        )
                    for rkey in ("engine", "model"):
                        if rkey in item:
                            _require_str(
                                item[rkey],
                                path=f"{step_path}.route[{j}].{rkey}",
                                filename=filename,
                                hint=route_hint,
                                code="STEP_ROUTE_INVALID",
                            )
                    cand_engine = item["engine"]
                    _validate_step_engine_model(
                        engine=cand_engine,
                        has_model="model" in item,
                        handler_name=handler_name,
                        step_index=i,
                        filename=filename,
                        path_suffix=f".route[{j}]",
                    )
            else:
                engine = str(step.get("engine", "claude"))
                _validate_step_engine_model(
                    engine=engine,
                    has_model=has_model,
                    handler_name=handler_name,
                    step_index=i,
                    filename=filename,
                    path_suffix="",
                )
            permission = step.get("permission")
            if permission is not None and permission not in PERMISSIONS:
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}] has unknown permission "
                    f"preset {permission!r}: {filename}",
                    code="STEP_PERMISSION_UNKNOWN",
                    hint=f"available presets: {', '.join(sorted(PERMISSIONS))}",
                )
            if render not in ("frozen", "live"):
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].render must be 'frozen' or 'live' "
                    f"(got {render!r}): {filename}",
                    hint="render: frozen or render: live",
                )
            for key in ("node_label", "node_group"):
                if key in step:
                    _validate_step_template_key(
                        key,
                        step[key],
                        handler_name=handler_name,
                        step_index=i,
                        filename=filename,
                    )
            if "redo" in step:
                _validate_step_redo(
                    step["redo"],
                    path=f"{handler_path}.steps[{i}].redo",
                    filename=filename,
                )
            step_id = step.get("id")
            if isinstance(step_id, str):
                step_engine_by_id[step_id] = _step_primary_engine(step)

        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            resume_from = step.get("resume_from")
            if resume_from is None:
                continue
            if not isinstance(resume_from, str):
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].resume_from must be a string: {filename}",
                    hint="resume_from: <id of an earlier step in this handler with the same engine>",
                )
            if resume_from not in step_engine_by_id:
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].resume_from references unknown step id "
                    f"{resume_from!r}: {filename}",
                    code="STEP_RESUME_FROM_INVALID",
                    hint="resume_from: <id of an earlier step in this handler with the same engine>",
                )
            step_engine = _step_primary_engine(step)
            parent_engine = step_engine_by_id[resume_from]
            if step_engine != parent_engine:
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].resume_from requires same engine "
                    f"(self={step_engine!r}, parent={parent_engine!r}): {filename}",
                    code="STEP_RESUME_FROM_INVALID",
                    hint="resume_from: <id of an earlier step in this handler with the same engine>",
                )

        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            resume_from = step.get("resume_from")
            resume_from_task = step.get("resume_from_task")
            resume_required = step.get("resume_required", False)
            if not isinstance(resume_required, bool):
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].resume_required must be a boolean: "
                    f"{filename}",
                    code="STEP_RESUME_FROM_INVALID",
                    hint="resume_required: true or resume_required: false",
                )
            if resume_from is not None and resume_from_task is not None:
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}] cannot set both resume_from and "
                    f"resume_from_task: {filename}",
                    code="STEP_RESUME_FROM_INVALID",
                    hint="set only one of resume_from or resume_from_task",
                )
            if resume_required and resume_from is None and resume_from_task is None:
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].resume_required requires "
                    f"resume_from or resume_from_task: {filename}",
                    code="STEP_RESUME_FROM_INVALID",
                    hint="add resume_from: <step id> or resume_from_task: <task>, or remove resume_required",
                )
            if "resume_from_task" not in step:
                continue
            if not isinstance(resume_from_task, str) or not resume_from_task.strip():
                raise ValidationError(
                    f"handler '{handler_name}' step[{i}].resume_from_task must be a "
                    f"non-empty string: {filename}",
                    code="STEP_RESUME_FROM_INVALID",
                    hint="resume_from_task: <non-empty string>",
                )

    handler_names = set(data["handlers"].keys())
    for i, t in enumerate(data["triggers"]):
        if t["handler"] not in handler_names:
            available = ", ".join(sorted(handler_names))
            raise ValidationError(
                f"{filename}: triggers[{i}].handler '{t['handler']}' is not defined in handlers",
                code="TRIGGER_HANDLER_UNDEFINED",
                hint=f"available: {available}",
            )

    if "nonterminal_closed" in data:
        nonterminal_closed = data["nonterminal_closed"]
        if not isinstance(nonterminal_closed, dict):
            raise ValidationError(
                f"'nonterminal_closed' must be a mapping: {filename}",
                hint="nonterminal_closed: {action: reopen, terminal_labels: [<label>]}",
            )
        _reject_unknown_keys(
            nonterminal_closed,
            NONTERMINAL_CLOSED_KEYS,
            "nonterminal_closed",
            filename,
        )
        action = nonterminal_closed.get("action")
        if action not in ("reopen", "trigger"):
            raise ValidationError(
                f"'nonterminal_closed.action' must be 'reopen' or 'trigger': {filename}",
                hint="action: reopen or action: trigger",
            )
        terminal_labels = nonterminal_closed.get("terminal_labels")
        if not terminal_labels or not isinstance(terminal_labels, list):
            raise ValidationError(
                f"'nonterminal_closed.terminal_labels' is required and must be a list: {filename}",
                hint="terminal_labels: [<label>, ...]",
            )
        _require_str_list(
            terminal_labels, path="nonterminal_closed.terminal_labels",
            filename=filename, hint="terminal_labels: [<label>, ...]",
        )
        if "trigger" in nonterminal_closed:
            _require_str(
                nonterminal_closed["trigger"], path="nonterminal_closed.trigger",
                filename=filename, hint="trigger: <label>",
            )
        if action == "trigger" and not nonterminal_closed.get("trigger"):
            raise ValidationError(
                f"'nonterminal_closed.trigger' is required when action is 'trigger': {filename}",
                hint="add trigger: <label>, or use action: reopen",
            )


_RESULT_VAR_RE = re.compile(r"\$\{(\w+)_result_(filename|content)\}")


_CONTEXT_HOOK_HINTS = {
    "workflow_dir": "use $GHDAG_WORKFLOW_DIR, which ghdag sets for the hook",
    "issue_number": "ghdag appends the issue number as the last argument of the command; read it there",
}
_WORD_CHARS = frozenset(string.ascii_letters + string.digits + "_")


def _context_hook_template_names(hook: str, step_ids: Iterable[str]) -> list[str]:
    """Order template variables that the shell would expand to an empty string."""
    step_names = {f"{sid}{suffix}" for sid in step_ids for suffix in ORDER_TEMPLATE_STEP_SUFFIXES}
    known = ORDER_TEMPLATE_VARIABLES | step_names
    n = len(hook)

    def read_name(start: int) -> str:
        end = start
        while end < n and hook[end] in _WORD_CHARS:
            end += 1
        return hook[start:end]

    found: list[str] = []
    assigned: set[str] = set()
    quote = ""
    i = 0
    word_start = True
    while i < n:
        c = hook[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
            continue
        if c == "\\":
            i += 2
            word_start = False
            continue
        if c == "'" and not quote:
            quote = "'"
        elif c == '"':
            quote = "" if quote == '"' else '"'
        elif c == "$":
            if i + 1 < n and hook[i + 1] == "$":
                i += 2
                word_start = False
                continue
            j = i + 2 if i + 1 < n and hook[i + 1] == "{" else i + 1
            name = read_name(j)
            if name and not name[0].isdigit() and name in known and name not in found:
                found.append(name)
        elif word_start and not quote and c in _WORD_CHARS:
            name = read_name(i)
            if i + len(name) < n and hook[i + len(name)] == "=":
                assigned.add(name)
        word_start = c.isspace() or c in ";&|(" if not quote else False
        i += 1
    return [name for name in found if name not in assigned]


def _validate_references(config: WorkflowConfig, *, workflow_dir: Path | None = None) -> None:
    """Check template file existence, context_hook executability, and depends resolution."""
    template_dir = Path(config.template_dir) if config.template_dir else (
        workflow_dir / "templates" if workflow_dir else Path("templates")
    )
    for handler_name, handler in config.handlers.items():
        if handler.context_hook:
            used = _context_hook_template_names(
                handler.context_hook, [st.id for st in handler.steps if st.id]
            )
            if used:
                shown = ", ".join("${" + u + "}" for u in used)
                hints = "; ".join(
                    _CONTEXT_HOOK_HINTS.get(
                        u, "${" + u + "} is not available to context_hook; compute it in the hook"
                    )
                    for u in used
                )
                raise ValidationError(
                    f"handler '{handler_name}' context_hook uses order template "
                    f"variable(s) {shown}; ghdag does not expand them in context_hook",
                    code="CONTEXT_HOOK_TEMPLATE_VARIABLE",
                    hint=hints,
                )
            tokens = shlex.split(handler.context_hook)
            cmd = tokens[0] if tokens else handler.context_hook
            if shutil.which(cmd) is None:
                logger.warning(
                    "handler '%s' context_hook command '%s' not found "
                    "(install the command or fix PATH)",
                    handler_name,
                    cmd,
                )
        step_ids_so_far: set[str] = set()
        for i, step in enumerate(handler.steps):
            template_path = template_dir / f"{step.template}.md"
            if not template_path.exists():
                raise ValidationError(
                    f"handler '{handler_name}' steps[{i}].template: "
                    f"file not found: {template_path}",
                    hint=f"create {template_path} or fix template: in this step",
                )
            content = template_path.read_text(encoding="utf-8", errors="replace")
            for m in _RESULT_VAR_RE.finditer(content):
                ref_id = m.group(1)
                ref_kind = m.group(2)
                if ref_id not in step_ids_so_far:
                    continue
                if ref_kind == "content":
                    raise ValidationError(
                        f"handler '{handler_name}' steps[{i}].template '{step.template}' "
                        f"references ${{{ref_id}_result_content}} for a prior step in the "
                        f"same handler",
                        code="STEP_RESULT_CONTENT_SAME_HANDLER",
                        hint=(
                            "That value is rendered at enqueue time and is always empty for "
                            f"earlier steps in the same dispatch. Put '{ref_id}' in depends, "
                            f"use ${{{ref_id}_result_filename}}, and read "
                            f"jobs/${{{ref_id}_result_filename}} at run time instead."
                        ),
                    )
                if ref_id not in (step.depends or []):
                    raise ValidationError(
                        f"handler '{handler_name}' steps[{i}].template '{step.template}' "
                        f"references ${{{ref_id}_result_filename}} but '{ref_id}' is not in "
                        f"depends (depends={step.depends})",
                        hint=f"add '{ref_id}' to depends of this step",
                    )
            if step.id:
                step_ids_so_far.add(step.id)


def _parse_redo(redo: dict | None) -> RedoConfig | None:
    if redo is None:
        return None
    return RedoConfig(from_step=redo["from"], max=redo["max"])


def _parse(
    data: dict,
    *,
    workflow_dir: Path | None = None,
) -> WorkflowConfig:
    """Convert validated dict to WorkflowConfig."""
    triggers = [
        TriggerConfig(label=t["label"], handler=t["handler"])
        for t in data["triggers"]
    ]

    handlers: dict[str, HandlerConfig] = {}
    for name, h in data["handlers"].items():
        handler_type = h.get("type")

        # parse on_trigger
        on_trigger_data = h.get("on_trigger")
        on_trigger = None
        if on_trigger_data is not None:
            on_trigger = OnTriggerConfig(
                issue_context=on_trigger_data.get("issue_context", False)
            )

        context_hook = h.get("context_hook")

        if handler_type == "reset":
            handlers[name] = HandlerConfig(
                steps=[], on_trigger=on_trigger, type="reset",
                context_hook=context_hook,
            )
            continue

        steps = []
        for s in h.get("steps", []):
            raw_route = s.get("route")
            route: list[tuple[str, str | None]] | None = None
            if isinstance(raw_route, list):
                route = [
                    (str(item["engine"]), item.get("model"))
                    for item in raw_route
                    if isinstance(item, dict) and "engine" in item
                ]
            if route:
                engine = route[0][0]
                model = route[0][1]
            else:
                engine = s.get("engine", "claude")
                model = s.get("model")
            steps.append(
                StepConfig(
                    id=s.get("id"),
                    template=s["template"],
                    model=model,
                    engine=engine,
                    route=route,
                    depends=s.get("depends", []),
                    resume_from=s.get("resume_from"),
                    resume_from_task=s.get("resume_from_task"),
                    resume_required=bool(s.get("resume_required", False)),
                    permission=s.get("permission"),
                    render=s.get("render", "frozen"),
                    env_passthrough=list(s.get("env_passthrough") or []),
                    node_label=s.get("node_label"),
                    node_group=s.get("node_group"),
                    redo=_parse_redo(s.get("redo")),
                )
            )

        handlers[name] = HandlerConfig(
            steps=steps, on_trigger=on_trigger, type=handler_type,
            context_hook=context_hook,
        )

    # template_dir resolution: relative paths are resolved against the workflow file directory
    raw_template_dir = data.get("template_dir")
    resolved_template_dir: str | None = None
    if raw_template_dir is not None:
        td = Path(raw_template_dir)
        if not td.is_absolute() and workflow_dir is not None:
            td = workflow_dir / td
        resolved_template_dir = str(td.resolve())
    elif workflow_dir is not None:
        resolved_template_dir = str(workflow_dir)

    nonterminal_closed_data = data.get("nonterminal_closed")
    nonterminal_closed: NonterminalClosedConfig | None = None
    if nonterminal_closed_data is not None:
        nonterminal_closed = NonterminalClosedConfig(
            action=nonterminal_closed_data["action"],
            terminal_labels=list(nonterminal_closed_data["terminal_labels"]),
            trigger=nonterminal_closed_data.get("trigger"),
        )

    return WorkflowConfig(
        name=data["name"],
        triggers=triggers,
        handlers=handlers,
        polling_interval=data.get("polling_interval", 30),
        template_dir=resolved_template_dir,
        label_namespace=data.get("label_namespace"),
        transitions=data.get("transitions"),
        reset_label=data.get("reset_label"),
        nonterminal_closed=nonterminal_closed,
    )
