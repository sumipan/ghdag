from __future__ import annotations

import logging
from pathlib import Path

from ghdag.config.project import resolve_settings
from ghdag.core.models.files import AppendStatus, PathTraversalError, PromoteResult, PromoteStatus
from ghdag.files.append import md_append
from ghdag.files.reader import md_read
from ghdag.io.audit import append_audit_record, now_ts

logger = logging.getLogger(__name__)


def _write_promote_audit(
    audit_path: Path,
    *,
    source_path: str,
    target_path: str,
    section: str,
    status: str,
    correlation_id: str | None = None,
    tz_name: str = "UTC",
) -> None:
    record = {
        "schema_version": 1,
        "event_type": "md_promote",
        "timestamp": now_ts(tz_name),
        "source_path": source_path,
        "target_path": target_path,
        "section": section,
        "status": status,
        "source": "md_promote",
        "correlation_id": correlation_id,
    }
    append_audit_record(audit_path, record)


def md_promote(
    source_path: str,
    target_path: str,
    *,
    section: str = "Promoted",
    idempotency_key: str | None = None,
    repo_root: Path | None = None,
) -> PromoteResult:
    root = repo_root if repo_root is not None else Path.cwd()

    # Validate source path (md_read raises FileNotFoundError / ValueError)
    resolved_source = (root / source_path).resolve()
    if not resolved_source.is_relative_to(root.resolve()):
        raise PathTraversalError(f"Path traversal detected: {source_path}")

    # Validate target path before calling md_append
    resolved_target = (root / target_path).resolve()
    if not resolved_target.is_relative_to(root.resolve()):
        raise PathTraversalError(f"Path traversal detected: {target_path}")

    settings_audit = resolve_settings().audit_path
    audit_path = (
        Path(settings_audit)
        if settings_audit
        else resolved_target.parent / "audit.jsonl"
    )

    source_file = md_read(source_path, repo_root=root)

    key = idempotency_key if idempotency_key is not None else f"promote:{source_path}"

    append_result = md_append(
        target_path,
        section,
        source_file.content,
        idempotency_key=key,
        repo_root=root,
    )

    if append_result.status == AppendStatus.NOOP:
        promote_status = PromoteStatus.NOOP
    else:
        promote_status = PromoteStatus.PROMOTED

    try:
        _write_promote_audit(
            audit_path,
            source_path=source_path,
            target_path=target_path,
            section=section,
            status=promote_status.value,
        )
    except OSError as e:
        logger.warning(
            "[md_promote] warning: failed to write audit log: %s; check the audit file path and permissions",
            e,
        )

    return PromoteResult(
        status=promote_status,
        source_path=source_path,
        target_path=target_path,
        section=section,
    )
