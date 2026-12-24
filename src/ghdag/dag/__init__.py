"""ghdag.dag — Generic DAG execution engine."""

from ghdag.core.reply_block import (
    ReplyBlockError,
    split_reply_block,
)
from ghdag.core.vocabulary import (
    DONE_FANOUT_CHILD_FAILED,
    DONE_ORPHANED_ON_RESTART,
    DONE_REJECTED_FINAL,
    DONE_RESUME_FAILED,
    DONE_RESUME_UNAVAILABLE_PREFIX,
    DONE_SUCCESS,
    PIPELINE_REPLY_BLOCK_FAILED,
    PIPELINE_WAIT_QUOTA,
    PIPELINE_WAIT_SLOT,
    REPLY_BLOCK_INFO,
)

from ._node_state import (
    NodeState,
    audit_node_drain_resumed,
    audit_node_drain_started,
)
from ._process_host import ENV_TASK_UUID
from ._nodes import load_nodes, pick_node
from ._util import (
    WaitQuotaSignal,
    parse_wait_quota_signal,
    pipeline_status_from_reply_block,
)
from .audit_hooks import AuditHooks
from .cancel import request_cancel
from .engine import DagEngine
from .fanout import FanOutSpec, parse_fanout_spec
from .hooks import DagHooks
from .models import DagConfig, Task
from .recover import execute_recover, plan_recover, running_uuids_from_queue_dir
from .redo_manager import ENV_ATTEMPT, ENV_PREVIOUS_RESULT, ENV_REASON_PATH

__all__ = [
    "AuditHooks",
    "DagConfig",
    "DagEngine",
    "DagHooks",
    "ENV_ATTEMPT",
    "ENV_PREVIOUS_RESULT",
    "ENV_REASON_PATH",
    "ENV_TASK_UUID",
    "DONE_FANOUT_CHILD_FAILED",
    "DONE_RESUME_FAILED",
    "DONE_RESUME_UNAVAILABLE_PREFIX",
    "DONE_ORPHANED_ON_RESTART",
    "DONE_REJECTED_FINAL",
    "DONE_SUCCESS",
    "FanOutSpec",
    "NodeState",
    "PIPELINE_WAIT_QUOTA",
    "PIPELINE_WAIT_SLOT",
    "Task",
    "WaitQuotaSignal",
    "audit_node_drain_resumed",
    "audit_node_drain_started",
    "execute_recover",
    "load_nodes",
    "split_reply_block",
    "parse_fanout_spec",
    "parse_wait_quota_signal",
    "pick_node",
    "pipeline_status_from_reply_block",
    "PIPELINE_REPLY_BLOCK_FAILED",
    "plan_recover",
    "REPLY_BLOCK_INFO",
    "ReplyBlockError",
    "request_cancel",
    "running_uuids_from_queue_dir",
]
