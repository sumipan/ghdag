"""Shared vocabulary for queue/done/fan-out file conventions.

Behavior-preserving constants: values must match the historical stringly-typed
markers used across the workflow→pipeline and dag towers.
"""

from __future__ import annotations

import re
from pathlib import Path

# --- done markers (jobs/done/<uuid> contents) ---
DONE_SUCCESS = "0"
DONE_REJECTED = "REJECTED"
DONE_REJECTED_FINAL = "REJECTED_FINAL"
DONE_ENGINE_ERROR = "ENGINE_ERROR"
DONE_ENGINE_ERROR_FINAL = "ENGINE_ERROR_FINAL"
DONE_ENGINE_ENV_ERROR = "ENGINE_ENVIRONMENT_ERROR"
DONE_INTERACTIVE_PROMPT = "INTERACTIVE_PROMPT"
DONE_TIMEOUT = "TIMEOUT"
DONE_CANCELLED = "CANCELLED"
DONE_DEP_FAILED = "DEP_FAILED"
DONE_EMPTY_RESULT = "EMPTY_RESULT"
DONE_PIPELINE_FAILED_PREFIX = "PIPELINE_FAILED:"
DONE_FANOUT_CHILD_FAILED = "FANOUT_CHILD_FAILED"
DONE_FANOUT_PARSE_FAILED = "FANOUT_PARSE_FAILED"
DONE_SKIPPED_MISSING_INPUT = "SKIPPED_MISSING_INPUT"
DONE_SKIPPED_BY_UPSTREAM = "SKIPPED_BY_UPSTREAM"
DONE_UNKNOWN_FAILURE = "UNKNOWN_FAILURE"
DONE_RESUME_FAILED = "RESUME_FAILED"
DONE_RESUME_UNAVAILABLE_PREFIX = "RESUME_UNAVAILABLE:"
DONE_ORPHAN_ARCHIVED = "ORPHAN_ARCHIVED"
DONE_ORPHANED_ON_RESTART = "ORPHANED_ON_RESTART"

# Reply block (fenced YAML with REPLY_BLOCK_INFO in result bodies)
REPLY_BLOCK_INFO = "ghdag"
PIPELINE_REPLY_BLOCK_FAILED = "REPLY_BLOCK_FAILED"
REPLY_STATUS_VALUES = ("ok", "rejected", "wait_quota", "wait_slot", "failed")

# Pipeline status values (result file `PIPELINE_STATUS:` line)
PIPELINE_WAIT_QUOTA = "WAIT_QUOTA"
PIPELINE_WAIT_QUOTA_INVALID = "WAIT_QUOTA_INVALID"
PIPELINE_WAIT_SLOT = "WAIT_SLOT"
PIPELINE_WAIT_SLOT_INVALID = "WAIT_SLOT_INVALID"

# --- queue file naming ---
QUEUE_FILE_RE = re.compile(
    r"^(\d{14})-([\w-]+)-(order|result|final|stderr)-([a-fA-F0-9\-]{36})\.md$"
)


def canonical_final_path_for_result(result_path: Path) -> Path | None:
    """Return the queue final artifact path sharing timestamp, engine, and UUID with *result_path*."""
    match = QUEUE_FILE_RE.match(result_path.name)
    if match is None or match.group(3) != "result":
        return None
    ts, engine, _, uuid = match.groups()
    return result_path.with_name(f"{ts}-{engine}-final-{uuid}.md")

# --- fan-out conventions ---
FANOUT_SEPARATOR = "--fo--"
