"""ghdag.pipeline — Layer 1 pipeline public API."""

from ghdag.core.command import (
    build_permission_flags,
    get_command_adapter,
    render_exec_command,
)
from ghdag.core.vocabulary import QUEUE_FILE_RE
from ghdag.io.audit import AuditContext
from ghdag.io.done import TaskOutcome
from ghdag.pipeline.order import (
    InlineOrderBuilder,
    OrderBuilder,
    TemplateVariableError,
)
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.pipeline.task_result import TaskResult, read_result, wait_result

__all__ = [
    "AuditContext",
    "QUEUE_FILE_RE",
    "TaskQueue",
    "OrderBuilder",
    "InlineOrderBuilder",
    "TemplateVariableError",
    "build_permission_flags",
    "get_command_adapter",
    "render_exec_command",
    "TaskResult",
    "TaskOutcome",
    "read_result",
    "wait_result",
]
