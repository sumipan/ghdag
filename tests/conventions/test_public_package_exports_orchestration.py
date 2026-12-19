"""Orchestration-layer checks for pipeline / workflow ``__all__``."""

from __future__ import annotations

import importlib
import importlib.util

import pytest

# Issue Refs #6587 — orchestration packages.
CURATED_ORCHESTRATION_EXPORTS: dict[str, frozenset[str]] = {
    "ghdag.pipeline": frozenset(
        {
            "AuditContext",
            "TaskQueue",
            "OrderBuilder",
            "TemplateOrderBuilder",
            "InlineOrderBuilder",
            "TemplateVariableError",
            "get_command_adapter",
            "TaskResult",
            "read_result",
            "wait_result",
            "write_task_exit_audit",
        }
    ),
    "ghdag.workflow": frozenset(
        {
            "HandlerConfig",
            "StepConfig",
            "TriggerConfig",
            "WorkflowConfig",
            "load_workflows",
            "WorkflowDispatcher",
            "transition",
        }
    ),
}


def test_orchestration_public_exports_match_curated_contract() -> None:
    """Issue Refs #6587 — pipeline and workflow ``__all__`` match the curated set."""
    for module_name, expected in CURATED_ORCHESTRATION_EXPORTS.items():
        mod = importlib.import_module(module_name)
        assert frozenset(mod.__all__) == expected, module_name


def test_removed_skill_typecheck_api_is_not_importable() -> None:
    """Issue Refs #10022 — skill I/O typecheck API and module are removed."""
    import ghdag.workflow as workflow_pkg

    for removed in ("ConsumeEntry", "SkillIOSpec", "typecheck_dag"):
        assert removed not in workflow_pkg.__all__
    with pytest.raises(ImportError):
        from ghdag.workflow import ConsumeEntry  # noqa: F401
    with pytest.raises(ImportError):
        from ghdag.workflow import SkillIOSpec  # noqa: F401
    with pytest.raises(ImportError):
        from ghdag.workflow import typecheck_dag  # noqa: F401
    assert importlib.util.find_spec("ghdag.workflow.typecheck") is None
