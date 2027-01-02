"""ghdag.vcs.sink — one-shot git sink (stage -> commit -> fetch -> rebase -> push).

A ``GitSink`` owns a set of path prefixes inside one repository and commits only
the paths it is given. All sinks sharing a repository serialize through an
``flock`` on ``<git-common-dir>/ghdag-vcs.lock`` (across processes as well).
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ghdag.core.exceptions import ConfigError, GhdagError
from ghdag.core.result_text import _first_line
from ghdag.core.timefmt import FILE_STAMP_LOCAL_T, file_stamp
from ghdag.io.atomic import file_lock
from ghdag.io.audit import append_audit_record, now_ts

__all__ = [
    "CommitResult",
    "ConflictError",
    "GitCommandError",
    "GitSink",
    "NullSink",
    "OwnershipError",
]

_LOCK_NAME = "ghdag-vcs.lock"
_LAST_PUSH_NAME = "ghdag-vcs-last-push"
_MAX_PUSH_RETRIES = 2
_ALLOW_PREFIXES_HINT = (
    'use a list of path prefixes such as ["docs/"], or ["."] for the whole repository'
)
# Variables that would redirect git away from repo_root (e.g. when run from a hook).
_GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


@dataclass(frozen=True)
class CommitResult:
    committed: bool
    pushed: bool
    skipped: bool = False
    reason: str | None = None
    sha: str | None = None
    paths: tuple[str, ...] = ()
    recovered_rebase: bool = False
    autostash_ref: str | None = None


@dataclass(frozen=True)
class _Recovery:
    recovered: bool
    autostash_ref: str | None


class OwnershipError(GhdagError, ValueError):
    """A path is outside ``allow_prefixes`` or the subject does not start with ``<owner>(``."""

    code = "VCS_OWNERSHIP"


class GitCommandError(GhdagError, RuntimeError):
    """A git command run by the sink failed."""

    code = "GIT_COMMAND_FAILED"
    exit_code = 1


class ConflictError(GhdagError, RuntimeError):
    """Rebase onto the remote conflicted; local versions were saved under ``inbox/``."""

    code = "VCS_CONFLICT"

    def __init__(
        self,
        message: str,
        inbox_paths: Sequence[Path] = (),
        *,
        hint: str | None = None,
    ) -> None:
        GhdagError.__init__(self, message, hint=hint)
        self.inbox_paths: tuple[Path, ...] = tuple(inbox_paths)


def _parse_push(push: str) -> tuple[str, float]:
    if push in ("immediate", "manual"):
        return push, 0.0
    if push.startswith("debounce:"):
        raw = push.split(":", 1)[1]
        try:
            sec = float(raw)
        except ValueError:
            raise ConfigError(
                f"invalid push policy: {push!r}",
                code="VCS_CONFIG_INVALID",
                hint="use immediate, manual, or debounce:<seconds> for push",
            ) from None
        if sec < 0:
            raise ConfigError(
                f"invalid push policy: {push!r}",
                code="VCS_CONFIG_INVALID",
                hint="debounce seconds must be non-negative",
            )
        return "debounce", sec
    raise ConfigError(
        f"invalid push policy: {push!r} (expected immediate | debounce:<sec> | manual)",
        code="VCS_CONFIG_INVALID",
        hint="use immediate, manual, or debounce:<seconds> for push",
    )


def _normalize_allow_prefixes(value: object, *, sink: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ConfigError(
            f"invalid allow_prefixes for sink {sink!r}: {value!r}",
            code="VCS_CONFIG_INVALID",
            hint=_ALLOW_PREFIXES_HINT,
        )
    if not value:
        raise ConfigError(
            f"invalid allow_prefixes for sink {sink!r}: {value!r}",
            code="VCS_CONFIG_INVALID",
            hint=_ALLOW_PREFIXES_HINT,
        )
    for item in value:
        if not isinstance(item, str):
            raise ConfigError(
                f"invalid allow_prefixes for sink {sink!r}: {value!r}",
                code="VCS_CONFIG_INVALID",
                hint=_ALLOW_PREFIXES_HINT,
            )
    if any(item == "" for item in value):
        raise ConfigError(
            f"empty string in allow_prefixes for sink {sink!r}: {value!r}",
            code="VCS_CONFIG_INVALID",
            hint=_ALLOW_PREFIXES_HINT,
        )
    return tuple(value)


class NullSink:
    """Sink that never touches git; every call returns ``skipped=True``."""

    def __init__(self, name: str, *, reason: str, audit_path: Path | None = None) -> None:
        self.name = name
        self.reason = reason
        self.audit_path = Path(audit_path) if audit_path else None

    def commit(
        self,
        paths: Sequence[str],
        message: str,
        *,
        trailers: Mapping[str, str] | None = None,
    ) -> CommitResult:
        result = CommitResult(
            committed=False, pushed=False, skipped=True, reason=self.reason, paths=tuple(paths)
        )
        if self.audit_path is not None:
            trailers = trailers or {}
            append_audit_record(
                self.audit_path,
                {
                    "schema_version": 1,
                    "event_type": "vcs_skipped",
                    "timestamp": now_ts(),
                    "sink": self.name,
                    "owner": None,
                    "layer": None,
                    "host": socket.gethostname(),
                    "paths": list(result.paths),
                    "sha": None,
                    "pushed": False,
                    "reason": self.reason,
                    "execution_id": trailers.get("Execution-Id"),
                    "correlation_id": trailers.get("Correlation-Id"),
                },
            )
        return result

    def flush(self) -> CommitResult:
        return CommitResult(committed=False, pushed=False, skipped=True, reason=self.reason)


def _under_prefix(path: str, prefix: str) -> bool:
    """True if path is the prefix itself or inside it as a directory."""
    if prefix == ".":
        return True
    base = prefix.rstrip("/")
    return path == base or path.startswith(base + "/")


class GitSink:
    """Commit a fixed set of owned paths to one repository and sync with its remote."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        name: str,
        branch: str,
        owner: str,
        allow_prefixes: Sequence[str],
        remote: str = "origin",
        push: str = "immediate",
        layer: str | None = None,
        audit_path: Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.name = name
        self.branch = branch
        self.owner = owner
        self.allow_prefixes = _normalize_allow_prefixes(allow_prefixes, sink=name)
        self.remote = remote
        self.push = push
        self._push_mode, self._debounce_sec = _parse_push(push)
        self.layer = layer or owner
        self.audit_path = Path(audit_path) if audit_path else None
        self._host = socket.gethostname()

    # --- public API ---

    def commit(
        self,
        paths: Sequence[str],
        message: str,
        *,
        trailers: Mapping[str, str] | None = None,
    ) -> CommitResult:
        paths_t = tuple(paths)
        self._check_ownership(paths_t, message)
        trailers = dict(trailers or {})
        with self._locked():
            rec = self._recover_leftover_rebase()
            self._git("add", "--", *paths_t)
            if self._git("diff", "--cached", "--quiet", "--", *paths_t, check=False).returncode == 0:
                result = CommitResult(
                    committed=False,
                    pushed=False,
                    skipped=True,
                    reason="no changes",
                    paths=paths_t,
                    recovered_rebase=rec.recovered,
                    autostash_ref=rec.autostash_ref,
                )
                self._audit("vcs_skipped", result, trailers)
                return result

            self._git("commit", "-m", message, "-m", self._trailer_block(trailers), "--", *paths_t)
            sha = self._head()

            if self._push_mode == "manual":
                result = CommitResult(
                    committed=True,
                    pushed=False,
                    sha=sha,
                    paths=paths_t,
                    recovered_rebase=rec.recovered,
                    autostash_ref=rec.autostash_ref,
                )
            elif self._push_mode == "debounce" and not self._debounce_elapsed():
                result = CommitResult(
                    committed=True,
                    pushed=False,
                    reason="push deferred",
                    sha=sha,
                    paths=paths_t,
                    recovered_rebase=rec.recovered,
                    autostash_ref=rec.autostash_ref,
                )
            else:
                try:
                    pushed, reason = self._sync()
                except ConflictError as exc:
                    conflict = CommitResult(
                        committed=True,
                        pushed=False,
                        reason=str(exc),
                        sha=sha,
                        paths=paths_t,
                        recovered_rebase=rec.recovered,
                        autostash_ref=rec.autostash_ref,
                    )
                    self._audit("vcs_conflict", conflict, trailers)
                    raise
                result = CommitResult(
                    committed=True,
                    pushed=pushed,
                    reason=reason,
                    sha=self._head(),
                    paths=paths_t,
                    recovered_rebase=rec.recovered,
                    autostash_ref=rec.autostash_ref,
                )
            self._audit("vcs_commit", result, trailers)
            return result

    def flush(self) -> CommitResult:
        """Push commits that were left unpushed by ``manual`` / ``debounce`` policies."""
        with self._locked():
            rec = self._recover_leftover_rebase()
            ahead = self._git(
                "rev-list", "--count", f"{self.remote}/{self.branch}..HEAD", check=False
            )
            if ahead.returncode == 0 and ahead.stdout.strip() == "0":
                return CommitResult(
                    committed=False,
                    pushed=False,
                    skipped=True,
                    reason="no changes",
                    recovered_rebase=rec.recovered,
                    autostash_ref=rec.autostash_ref,
                )
            try:
                pushed, reason = self._sync()
            except ConflictError as exc:
                self._audit(
                    "vcs_conflict",
                    CommitResult(
                        committed=False,
                        pushed=False,
                        reason=str(exc),
                        recovered_rebase=rec.recovered,
                        autostash_ref=rec.autostash_ref,
                    ),
                    {},
                )
                raise
            return CommitResult(
                committed=False,
                pushed=pushed,
                reason=reason,
                sha=self._head(),
                recovered_rebase=rec.recovered,
                autostash_ref=rec.autostash_ref,
            )

    # --- validation ---

    def _check_ownership(self, paths: tuple[str, ...], message: str) -> None:
        if not paths:
            raise OwnershipError(
                "no paths given",
                hint="pass at least one path under the configured allow_prefixes",
            )
        for p in paths:
            parts = Path(p).parts
            if Path(p).is_absolute() or ".." in parts:
                raise OwnershipError(
                    f"path must be relative to repo_root without '..': {p!r}",
                    hint="paths must be relative to repo_root without '..'",
                )
            if not any(_under_prefix(p, prefix) for prefix in self.allow_prefixes):
                raise OwnershipError(
                    f"path {p!r} is outside allow_prefixes {list(self.allow_prefixes)} "
                    f"of sink {self.name!r}",
                    hint=f"allowed prefixes: {list(self.allow_prefixes)}",
                )
        subject = message.splitlines()[0] if message else ""
        if not subject.startswith(f"{self.owner}("):
            raise OwnershipError(
                f"commit subject must start with {self.owner + '('!r}: {subject!r}",
                hint=f"subject must start with '{self.owner}('",
            )

    # --- git plumbing ---

    def _git(
        self, *args: str, check: bool = True, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd if cwd is not None else self.repo_root,
            env=env,
            capture_output=True,
            text=True,
        )
        if check and proc.returncode != 0:
            raise GitCommandError(
                f"git {' '.join(args[:2])} failed ({proc.returncode}): {_first_line(proc.stderr)}",
                hint=f"run 'git {' '.join(args)}' in {self.repo_root} to see the full stderr",
            )
        return proc

    def _head(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def _common_dir(self) -> Path:
        raw = self._git("rev-parse", "--git-common-dir").stdout.strip()
        path = Path(raw)
        return path if path.is_absolute() else (self.repo_root / path).resolve()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock_path = self._common_dir() / _LOCK_NAME
        with file_lock(lock_path):
            yield

    def _trailer_block(self, trailers: Mapping[str, str]) -> str:
        lines = [f"Layer: {self.layer}", f"Host: {self._host}"]
        lines += [f"{k}: {v}" for k, v in trailers.items() if k not in ("Layer", "Host")]
        return "\n".join(lines)

    def _debounce_elapsed(self) -> bool:
        stamp = self._common_dir() / _LAST_PUSH_NAME
        try:
            last = float(stamp.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return True
        return time.time() - last >= self._debounce_sec

    def _record_push(self) -> None:
        (self._common_dir() / _LAST_PUSH_NAME).write_text(f"{time.time():.3f}\n", encoding="utf-8")

    def _sync(self) -> tuple[bool, str | None]:
        """fetch -> (rebase in a linked work tree) -> push, retrying non-fast-forward rejections.

        Returns ``(pushed, reason)``. Raises ``ConflictError`` on rebase conflicts.
        """
        upstream = f"{self.remote}/{self.branch}"
        reason: str | None = None
        for _ in range(_MAX_PUSH_RETRIES + 1):
            fetch = self._git("fetch", self.remote, self.branch, check=False)
            if fetch.returncode != 0:
                return False, f"push failed: {_first_line(fetch.stderr)}"
            ancestor = self._git("merge-base", "--is-ancestor", upstream, "HEAD", check=False)
            if ancestor.returncode != 0:
                self._rebase_in_linked_worktree(upstream)
            push = self._git("push", self.remote, f"HEAD:{self.branch}", check=False)
            if push.returncode == 0:
                self._record_push()
                return True, None
            reason = f"push failed: {_first_line(push.stderr)}"
            stderr = push.stderr.lower()
            if not ("non-fast-forward" in stderr or "fetch first" in stderr or "[rejected]" in stderr):
                return False, reason
        return False, reason

    def _rebase_in_linked_worktree(self, upstream: str) -> None:
        """Rebase HEAD onto ``upstream`` in a temporary linked work tree, then move the branch.

        The main work tree is only touched by ``git reset --keep``, which leaves files
        outside the incoming diff (and their unstaged changes) alone. No stash is made.
        """
        tmp = Path(tempfile.mkdtemp(prefix="ghdag-vcs-rebase-"))
        wt = tmp / "wt"
        try:
            self._git("worktree", "prune")
            self._git("worktree", "add", "--detach", str(wt), "HEAD")
            rebase = self._git("rebase", upstream, check=False, cwd=wt)
            if rebase.returncode != 0:
                self._handle_rebase_failure(upstream, rebase, cwd=wt)
            new_head = self._git("rev-parse", "HEAD", cwd=wt).stdout.strip()
        finally:
            self._git("worktree", "remove", "--force", str(wt), check=False)
            self._git("worktree", "prune", check=False)
            shutil.rmtree(tmp, ignore_errors=True)
        reset = self._git("reset", "--keep", new_head, check=False)
        if reset.returncode != 0:
            raise GitCommandError(
                "rebase result could not be applied because of local changes: "
                f"{(reset.stderr or reset.stdout).strip()}; the changes are still in the work tree "
                f"and the rebased commit is {new_head}",
                hint=(
                    "commit or move those changes away, then run "
                    f"'git reset --keep {new_head}' in {self.repo_root} (or call the sink again)"
                ),
            )

    def _leftover_rebase_dir(self) -> Path | None:
        for name in ("rebase-merge", "rebase-apply"):
            raw = self._git("rev-parse", "--git-path", name).stdout.strip()
            path = Path(raw)
            if not path.is_absolute():
                path = self.repo_root / path
            if path.is_dir():
                return path
        return None

    def _recover_leftover_rebase(self) -> _Recovery:
        """Clear a rebase state left behind by an interrupted run, keeping its autostash.

        The autostash is moved to the stash list, never applied: the files it touches
        may have changed since.
        """
        leftover = self._leftover_rebase_dir()
        if leftover is None:
            return _Recovery(False, None)
        unmerged = self._git("diff", "--name-only", "--diff-filter=U").stdout.split()
        if unmerged:
            raise GitCommandError(
                f"leftover rebase state in {leftover.name}/ with unmerged paths: "
                f"{', '.join(unmerged)}",
                hint=(
                    "resolve the conflicts and run 'git rebase --continue', "
                    f"or run 'git rebase --abort', in {self.repo_root}"
                ),
            )
        autostash_file = leftover / "autostash"
        autostash = (
            autostash_file.read_text(encoding="utf-8").strip() if autostash_file.is_file() else None
        )
        self._git("rebase", "--quit")
        return _Recovery(True, autostash or None)

    def _changed_since(self, upstream: str) -> list[tuple[str, str]]:
        """Return (status letter, path) pairs changed between upstream and HEAD."""
        out = self._git(
            "diff", "-z", "--no-renames", "--name-status", f"{upstream}...HEAD"
        ).stdout
        fields = out.split("\0")
        if fields and fields[-1] == "":
            fields.pop()
        return [(fields[i][:1], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]

    def _handle_rebase_failure(
        self,
        upstream: str,
        rebase: subprocess.CompletedProcess[str],
        *,
        cwd: Path | None = None,
    ) -> None:
        if self._git("rebase", "--abort", check=False, cwd=cwd).returncode != 0:
            leftover = self._leftover_rebase_dir()
            if leftover is not None:
                raise GitCommandError(
                    f"git rebase failed: leftover rebase state in {leftover.name}/ "
                    f"({_first_line(rebase.stderr or rebase.stdout)})",
                    hint=(
                        f"{leftover} is left from an earlier rebase; run 'git rebase --quit' "
                        f"(keeps HEAD and the working tree) or 'git rebase --abort' in {self.repo_root}"
                    ),
                )
            # No rebase in progress: the rebase refused to start (not a content conflict).
            raise GitCommandError(
                f"git rebase failed: {_first_line(rebase.stderr or rebase.stdout)}",
                hint=f"run 'git rebase {upstream}' in {self.repo_root} to see the full stderr",
            )
        changed = self._changed_since(upstream)
        inbox = self.repo_root / "inbox"
        stamp = file_stamp(datetime.now().astimezone(), FILE_STAMP_LOCAL_T)
        saved: list[Path] = []
        for status, rel in changed:
            if status == "D":
                continue  # deleted in HEAD: nothing to save
            show = subprocess.run(
                ["git", "show", f"HEAD:{rel}"],
                cwd=self.repo_root,
                env={k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP},
                capture_output=True,
            )
            reason: str | None = None
            if show.returncode != 0:
                reason = _first_line(show.stderr.decode("utf-8", errors="replace"))
            else:
                dest = inbox / f"{stamp}-{rel.replace('/', '__')}"
                try:
                    inbox.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(show.stdout)
                except OSError as exc:
                    reason = str(exc)
                else:
                    saved.append(dest)
            if reason is not None:
                raise GitCommandError(
                    f"rebase onto {upstream} conflicted and the local version of {rel!r} "
                    f"could not be saved to inbox/: {reason}",
                    hint=(
                        "the local commit is still on the branch and the work tree is unchanged; "
                        f"run 'git rebase {upstream}' in {self.repo_root} and resolve the "
                        "conflict by hand"
                    ),
                )
        self._git("reset", "--keep", upstream)
        raise ConflictError(
            f"rebase onto {upstream} conflicted; saved {len(saved)} file(s) to inbox/",
            inbox_paths=saved,
            hint="local versions were saved under inbox/; resolve and commit again",
        )

    def _audit(self, event: str, result: CommitResult, trailers: Mapping[str, str]) -> None:
        if self.audit_path is None:
            return
        append_audit_record(
            self.audit_path,
            {
                "schema_version": 1,
                "event_type": event,
                "timestamp": now_ts(),
                "sink": self.name,
                "owner": self.owner,
                "layer": self.layer,
                "host": self._host,
                "paths": list(result.paths),
                "sha": result.sha,
                "pushed": result.pushed,
                "reason": result.reason,
                "execution_id": trailers.get("Execution-Id"),
                "correlation_id": trailers.get("Correlation-Id"),
                "recovered_rebase": result.recovered_rebase,
                "autostash_ref": result.autostash_ref,
            },
        )
