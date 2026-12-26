"""
pipeline/state.py — pipeline helpers (idempotency key aliases)

Persistence and enqueue live in ``TaskQueue`` (``task_queue.py``).
"""

from __future__ import annotations

from ghdag.io import exec_jsonl

build_idempotency_key = exec_jsonl.build_idempotency_key
handler_generation_key = exec_jsonl.handler_generation_key

