from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
from pathlib import Path

from ghdag.core.exceptions import InputFileNotFoundError
from ghdag.core.models.files import AppendResult, AppendStatus, PathTraversalError
from ghdag.io.atomic import atomic_write_text

_NEXT_HEADING_RE = re.compile(r"^#{1,6}\s+")


def _hash16(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def _idem_marker(key: str, is_idempotency_key: bool) -> str:
    if is_idempotency_key:
        return f"<!-- ghdag:append key={key} -->"
    return f"<!-- ghdag:append sha256={key} -->"


def _find_section(
    lines: list[str], section: str
) -> tuple[int | None, int]:
    pattern = re.compile(r"^#{1,6}\s+" + re.escape(section) + r"\s*$")
    section_idx: int | None = None
    for i, line in enumerate(lines):
        if pattern.match(line.rstrip("\n").rstrip("\r")):
            section_idx = i
            break
    if section_idx is None:
        return None, len(lines)
    end_idx = len(lines)
    for i in range(section_idx + 1, len(lines)):
        if _NEXT_HEADING_RE.match(lines[i]):
            end_idx = i
            break
    return section_idx, end_idx


def _process_append(
    content: str,
    section: str,
    body: str,
    body_hash: str,
    idempotency_key: str | None,
) -> tuple[AppendStatus, str | None]:
    key = idempotency_key if idempotency_key is not None else body_hash
    use_key = idempotency_key is not None

    idem = _idem_marker(key, use_key)

    body_block = idem + "\n" + body
    if body and not body.endswith("\n"):
        body_block += "\n"
    elif not body:
        body_block += "\n"

    lines = content.splitlines(keepends=True)
    section_idx, section_end_idx = _find_section(lines, section)

    if section_idx is None:
        # Section not found: append new section at EOF
        prefix = "".join(lines)
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        new_content = prefix + f"## {section}\n" + body_block
        return AppendStatus.APPENDED, new_content

    section_lines = lines[section_idx + 1 : section_end_idx]
    section_text = "".join(section_lines)

    # NOOP: idempotency marker already present
    if idem in section_text:
        return AppendStatus.NOOP, None

    # Normal append: insert before section_end
    before = lines[:section_end_idx]
    after = lines[section_end_idx:]
    new_content = "".join(before) + body_block + "".join(after)
    return AppendStatus.APPENDED, new_content


def _not_found(resolved: Path) -> InputFileNotFoundError:
    return InputFileNotFoundError(
        f"File not found: {resolved}",
        hint=f"expected {resolved}; relative paths resolve against repo_root (or the current directory)",
    )


def _open_locked(resolved: Path, path: str) -> int:
    """Open ``resolved`` read-only and take an exclusive flock on its inode.

    Because the file is replaced on every write, the lock is only valid while
    the path still names the locked inode; otherwise lock the new file.
    """
    while True:
        try:
            fd = os.open(resolved, os.O_RDONLY)
        except FileNotFoundError:
            raise _not_found(resolved) from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            st_fd = os.fstat(fd)
            try:
                st_path = os.stat(resolved)
            except FileNotFoundError:
                raise _not_found(resolved) from None
            if (st_fd.st_dev, st_fd.st_ino) == (st_path.st_dev, st_path.st_ino):
                return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)


def md_append(
    path: str,
    section: str,
    body: str,
    *,
    idempotency_key: str | None = None,
    repo_root: Path | None = None,
) -> AppendResult:
    root = repo_root if repo_root is not None else Path.cwd()
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise PathTraversalError(f"Path traversal detected: {path}")
    if not resolved.exists():
        raise _not_found(resolved)

    body_hash = _hash16(body)

    fd = _open_locked(resolved, path)
    try:
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as f:
            content = f.read()
        status, new_content = _process_append(
            content, section, body, body_hash, idempotency_key
        )
        if new_content is not None:
            mode = stat.S_IMODE(os.fstat(fd).st_mode)
            atomic_write_text(resolved, new_content)
            os.chmod(resolved, mode)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    return AppendResult(
        status=status,
        path=path,
        section=section,
        body_hash=body_hash,
    )
