"""ghdag.io — filesystem I/O facade (audit / rotate / exec.jsonl / done / queue / atomic)."""

from ghdag.core.vocabulary import QUEUE_FILE_RE

from . import atomic as atomic
from . import audit as audit
from . import audit_query as audit_query
from . import done as done
from . import exec_jsonl as exec_jsonl
from . import queue as queue
from . import redact as redact
from .atomic import (
    append_jsonl,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    read_jsonl,
)
from .audit import append_audit_record, write_rate_limit_audit
from .audit_query import RateLimitSnapshot, read_audit_records, read_latest_rate_limit
from .done import interpret_done, is_done, mark_done, read_done_content
from .exec_jsonl import (
    DuplicateTaskError,
    check_idempotency,
    extract_uuid,
    parse_idempotency_key,
)
from .exec_jsonl import append as append_exec_records

__all__ = [
    "DuplicateTaskError",
    "QUEUE_FILE_RE",
    "append_audit_record",
    "append_exec_records",
    "append_jsonl",
    "atomic",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "check_idempotency",
    "done",
    "exec_jsonl",
    "extract_uuid",
    "file_lock",
    "interpret_done",
    "is_done",
    "mark_done",
    "parse_idempotency_key",
    "queue",
    "RateLimitSnapshot",
    "read_audit_records",
    "read_done_content",
    "read_jsonl",
    "read_latest_rate_limit",
    "redact",
    "write_rate_limit_audit",
]
