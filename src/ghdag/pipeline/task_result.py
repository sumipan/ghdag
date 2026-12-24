"""Read pipeline task results with reply-block splitting and failure tails.

The runner may write the done marker before the newest stderr log is flushed;
``stderr_path`` / ``output_tail`` can be empty or stale if read immediately at
completion. Callers can invoke :func:`read_result` again after completion settles.

Result files are located via :meth:`QueueTaskStore.get_result_path`, so only files
named the way :class:`TaskQueue` names them are found.
"""

from __future__ import annotations

import fnmatch
import json
import time
from dataclasses import dataclass
from pathlib import Path

from ghdag.core.exceptions import ConfigError, TaskResultTimeoutError
from ghdag.core.reply_block import (
    ReplyBlock,
    ReplyBlockError,
    split_reply_block,
)
from ghdag.io.done import TaskOutcome, interpret_done, read_done_content
from ghdag.io.queue import QueueTaskStore

OUTPUT_TAIL_MAX_LEN = 2000


@dataclass(frozen=True)
class TaskResult:
    """Structured view of a finished queue task's result body and completion marker."""

    outcome: TaskOutcome
    done: str
    body: str
    final_body: str
    reply: ReplyBlock | None
    output_tail: str
    stderr_path: str | None
    resumed: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.outcome, TaskOutcome):
            return
        try:
            converted = TaskOutcome(self.outcome)
        except ValueError:
            raise ConfigError(
                f"TaskResult: unknown outcome {self.outcome!r}",
                code="TASK_OUTCOME_INVALID",
                hint="outcome must be one of: " + ", ".join(m.value for m in TaskOutcome),
            ) from None
        object.__setattr__(self, "outcome", converted)


def wait_result(
    exec_done_dir: Path,
    jobs_dir: Path,
    uuid: str,
    *,
    timeout: float,
) -> TaskResult:
    """Poll until the task completes, then return the same shape as :func:`read_result`."""
    poll_interval = 0.5
    deadline = time.monotonic() + timeout
    while True:
        result = read_result(exec_done_dir, jobs_dir, uuid)
        if result is not None:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TaskResultTimeoutError(
                f"wait_result: {uuid} timed out after {timeout}s",
                hint=(
                    f"task {uuid} has no done marker after {timeout}s; raise timeout "
                    "or check that a runner is processing the queue"
                ),
            )
        time.sleep(min(poll_interval, remaining))


def read_result(
    exec_done_dir: Path,
    jobs_dir: Path,
    uuid: str,
) -> TaskResult | None:
    """Return a finished task's structured result, or ``None`` if not yet complete."""
    raw = read_done_content(exec_done_dir, uuid)
    if raw is None:
        return None
    outcome = interpret_done(raw)
    assert outcome is not None
    lines = raw.strip().splitlines()
    done = lines[0].strip() if lines else ""
    return _assemble_task_result(exec_done_dir, jobs_dir, uuid, outcome, done)


def _assemble_task_result(
    exec_done_dir: Path,
    jobs_dir: Path,
    uuid: str,
    outcome: TaskOutcome,
    done: str,
) -> TaskResult:
    store = QueueTaskStore(jobs_dir, exec_done_dir)
    raw_result = _read_result_text_from_store(store, uuid)
    body, reply = _body_and_reply(raw_result)
    final_body = _resolve_final_body(store, uuid, outcome, body)
    stderr_path = _newest_stderr_log_path(exec_done_dir, uuid)
    output_tail = _output_tail(outcome, body, stderr_path)
    resumed = _task_resumed(exec_done_dir, uuid) if outcome == TaskOutcome.SUCCESS else False
    if outcome == TaskOutcome.SUCCESS:
        return TaskResult(
            outcome=outcome,
            done=done,
            body=body,
            final_body=final_body,
            reply=reply,
            output_tail="",
            stderr_path=None,
            resumed=resumed,
        )
    return TaskResult(
        outcome=outcome,
        done=done,
        body=body,
        final_body=final_body,
        reply=reply,
        output_tail=output_tail,
        stderr_path=str(stderr_path) if stderr_path is not None else None,
        resumed=resumed,
    )


def _task_resumed(exec_done_dir: Path, uuid: str) -> bool:
    # The runner keeps .sessions next to done/ (TaskLauncher._state_dir), which
    # differs from jobs_dir when --state-dir is set.
    path = exec_done_dir.parent / ".sessions" / f"{uuid}.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    raw = data.get("resumed")
    return raw if isinstance(raw, bool) else False


def _read_result_text(jobs_dir: Path, exec_done_dir: Path, uuid: str) -> str:
    return _read_result_text_from_store(QueueTaskStore(jobs_dir, exec_done_dir), uuid)


def _read_result_text_from_store(store: QueueTaskStore, uuid: str) -> str:
    path = store.get_result_path(uuid)
    if path is None:
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _resolve_final_body(
    store: QueueTaskStore,
    uuid: str,
    outcome: TaskOutcome,
    body: str,
) -> str:
    if outcome != TaskOutcome.SUCCESS:
        return body
    final_path = store.get_final_path(uuid)
    if final_path is None or not final_path.is_file():
        return body
    raw_final = final_path.read_text(encoding="utf-8", errors="replace")
    final_only, _ = _body_and_reply(raw_final)
    return final_only


def _body_and_reply(raw: str) -> tuple[str, ReplyBlock | None]:
    if not raw:
        return ("", None)
    try:
        remainder, reply = split_reply_block(raw)
    except ReplyBlockError as exc:
        remainder = exc.remainder if exc.remainder is not None else raw
        return (remainder.strip(), None)
    return (remainder.strip(), reply)


def _newest_stderr_log_path(exec_done_dir: Path, uuid: str) -> Path | None:
    stderr_dir = exec_done_dir.parent / "stderr" / uuid
    if not stderr_dir.is_dir():
        return None
    candidates = [
        path
        for path in stderr_dir.iterdir()
        if path.is_file() and fnmatch.fnmatch(path.name, "[0-9]*.log")
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.name)


def _output_tail(outcome: TaskOutcome, body: str, stderr_path: Path | None) -> str:
    if outcome == TaskOutcome.SUCCESS:
        return ""
    if body:
        return body[-OUTPUT_TAIL_MAX_LEN:]
    if stderr_path is not None and stderr_path.is_file():
        text = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        return text[-OUTPUT_TAIL_MAX_LEN:]
    return ""
