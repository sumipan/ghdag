"""ghdag.io — filesystem I/O facade (audit / rotate / exec.jsonl / done / queue / atomic)."""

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
from .audit import append_audit_record
from .audit_query import RateLimitSnapshot, read_audit_records, read_latest_rate_limit

__all__ = [
    "append_audit_record",
    "append_jsonl",
    "atomic",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "done",
    "exec_jsonl",
    "file_lock",
    "queue",
    "RateLimitSnapshot",
    "read_audit_records",
    "read_jsonl",
    "read_latest_rate_limit",
    "redact",
]
