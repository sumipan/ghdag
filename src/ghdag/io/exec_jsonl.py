"""ghdag.io.exec_jsonl — unified exec.jsonl read/write."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ghdag.config.env import resolve_runtime_paths
from ghdag.core.command import FULL_ACCESS_DEFAULT_ANNOTATION
from ghdag.core.exceptions import GhdagError, InputFileNotFoundError
from ghdag.core.models.dag import Task
from ghdag.core.ports.quota import QuotaAdmissionPort
from ghdag.io.atomic import file_lock
from ghdag.io.audit import AuditContext, write_audit_log
from ghdag.io.done import is_done

logger = logging.getLogger(__name__)


class DuplicateTaskError(GhdagError, ValueError):
    """Raised when enqueueing a uuid that is already queued and not yet done."""

    code = "EXEC_DUPLICATE_TASK"
    exit_code = 3


@dataclass(frozen=True)
class SkippedLine:
    """One exec.jsonl line skipped during parse."""

    lineno: int
    code: str
    message: str
    text: str


_EXEC_LINE_INVALID_JSON = "EXEC_LINE_INVALID_JSON"
_EXEC_LINE_NOT_OBJECT = "EXEC_LINE_NOT_OBJECT"
_EXEC_LINE_MISSING_UUID = "EXEC_LINE_MISSING_UUID"
_EXEC_LINE_MISSING_COMMAND = "EXEC_LINE_MISSING_COMMAND"


def _record_from_line(line: str) -> dict | None:
    """Return the JSON object on ``line``, or None for a blank, unparsable or non-object line."""
    stripped = line.strip()
    if not stripped:
        return None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _skip_reason(line: str) -> str:
    """Explain why a non-blank line is not a JSON object (for log messages)."""
    try:
        json.loads(line.strip())
    except json.JSONDecodeError as exc:
        return str(exc)
    return "not a JSON object"


def _uuids_in_jsonl_text(text: str) -> set[str]:
    uuids: set[str] = set()
    for line in text.splitlines():
        data = _record_from_line(line)
        if data is None:
            continue
        uuid = data.get("uuid")
        if isinstance(uuid, str) and uuid:
            uuids.add(uuid)
    return uuids


def build_idempotency_key(
    workflow_name: str,
    handler_name: str,
    issue_number: int,
    generation: int = 0,
) -> str:
    """Build a handler idempotency key, preserving generation-0 backward compatibility."""
    base = f"{workflow_name}:{handler_name}:{issue_number}"
    if generation == 0:
        return base
    return f"{base}:{generation}"


def parse_idempotency_key(key: str) -> tuple[str, str, int, int] | None:
    """Parse a handler idempotency key built by ``build_idempotency_key``.

    Workflow and handler names are assumed not to contain colons.
    Returns ``None`` for malformed keys or non-string input.
    """
    if not isinstance(key, str):
        return None
    parts = key.split(":")
    if len(parts) == 3:
        wf, handler, issue_s = parts
        gen_s: str | None = None
    elif len(parts) == 4:
        wf, handler, issue_s, gen_s = parts
    else:
        return None
    if not wf or not handler:
        return None
    if not issue_s.isdecimal():
        return None
    issue = int(issue_s)
    if gen_s is None:
        return (wf, handler, issue, 0)
    if not gen_s.isdecimal():
        return None
    return (wf, handler, issue, int(gen_s))


def handler_generation_key(
    workflow_name: str,
    handler_name: str,
    issue_number: int,
) -> str:
    """Key used in generations.json (no generation suffix)."""
    return f"{workflow_name}:{handler_name}:{issue_number}"


def get_generation(
    state_dir: str | Path,
    workflow_name: str,
    handler_name: str,
    issue_number: int,
) -> int:
    """Return the current redispatch generation for an Issue × handler (default 0)."""
    path = Path(state_dir) / "generations.json"
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    if not isinstance(data, dict):
        return 0
    key = handler_generation_key(workflow_name, handler_name, issue_number)
    value = data.get(key, 0)
    return int(value) if isinstance(value, int) else 0


__all__ = [
    "DuplicateTaskError",
    "SkippedLine",
    "build_idempotency_key",
    "parse_idempotency_key",
    "handler_generation_key",
    "get_generation",
    "read",
    "parse",
    "parse_with_skipped",
    "check_idempotency",
    "find_records_by_idempotency_key",
    "append",
    "remove_by_predicate",
    "remove_by_uuids",
    "prune",
    "load_uuids",
    "validate",
    "repair",
    "extract_uuid",
]


def read(exec_jsonl_path: Path) -> str:
    """Read the entire exec.jsonl under LOCK_SH and return its text."""
    path = Path(exec_jsonl_path)
    with open(path, encoding="utf-8") as f:
        with file_lock(path, exclusive=False):
            return f.read()


def parse_with_skipped(text: str) -> tuple[list[Task], list[SkippedLine]]:
    """Parse JSONL text into tasks and skipped-line records (duplicate uuid → last wins)."""
    tasks: list[Task] = []
    skipped: list[SkippedLine] = []
    seen: set[str] = set()

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue

        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            message = (
                f"Skipping invalid JSON line (repair exec.jsonl): {line}"
            )
            logger.warning(message)
            skipped.append(
                SkippedLine(
                    lineno=lineno,
                    code=_EXEC_LINE_INVALID_JSON,
                    message=message,
                    text=line,
                )
            )
            continue

        if not isinstance(data, dict):
            message = (
                f"Skipping line that is not a JSON object (repair exec.jsonl): {line}"
            )
            logger.warning(message)
            skipped.append(
                SkippedLine(
                    lineno=lineno,
                    code=_EXEC_LINE_NOT_OBJECT,
                    message=message,
                    text=line,
                )
            )
            continue

        if "uuid" not in data:
            message = (
                f"Skipping line missing 'uuid' (repair exec.jsonl): {line}"
            )
            logger.warning(message)
            skipped.append(
                SkippedLine(
                    lineno=lineno,
                    code=_EXEC_LINE_MISSING_UUID,
                    message=message,
                    text=line,
                )
            )
            continue
        if "command" not in data:
            message = (
                f"Skipping line missing 'command' (repair exec.jsonl): {line}"
            )
            logger.warning(message)
            skipped.append(
                SkippedLine(
                    lineno=lineno,
                    code=_EXEC_LINE_MISSING_COMMAND,
                    message=message,
                    text=line,
                )
            )
            continue

        uuid = data["uuid"]
        if uuid in seen:
            tasks = [t for t in tasks if t.uuid != uuid]
        seen.add(uuid)

        tasks.append(
            Task(
                uuid=uuid,
                command=data["command"],
                depends=data.get("depends", []),
                retry=data.get("retry", 0),
                annotations=data.get("annotations", {}),
                result_path=data.get("result_path") or None,
                idempotency_key=data.get("idempotency_key"),
                engine=data.get("engine"),
                model=data.get("model"),
                result_finalize=data.get("result_finalize"),
                cwd=data.get("cwd") or None,
            )
        )

    return tasks, skipped


def parse(text: str) -> list[Task]:
    """Parse JSONL text into a Task list (duplicate uuid → last line wins)."""
    tasks, _skipped = parse_with_skipped(text)
    return tasks


def check_idempotency(exec_jsonl_path: Path, key: str) -> bool:
    """Return True if no record with the given idempotency_key exists (unprocessed)."""
    path = Path(exec_jsonl_path)
    if not path.exists():
        return True
    with open(path, encoding="utf-8") as f:
        for line in f:
            rec = _record_from_line(line)
            if rec is None:
                continue
            if rec.get("idempotency_key") == key:
                return False
    return True


def find_records_by_idempotency_key(exec_jsonl_path: Path, key: str) -> list[dict]:
    """Return all exec.jsonl records whose idempotency_key exactly matches ``key``.

    Duplicate UUIDs keep the last occurrence (same rule as ``parse``).
    """
    path = Path(exec_jsonl_path)
    if not path.exists():
        return []

    by_uuid: dict[str, dict] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            rec = _record_from_line(line)
            if rec is None:
                continue
            if rec.get("idempotency_key") != key:
                continue
            uuid = rec.get("uuid")
            if not uuid:
                continue
            by_uuid[str(uuid)] = rec
    return list(by_uuid.values())


def append(
    exec_jsonl_path: Path,
    records: list[dict],
    audit_context: AuditContext,
    *,
    audit_path: Path,
    idempotency_key: str | None = None,
    default_permission_uuids: list[str] | None = None,
    quota_gate: QuotaAdmissionPort | None = None,
    done_dir: Path | None = None,
) -> None:
    """Write the audit enqueue record, then append the records as JSONL under LOCK_EX.

    The record comes first. If it cannot be written, ``AuditWriteError`` is raised
    and nothing is queued. If the append to ``exec.jsonl`` fails after the record
    was written, the ``OSError`` propagates and the record's ``task_uuids`` have no
    line in ``exec.jsonl``. Such a task never runs, so it never gets a start record
    and ``--check-gaps`` does not report it. A record for work that was not queued
    is accepted; the opposite order would leave queued work with no record.
    """
    if not records:
        return

    if audit_context.request_id:
        for rec in records:
            rec.setdefault("annotations", {})["_request_id"] = audit_context.request_id

    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    path = Path(exec_jsonl_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    exec_done_dir = (
        done_dir if done_dir is not None else resolve_runtime_paths(path).done_dir
    )
    uuids = [r["uuid"] for r in records if "uuid" in r]
    dp_uuids = default_permission_uuids
    if dp_uuids is None:
        dp_uuids = [
            r["uuid"]
            for r in records
            if r.get("annotations", {}).get("safe_default_applied")
        ]
    fa_uuids = [
        r["uuid"]
        for r in records
        if isinstance(r.get("annotations"), dict)
        and r["annotations"].get(FULL_ACCESS_DEFAULT_ANNOTATION) is True
        and "uuid" in r
    ]
    engines = {r["uuid"]: r.get("engine") for r in records if "uuid" in r}

    with file_lock(path):
        with open(path, "a+", encoding="utf-8") as f:
            f.seek(0)
            existing = f.read()
            queued = _uuids_in_jsonl_text(existing)
            for rec in records:
                uuid = rec.get("uuid")
                if not isinstance(uuid, str) or not uuid:
                    continue
                if uuid in queued and not is_done(exec_done_dir, uuid):
                    raise DuplicateTaskError(
                        f"task uuid already queued and not done: {uuid}"
                    )
                queued.add(uuid)
            # the record comes first: a failed audit write leaves nothing queued
            write_audit_log(
                Path(audit_path),
                task_uuids=uuids,
                exec_lines_count=len(records),
                context=audit_context,
                idempotency_key=idempotency_key,
                default_permission_uuids=dp_uuids or None,
                full_access_default_uuids=fa_uuids or None,
            )
            f.seek(0, os.SEEK_END)
            f.write("\n".join(lines) + "\n")

    for fa_uuid in fa_uuids:
        logger.warning(
            "task %s (engine %s) was queued without a permission and runs with full access; "
            "pass permission= with a preset from PERMISSIONS "
            '(for example PERMISSIONS["text_only"]) to build_exec_record',
            fa_uuid,
            engines.get(fa_uuid),
        )

    if quota_gate is not None:
        for rec in records:
            uuid = rec.get("uuid")
            engine = rec.get("engine")
            if not isinstance(uuid, str) or engine is None:
                continue
            quota_gate.admit(
                task_uuid=uuid,
                engine=str(engine),
                phase="enqueue",
            )


def remove_by_predicate(
    exec_jsonl_path: Path,
    predicate: Callable[[dict], bool],
) -> int:
    """Remove records for which predicate returns True. LOCK_EX read+rewrite."""
    path = Path(exec_jsonl_path)
    if not path.exists():
        return 0

    with open(path, "r+", encoding="utf-8") as f:
        with file_lock(path):
            lines = f.readlines()
            new_lines: list[str] = []
            removed = 0
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    new_lines.append(line)
                    continue
                data = _record_from_line(line)
                if data is None:
                    logger.warning(
                        "%s: keeping unparsable line in %s: %s; repair or remove the line",
                        "remove_by_predicate", path, _skip_reason(line),
                    )
                elif predicate(data):
                    removed += 1
                    continue
                new_lines.append(line)
            if removed > 0:
                f.seek(0)
                f.writelines(new_lines)
                f.truncate()

    return removed


def remove_by_uuids(exec_jsonl_path: Path, uuids: set[str]) -> int:
    """Remove lines whose uuid is in ``uuids``. LOCK_EX read+rewrite."""
    path = Path(exec_jsonl_path)
    if not path.exists():
        return 0

    with file_lock(path):
        with open(path, "a+", encoding="utf-8") as f:
            f.seek(0)
            lines = f.readlines()
            new_lines: list[str] = []
            removed = 0
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    new_lines.append(line)
                    continue
                data = _record_from_line(line)
                if data is None:
                    logger.warning(
                        "%s: keeping unparsable line in %s: %s; repair or remove the line",
                        "remove_by_uuids", path, _skip_reason(line),
                    )
                elif data.get("uuid") in uuids:
                    removed += 1
                    continue
                new_lines.append(line)
            if removed > 0:
                f.seek(0)
                f.truncate()
                f.writelines(new_lines)
    return removed


def extract_uuid(line: str) -> str | None:
    """Extract a lowercased uuid from a JSONL line, or None."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
        uuid = obj.get("uuid", "")
        return uuid.lower() or None
    except (json.JSONDecodeError, AttributeError):
        return None


def load_uuids(exec_jsonl_path: Path) -> tuple[list[str], set[str]]:
    """Return (lines with keepends, uuid set). No lock."""
    path = Path(exec_jsonl_path)
    if not path.exists():
        return [], set()
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    uuids: set[str] = set()
    for line in lines:
        uuid = extract_uuid(line)
        if uuid:
            uuids.add(uuid)
    return lines, uuids


def prune(
    exec_jsonl_path: Path,
    prune_uuids: set[str],
    *,
    dry_run: bool = False,
    actions: list[str] | None = None,
) -> int:
    """Remove lines whose uuid is in ``prune_uuids``. LOCK_EX when writing."""
    path = Path(exec_jsonl_path)
    if not path.exists():
        return 0

    with file_lock(path):
        with open(path, "a+", encoding="utf-8") as f:
            f.seek(0)
            lines = f.readlines()
            pruned = 0
            new_lines: list[str] = []
            for line in lines:
                uuid_in_line = extract_uuid(line)
                if uuid_in_line and uuid_in_line in prune_uuids:
                    pruned += 1
                    if dry_run and actions is not None:
                        actions.append(f"[dry] prune exec entry: {line.rstrip()[:80]}")
                else:
                    new_lines.append(line)
            if pruned > 0 and not dry_run:
                f.seek(0)
                f.truncate()
                f.writelines(new_lines)
    return pruned


def validate(exec_jsonl_path: Path) -> list[tuple[int, str]]:
    """Return [(1-based lineno, text), ...] for lines that are not a JSON object
    (invalid JSON or another JSON value)."""
    path = Path(exec_jsonl_path)
    if not path.exists():
        raise InputFileNotFoundError(
            f"File not found: {path}", hint="Check the exec.jsonl path exists"
        )

    invalid: list[tuple[int, str]] = []
    with open(path, encoding="utf-8") as f:
        for lineno, raw in enumerate(f, start=1):
            stripped = raw.rstrip("\n")
            if not stripped.strip():
                continue
            if _record_from_line(stripped) is None:
                invalid.append((lineno, stripped))
    return invalid


def repair(exec_jsonl_path: Path, *, dry_run: bool = False) -> int:
    """Remove lines that are not a JSON object (invalid JSON or another JSON value)
    and blank lines. LOCK_EX when writing."""
    path = Path(exec_jsonl_path)
    with file_lock(path):
        with open(path, "a+", encoding="utf-8") as f:
            f.seek(0)
            lines = f.readlines()
            keep: list[str] = []
            removed = 0
            for raw in lines:
                stripped = raw.rstrip("\n")
                if not stripped.strip():
                    removed += 1
                    continue
                if _record_from_line(stripped) is None:
                    removed += 1
                else:
                    keep.append(raw)
            if removed > 0 and not dry_run:
                f.seek(0)
                f.truncate()
                f.writelines(keep)

    return removed
