"""
pipeline/llm_pipeline.py — step dependency validation and order builder helpers

Task enqueue is implemented by ``TaskQueue`` in ``task_queue.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ghdag.core.exceptions import ConfigError
from ghdag.pipeline.order import OrderBuilder


class DependencyError(ConfigError):
    """Raised when step dependencies are invalid or circular."""

    code = "STEP_DEPENDENCY_INVALID"

if TYPE_CHECKING:
    from ghdag.core.models.workflow import StepConfig, WorkflowConfig


def build_order_builders(workflows: list[WorkflowConfig]) -> dict[str, OrderBuilder]:
    """Build per-workflow TemplateOrderBuilders from loaded workflow configs."""
    from ghdag.pipeline.order import TemplateOrderBuilder

    builders: dict[str, OrderBuilder] = {}
    for wf in workflows:
        if wf.template_dir is None:
            raise ConfigError(
                f"workflow {wf.name!r} has no template_dir; load via load_workflows",
                code="WORKFLOW_TEMPLATE_DIR_MISSING",
            )
        builders[wf.name] = TemplateOrderBuilder(wf.template_dir)
    return builders


def validate_depends(steps: "list[StepConfig]") -> None:
    """Pre-validate steps: detect duplicate ids, undefined references and cycles.

    Steps without an id (``None`` or ``""``) are not compared with each other.

    Raises:
        DependencyError: a step id is repeated (``STEP_ID_DUPLICATE``), an
            undefined dep_id exists, or there is a cycle
    """
    seen: set[str] = set()
    for step in steps:
        if not step.id:
            continue
        if step.id in seen:
            raise DependencyError(
                f"Duplicate step id: {step.id!r}",
                code="STEP_ID_DUPLICATE",
                hint="give every step in one enqueue or one handler a different id",
            )
        seen.add(step.id)

    step_ids = {s.id for s in steps if s.id is not None}

    for step in steps:
        for dep_id in step.depends:
            if dep_id not in step_ids:
                raise DependencyError(
                    f"Unknown dependency: {dep_id!r}",
                    code="STEP_DEPENDENCY_UNKNOWN",
                    hint=f"defined step ids: {sorted(step_ids)}",
                )

    # Detect cycles via topological sort
    in_degree: dict[str, int] = {s.id: 0 for s in steps if s.id is not None}
    adjacency: dict[str, list[str]] = {s.id: [] for s in steps if s.id is not None}

    for step in steps:
        if step.id is None:
            continue
        for dep_id in step.depends:
            adjacency[dep_id].append(step.id)
            in_degree[step.id] += 1

    queue = [sid for sid, deg in in_degree.items() if deg == 0]
    visited = 0
    while queue:
        node = queue.pop(0)
        visited += 1
        for neighbor in adjacency[node]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if visited < len(in_degree):
        raise DependencyError(
            "circular dependency detected among steps",
            code="STEP_DEPENDENCY_CYCLE",
        )

    dep_map: dict[str, set[str]] = {
        s.id: set(s.depends) for s in steps if s.id is not None
    }

    def _is_transitive_ancestor(child_id: str, ancestor_id: str) -> bool:
        seen: set[str] = set()
        queue = list(dep_map.get(child_id, set()))
        while queue:
            dep = queue.pop(0)
            if dep == ancestor_id:
                return True
            if dep in seen:
                continue
            seen.add(dep)
            queue.extend(dep_map.get(dep, set()))
        return False

    for step in steps:
        resume_from = step.resume_from
        if resume_from is None:
            continue
        if not isinstance(resume_from, str):
            raise DependencyError(
                f"resume_from must be a single step id string (fan-in is unsupported): {resume_from!r}",
                code="STEP_RESUME_FROM_INVALID",
            )
        if step.id is None:
            raise DependencyError(
                "resume_from requires step.id to be set",
                code="STEP_RESUME_FROM_INVALID",
            )
        if resume_from not in step_ids:
            raise DependencyError(
                f"Unknown resume_from dependency: {resume_from!r}",
                code="STEP_RESUME_FROM_INVALID",
            )
        if step.id == resume_from:
            raise DependencyError(
                "resume_from cannot reference itself",
                code="STEP_RESUME_FROM_INVALID",
            )
        if not _is_transitive_ancestor(step.id, resume_from):
            raise DependencyError(
                f"resume_from {resume_from!r} must be a transitive ancestor of step {step.id!r}",
                code="STEP_RESUME_FROM_INVALID",
            )

    for step in steps:
        if step.resume_from is not None and step.resume_from_task is not None:
            raise DependencyError(
                "resume_from and resume_from_task are mutually exclusive",
                code="STEP_RESUME_FROM_INVALID",
            )
        if step.resume_required and step.resume_from is None and step.resume_from_task is None:
            raise DependencyError(
                "resume_required requires resume_from or resume_from_task",
                code="STEP_RESUME_FROM_INVALID",
            )
        resume_from_task = step.resume_from_task
        if resume_from_task is None:
            continue
        if not isinstance(resume_from_task, str) or not resume_from_task.strip():
            raise DependencyError(
                f"resume_from_task must be a non-empty task UUID string: {resume_from_task!r}",
                code="STEP_RESUME_FROM_INVALID",
            )

    _validate_redo_ranges(steps)


def _step_label(steps: "list[StepConfig]", index: int) -> str:
    step = steps[index]
    return step.id if step.id is not None else f"steps[{index}]"


def _ancestor_indices(steps: "list[StepConfig]") -> list[set[int]]:
    """Return, for each step index, the indices of all its transitive dependencies."""
    index_by_id = {s.id: i for i, s in enumerate(steps) if s.id is not None}
    direct = [
        {index_by_id[d] for d in s.depends if d in index_by_id} for s in steps
    ]
    ancestors: list[set[int]] = []
    for i in range(len(steps)):
        seen: set[int] = set()
        queue = list(direct[i])
        while queue:
            dep = queue.pop()
            if dep in seen:
                continue
            seen.add(dep)
            queue.extend(direct[dep])
        ancestors.append(seen)
    return ancestors


def redo_range(steps: "list[StepConfig]", check_index: int) -> list[int]:
    """Return the indices of the redo range of ``steps[check_index]``, in step order.

    The range is the producing step (``redo.from``), the check step, and every
    step that depends on the producing step and that the check step depends on.

    Raises:
        DependencyError: the step has no ``redo``, or ``redo.from`` is not an
            ancestor of the check step (``STEP_REDO_INVALID``).
    """
    check = steps[check_index]
    if check.redo is None:
        raise DependencyError(
            f"step {_step_label(steps, check_index)!r} has no redo",
            code="STEP_REDO_INVALID",
        )
    from_id = check.redo.from_step
    from_index = next(
        (i for i, s in enumerate(steps) if s.id is not None and s.id == from_id), None
    )
    ancestors = _ancestor_indices(steps)
    if from_index is None or from_index not in ancestors[check_index]:
        raise DependencyError(
            f"redo.from {from_id!r} of step {_step_label(steps, check_index)!r} "
            "must be a transitive ancestor of the step",
            code="STEP_REDO_INVALID",
        )
    return [
        i
        for i in range(len(steps))
        if i in (from_index, check_index)
        or (from_index in ancestors[i] and i in ancestors[check_index])
    ]


def _validate_redo_ranges(steps: "list[StepConfig]") -> None:
    """Check every redo range: ancestry, no side branch, nested or disjoint."""
    check_indices = [i for i, s in enumerate(steps) if s.redo is not None]
    if not check_indices:
        return
    index_by_id = {s.id: i for i, s in enumerate(steps) if s.id is not None}
    ancestors = _ancestor_indices(steps)
    ranges: dict[int, set[int]] = {}
    for check_index in check_indices:
        members = set(redo_range(steps, check_index))
        inner = members - {check_index}
        for i, step in enumerate(steps):
            if i in members or check_index in ancestors[i]:
                continue
            branch_from = [d for d in step.depends if index_by_id.get(d) in inner]
            if branch_from:
                raise DependencyError(
                    f"redo range of step {_step_label(steps, check_index)!r} has a side "
                    f"branch: step {_step_label(steps, i)!r} depends on {branch_from[0]!r} "
                    "but not on the check step",
                    code="STEP_REDO_INVALID",
                    hint="make the step depend on the check step, or move it into the range",
                )
        ranges[check_index] = members

    for n, a in enumerate(check_indices):
        for b in check_indices[n + 1:]:
            ra, rb = ranges[a], ranges[b]
            if ra & rb and not (ra <= rb or rb <= ra):
                raise DependencyError(
                    f"redo ranges of steps {_step_label(steps, a)!r} and "
                    f"{_step_label(steps, b)!r} overlap without one containing the other",
                    code="STEP_REDO_INVALID",
                )
