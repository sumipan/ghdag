from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ghdag.cleanup import CleanupResult, file_timestamp
from ghdag.cleanup.archiver import QueueArchiver
from ghdag.cleanup.link_rewriter import LinkRewriter
from ghdag.cleanup.orphan_detector import OrphanDetector
from ghdag.cleanup.pruner import ExecJsonlPruner
from ghdag.core.exceptions import GhdagError
from ghdag.core.vocabulary import DONE_ORPHAN_ARCHIVED, QUEUE_FILE_RE
from ghdag.io import redo_state
from ghdag.io.done import load_skipped_by_upstream_from_dir, load_succeeded_from_dir

_TS14_RE = re.compile(r"^\d{14}$")
_HEX8_RE = re.compile(r"^[0-9a-fA-F]{8}$")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")


def is_sweepable_extra(name: str) -> str | None:
    """Return the unique-id token that marks name as a one-shot artifact, or None."""
    if name.endswith(".jsonl"):
        return None
    # Covers multi-extension names like foo.json.lock
    if name.endswith(".lock"):
        return None
    if name in {".gitkeep", ".ghdag.lock"}:
        return None
    for token in re.split(r"[-_.]", name):
        if _TS14_RE.match(token):
            return token
        if _HEX8_RE.match(token):
            return token
    return None


def _stopped_group_uuids(exec_lines: list[str], open_uuids: set[str]) -> set[str]:
    """Return UUIDs in ``depends`` components that include an open step (failed done or no done marker)."""
    adjacency: dict[str, set[str]] = {}
    for line in exec_lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        uuid_raw = rec.get("uuid")
        if not isinstance(uuid_raw, str) or not uuid_raw:
            continue
        uuid = uuid_raw.lower()
        adjacency.setdefault(uuid, set())
        depends = rec.get("depends")
        if not isinstance(depends, list):
            continue
        for dep_raw in depends:
            if not isinstance(dep_raw, str) or not dep_raw:
                continue
            dep = dep_raw.lower()
            adjacency.setdefault(dep, set())
            adjacency[uuid].add(dep)
            adjacency[dep].add(uuid)

    open_set = {u.lower() for u in open_uuids}
    stopped: set[str] = set()
    seen: set[str] = set()
    for start in adjacency:
        if start in seen:
            continue
        stack = [start]
        component: list[str] = []
        has_open = False
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            component.append(node)
            if node in open_set:
                has_open = True
            for neighbor in adjacency.get(node, ()):
                if neighbor not in seen:
                    stack.append(neighbor)
        if has_open:
            stopped.update(component)
    return stopped


def cleanup_queue(
    queue_dir: Path,
    archive_dir: Path,
    done_dir: Path,
    exec_jsonl: Path,
    cutoff_days: int = 1,
    orphan_days: int = 7,
    dry_run: bool = False,
    auto_repair: bool = False,
) -> CleanupResult:
    """Run cleanup of the queue directory.

    Phase 1: cleanup driven by exec.jsonl (Case A-F)
    Phase 2: sweep of files not present in exec.jsonl (OrphanDetector)
    Phase 3: catch-all sweep of files not matching QUEUE_FILE_RE

    Steps in the redo range of a check step without a done marker
    (``redo_state.protected_uuids``) are left alone by all three phases.
    Redo state files of check steps no longer in exec.jsonl are removed.
    Stopped DAG groups (any failed done marker or exec row without a done marker
    in a ``depends`` component) are kept until ``orphan_days`` in Phase 1 Case A.
    """
    if not queue_dir.is_dir():
        raise GhdagError(
            f"queue directory does not exist: {queue_dir}",
            code="QUEUE_DIR_NOT_FOUND",
            hint="check that the repository root argument points to a repository with a queue directory",
        )

    now = datetime.now(timezone.utc)
    cutoff_ts = (now - timedelta(days=cutoff_days)).timestamp()
    orphan_ts = (now - timedelta(days=orphan_days)).timestamp()

    done_uuids: set[str] = set()
    if done_dir.is_dir():
        done_uuids = {p.name.lower() for p in done_dir.iterdir()}

    by_uuid: dict[str, dict] = {}
    for path in queue_dir.iterdir():
        if not path.is_file() or path.suffix != ".md":
            continue
        m = QUEUE_FILE_RE.match(path.name)
        if not m:
            continue
        ts, tool, kind, uuid_raw = m.groups()
        uuid = uuid_raw.lower()
        _rec = by_uuid.setdefault(uuid, {"ts": ts, "tool": tool})
        _rec[kind] = path

    archiver = QueueArchiver(archive_dir, dry_run)
    pruner = ExecJsonlPruner(exec_jsonl, dry_run)

    exec_lines, all_exec_uuids = pruner.load()
    protected = redo_state.protected_uuids(exec_lines, done_uuids)
    succeeded = {u.lower() for u in load_succeeded_from_dir(done_dir)}
    skipped_by_upstream = {u.lower() for u in load_skipped_by_upstream_from_dir(done_dir)}
    failed_done = done_uuids - succeeded - skipped_by_upstream
    unfinished = all_exec_uuids - done_uuids
    stopped_group_uuids = _stopped_group_uuids(exec_lines, failed_done | unfinished)

    archived_done = 0
    archived_orphan = 0
    detected_orphan = 0
    detected_dead = 0
    all_moved: list[tuple[Path, Path]] = []
    prune_uuids: set[str] = set()
    detected_uuids: set[str] = set()
    deferred_done_deletes: set[str] = set()
    actions: list[str] = []
    detections: list[str] = []

    # ── Phase 1: cleanup driven by exec.jsonl ──────────────────────────
    for line in exec_lines:
        uuid = ExecJsonlPruner.extract_uuid(line)
        if not uuid or uuid in protected:
            continue

        entry = by_uuid.get(uuid)
        is_done = uuid in done_uuids

        if is_done:
            if entry is not None:
                ref_path = (
                    entry.get("order")
                    or entry.get("result")
                    or entry.get("final")
                    or entry.get("stderr")
                )
                assert ref_path is not None
                mtime = file_timestamp(ref_path)
                done_cutoff_ts = orphan_ts if uuid in stopped_group_uuids else cutoff_ts
                if mtime <= done_cutoff_ts:
                    # Case A: old → archive + prune
                    all_moved.extend(
                        archiver.archive_files(entry, orphan=False, actions=actions)
                    )
                    deferred_done_deletes.add(uuid)
                    prune_uuids.add(uuid)
                    archived_done += 1
                # else Case B: new → keep
            else:
                # Case C: done present, file missing (stuck)
                if dry_run:
                    actions.append(f"[dry] prune stuck exec entry: {uuid}")
                prune_uuids.add(uuid)
        else:
            if entry is not None:
                ref_path = (
                    entry.get("order")
                    or entry.get("result")
                    or entry.get("final")
                    or entry.get("stderr")
                )
                assert ref_path is not None
                mtime = file_timestamp(ref_path)
                if mtime <= orphan_ts:
                    # Case D: old orphan
                    if auto_repair:
                        if not dry_run:
                            done_dir.mkdir(parents=True, exist_ok=True)
                            flag = done_dir / uuid
                            flag.write_text(DONE_ORPHAN_ARCHIVED, encoding="utf-8")
                        else:
                            actions.append(f"[dry] create done marker (orphan): {uuid}")
                        all_moved.extend(
                            archiver.archive_files(entry, orphan=True, actions=actions)
                        )
                        prune_uuids.add(uuid)
                        archived_orphan += 1
                    else:
                        files = [
                            k
                            for k in ("order", "result", "final", "stderr")
                            if entry.get(k)
                        ]
                        age_days = int((now.timestamp() - mtime) / 86400)
                        detections.append(
                            f"[cleanup] ORPHAN detected: uuid={uuid}, files={files}, "
                            f"age={age_days}d (use --auto-repair to fix)"
                        )
                        detected_orphan += 1
                        detected_uuids.add(uuid)
                # else Case E: new → keep
            else:
                # Case F: done absent, file missing (dead entry)
                if auto_repair:
                    if dry_run:
                        actions.append(f"[dry] prune dead exec entry: {uuid}")
                    prune_uuids.add(uuid)
                else:
                    detections.append(
                        f"[cleanup] DEAD_ENTRY detected: uuid={uuid} (use --auto-repair to fix)"
                    )
                    detected_dead += 1

    pruned_exec = pruner.prune(exec_lines, prune_uuids, actions=actions)

    for uuid in deferred_done_deletes:
        flag = done_dir / uuid
        if flag.exists():
            if dry_run:
                actions.append(f"[dry] remove jobs/done: {uuid}")
            else:
                flag.unlink()

    # ── Phase 2: sweep of files not present in exec.jsonl ─────────────────
    active_uuids = all_exec_uuids - prune_uuids
    detector = OrphanDetector(queue_dir, done_dir, archiver, cutoff_ts, orphan_ts, dry_run)
    unprotected = {u: e for u, e in by_uuid.items() if u not in protected}
    p2_done, p2_orphan, p2_moved = detector.sweep(
        unprotected, active_uuids, done_uuids, prune_uuids, actions=actions
    )
    archived_done += p2_done
    archived_orphan += p2_orphan
    all_moved.extend(p2_moved)

    # ── Phase 3: catch-all sweep — bulk-archive files not matching QUEUE_FILE_RE ──
    swept_extras = 0
    for path in queue_dir.iterdir():
        if not path.is_file():
            continue
        token = is_sweepable_extra(path.name)
        if token is None:
            continue
        m = QUEUE_FILE_RE.match(path.name)
        if m and m.group(4).lower() in detected_uuids:
            continue
        um = _UUID_RE.search(path.name)
        if um and um.group(0).lower() in protected:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        mtime = st.st_mtime
        if mtime > orphan_ts:
            continue
        age_days = int((now.timestamp() - mtime) / 86400)
        mtime_dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
        yyyymm = f"{mtime_dt.year}-{mtime_dt.month:02d}"
        dest_dir = archive_dir / yyyymm / "extras"
        if dry_run:
            actions.append(
                f"[dry] sweep extras: {path.name} → {dest_dir / path.name}"
                f" (token={token}, age={age_days}d)"
            )
        else:
            dest_dir.mkdir(parents=True, exist_ok=True)
            path.rename(dest_dir / path.name)
            actions.append(
                f"sweep extras: {path.name} → {dest_dir / path.name}"
                f" (token={token}, age={age_days}d)"
            )
        swept_extras += 1

    redo_state.remove_stale_states(
        redo_state.state_dir(queue_dir),
        all_exec_uuids - prune_uuids,
        dry_run=dry_run,
        actions=actions,
    )

    rewriter = LinkRewriter(queue_dir, dry_run)
    rewriter.rewrite(all_moved)

    return CleanupResult(
        archived_done=archived_done,
        archived_orphan=archived_orphan,
        pruned_exec=pruned_exec,
        swept_extras=swept_extras,
        detected_orphan=detected_orphan,
        detected_dead=detected_dead,
        actions=actions,
        detections=detections,
    )
