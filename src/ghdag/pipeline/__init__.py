"""ghdag.pipeline — Layer 1 pipeline public API."""

from ghdag.core.command import get_command_adapter
from ghdag.io.audit import AuditContext, write_task_exit_audit
from ghdag.pipeline.order import (
    InlineOrderBuilder,
    OrderBuilder,
    TemplateOrderBuilder,
    TemplateVariableError,
)
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.pipeline.task_result import TaskResult, read_result, wait_result
from ghdag.pipeline.wait import wait_for_result

__all__ = [
    "AuditContext",
    "TaskQueue",
    "OrderBuilder",
    "TemplateOrderBuilder",
    "InlineOrderBuilder",
    "TemplateVariableError",
    "get_command_adapter",
    "TaskResult",
    "read_result",
    "wait_for_result",
    "wait_result",
    "write_task_exit_audit",
]
