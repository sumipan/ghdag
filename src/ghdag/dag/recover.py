"""dag/recover.py — recover failed or pending steps from an existing handler run."""

from __future__ import annotations

import logging
import os
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ghdag.core.exceptions import GhdagError
from ghdag.core.timefmt import FILE_STAMP_UTC_Z, file_stamp
from ghdag.status import read_step_records, to_recover_status

logger = logging.getLogger(__name__)

_ORDER_PATH_RE = re.compile(r"[\w./-]+-order-([0-9a-f-]{36})\.md")


@dataclass
class RecoverStepInfo:
    uuid: str
    step_name: str
    depends: list[str]
    command: str
    status: str  # success | failed | pending | running | skipped
    result_path: str | None = None


@dataclass
class RecoverPlan:
    idempotency_key: str
    generation: int
    steps: list[RecoverStepInfo]
    rerun_uuids: list[str]


@dataclass
class RecoverResult:
    plan: RecoverPlan
    dry_run: bool
    recovered: int
    warnings: list[str]
    errors: list[str]
    archived: list[tuple[str, str]] = field(default_factory=list)


class RecoverError(GhdagError):
    """Recover cannot proceed (e.g. missing order files)."""

    code = "RECOVER_NOT_POSSIBLE"
    exit_code = 1


def plan_recover(
    *,
    state_dir: str | Path,
    exec_jsonl_path: str | Path,
    workflow_name: str,
    handler_name: str,
    issue_number: int,
    queue_dir: str | Path,
    done_dir: str | Path,
    from_step: str | None = None,
    running_uuids: set[str] | None = None,
) -> RecoverPlan:
    """Build a recover plan for the current handler generation."""
    generation, idempotency_key, records = read_step_records(
        state_dir=state_dir,
        exec_jsonl_path=exec_jsonl_path,
        workflow_name=workflow_name,
        handler_name=handler_name,
        issue_number=issue_number,
        done_dir=done_dir,
        running_uuids=running_uuids,
    )
    if not records:
        return RecoverPlan(
            idempotency_key=idempotency_key,
            generation=generation,
            steps=[],
            rerun_uuids=[],
        )

    step_infos: list[RecoverStepInfo] = [
        RecoverStepInfo(
            uuid=rec.uuid,
            step_name=rec.step_name,
            depends=list(rec.depends),
            command=rec.command,
            status=to_recover_status(rec.status),
            result_path=rec.result_path,
        )
        for rec in records
    ]

    downstream_uuids: set[str] | None = None
    if from_step is not None:
        start_uuid = _find_step_uuid(step_infos, from_step)
        if start_uuid is None:
            raise RecoverError(
                f"step '{from_step}' not found in run (idempotency_key={idempotency_key})"
            )
        downstream_uuids = _collect_downstream(start_uuid, step_infos)

    rerun_uuids: list[str] = []
    for info in _topological_sort(step_infos):
        if info.status == "success":
            continue
        if downstream_uuids is not None and info.uuid not in downstream_uuids:
            continue
        if info.status == "running":
            continue
        rerun_uuids.append(info.uuid)

    return RecoverPlan(
        idempotency_key=idempotency_key,
        generation=generation,
        steps=step_infos,
        rerun_uuids=rerun_uuids,
    )


def execute_recover(
    plan: RecoverPlan,
    *,
    queue_dir: str | Path,
    done_dir: str | Path,
    dry_run: bool = False,
    running_uuids: set[str] | None = None,
    keep_results: bool = False,
    now: datetime | None = None,
) -> RecoverResult:
    """Execute (or dry-run) a recover plan."""
    queue_path = Path(queue_dir)
    done_path = Path(done_dir)
    cwd = queue_path.parent
    running = running_uuids or set()
    warnings: list[str] = []
    errors: list[str] = []
    recovered = 0
    archived: list[tuple[str, str]] = []

    ts = prev_timestamp(now)

    rerun_set = set(plan.rerun_uuids)
    for info in plan.steps:
        if info.uuid in running and info.uuid in rerun_set:
            msg = (
                f"step '{info.step_name}' (uuid={info.uuid}) is running — skipped"
            )
            warnings.append(msg)
            logger.warning(
                "%s; wait for it to finish or stop it with ghdag dag cancel, then run recover again",
                msg,
            )

    for uuid in plan.rerun_uuids:
        if uuid in running:
            continue
        info = next(s for s in plan.steps if s.uuid == uuid)
        order_path = _resolve_order_path(info, queue_path)
        if order_path is None or not order_path.is_file():
            expected = _expected_order_path(info.uuid, queue_path)
            errors.append(
                f"order file missing for step '{info.step_name}' "
                f"(uuid={uuid}, expected={expected})"
            )
    if errors:
        errors.append(
            "  → Recover is not possible. Start a new run with: "
            "ghdag trigger --issue <N> --handler <handler> --redispatch --reason \"...\""
        )
        raise RecoverError("\n".join(errors))

    for uuid in plan.rerun_uuids:
        if uuid in running:
            continue
        info = next(s for s in plan.steps if s.uuid == uuid)

        result_src: str | None = None
        result_dst: str | None = None
        if not keep_results and info.result_path is not None:
            rp = Path(info.result_path)
            if not rp.is_absolute():
                rp = cwd / rp
            if rp.is_file():
                dst = prev_result_path(rp, ts)
                result_src = str(rp)
                result_dst = str(dst)
                if not dry_run:
                    try:
                        os.replace(rp, dst)
                    except OSError as exc:
                        raise RecoverError(
                            f"failed to archive result for step '{info.step_name}' "
                            f"(uuid={uuid}): {exc}"
                        ) from exc
                archived.append((result_src, result_dst))

        if dry_run:
            continue

        done_file = done_path / uuid
        if done_file.is_file():
            done_file.unlink()
        recovered += 1

    return RecoverResult(
        plan=plan,
        dry_run=dry_run,
        recovered=recovered,
        warnings=warnings,
        errors=errors,
        archived=archived,
    )


def prev_result_path(result_path: Path, ts: str) -> Path:
    """Return a free archive path ``<result>.prev-<ts>`` for ``result_path``.

    When that name is taken (two archives within the same second), a counter is
    appended (``.prev-<ts>-1``, ``-2``, ...) so an earlier archive is never
    overwritten.
    """
    candidate = Path(f"{result_path}.prev-{ts}")
    n = 0
    while candidate.exists():
        n += 1
        candidate = Path(f"{result_path}.prev-{ts}-{n}")
    return candidate


def prev_timestamp(now: datetime | None = None) -> str:
    """Return the UTC timestamp used in ``.prev-<ts>`` archive names."""
    return file_stamp(now or datetime.now(timezone.utc), FILE_STAMP_UTC_Z)


def format_recover_plan(plan: RecoverPlan) -> str:
    """Human-readable summary for --dry-run output."""
    lines = [
        f"idempotency_key: {plan.idempotency_key}",
        f"generation: {plan.generation}",
        f"steps: {len(plan.steps)}",
        f"rerun targets: {len(plan.rerun_uuids)}",
        "",
    ]
    uuid_set = set(plan.rerun_uuids)
    for info in plan.steps:
        marker = " [rerun]" if info.uuid in uuid_set else ""
        deps = ", ".join(info.depends) if info.depends else "-"
        lines.append(
            f"  {info.step_name} uuid={info.uuid} status={info.status} depends=[{deps}]{marker}"
        )
    return "\n".join(lines)


def running_uuids_from_queue_dir(queue_dir: str | Path) -> set[str]:
    """Collect running task UUIDs from ``queue_dir/running/*.json`` stems.

    Missing ``running/`` directory yields an empty set (not an error).
    """
    running_dir = Path(queue_dir) / "running"
    if not running_dir.is_dir():
        return set()
    return {p.stem for p in running_dir.glob("*.json")}


def _find_step_uuid(step_infos: list[RecoverStepInfo], step_name: str) -> str | None:
    for info in step_infos:
        if info.step_name == step_name:
            return info.uuid
    return None


def _collect_downstream(start_uuid: str, step_infos: list[RecoverStepInfo]) -> set[str]:
    """Return start_uuid and all transitive dependents."""
    dependents: dict[str, list[str]] = {info.uuid: [] for info in step_infos}
    for info in step_infos:
        for dep in info.depends:
            if dep in dependents:
                dependents[dep].append(info.uuid)

    result = {start_uuid}
    queue: deque[str] = deque([start_uuid])
    while queue:
        current = queue.popleft()
        for child in dependents.get(current, []):
            if child not in result:
                result.add(child)
                queue.append(child)
    return result


def _topological_sort(step_infos: list[RecoverStepInfo]) -> list[RecoverStepInfo]:
    by_uuid = {info.uuid: info for info in step_infos}
    in_degree = {info.uuid: 0 for info in step_infos}
    adjacency: dict[str, list[str]] = {info.uuid: [] for info in step_infos}

    for info in step_infos:
        for dep in info.depends:
            if dep in by_uuid:
                adjacency[dep].append(info.uuid)
                in_degree[info.uuid] += 1

    queue = deque([uid for uid, deg in in_degree.items() if deg == 0])
    ordered: list[RecoverStepInfo] = []
    while queue:
        uid = queue.popleft()
        ordered.append(by_uuid[uid])
        for child in adjacency[uid]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)
    return ordered


def _resolve_order_path(info: RecoverStepInfo, queue_dir: Path) -> Path | None:
    match = _ORDER_PATH_RE.search(info.command)
    if match:
        candidate = queue_dir / Path(match.group(0)).name
        if candidate.is_file():
            return candidate
        alt = Path(match.group(0))
        if alt.is_file():
            return alt

    expected = _expected_order_path(info.uuid, queue_dir)
    if expected.is_file():
        return expected
    return None


def _expected_order_path(uuid: str, queue_dir: Path) -> Path:
    if not queue_dir.is_dir():
        return queue_dir / f"*-order-{uuid}.md"
    matches = list(queue_dir.glob(f"*-order-{uuid}.md"))
    if matches:
        return matches[0]
    return queue_dir / f"*-order-{uuid}.md"
