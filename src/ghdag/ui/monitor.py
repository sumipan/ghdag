"""DAG monitoring logic — parse exec files and build display rows."""

from __future__ import annotations

import json
import re
import subprocess
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, cast

from ghdag.config.env import resolve_runtime_paths
from ghdag.core.engine_spec import ENGINE_SPECS, InputMode
from ghdag.io.done import dep_succeeded, read_done_content
from ghdag.metrics.parsers import parse_engine_model
from ghdag.pipeline.status import (
    STATE_DEFERRED,
    STATE_EMPTY,
    STATE_ENGINE_ERROR,
    STATE_FAIL,
    STATE_OK,
    STATE_PENDING_DEPS,
    STATE_PENDING_RUN,
    STATE_REJECTED,
    STATE_RUNNING,
    STATE_UNKNOWN_DONE,
    interpret_done,
    label_for_done,
    state_label,
    task_status,
)

QUEUE_TS = re.compile(r"(?:queue|jobs)/(\d{14})")

__all__ = [
    "STATE_PENDING_DEPS", "STATE_PENDING_RUN", "STATE_RUNNING",
    "STATE_DEFERRED",
    "STATE_OK", "STATE_FAIL", "STATE_REJECTED", "STATE_EMPTY", "STATE_ENGINE_ERROR", "STATE_UNKNOWN_DONE",
    "read_done_content", "interpret_done", "dep_succeeded", "label_for_done",
    "task_status", "task_state",
    "Row", "MonitorTask", "build_rows", "filter_rows",
    "relayout_tree_for_visible_rows", "apply_default_monitor_filters",
]

# Filter name (case-insensitive) -> state identifier.
STATE_ALIASES = {
    "pending_deps": STATE_PENDING_DEPS,
    "pending_run": STATE_PENDING_RUN,
    "running": STATE_RUNNING,
    "deferred": STATE_DEFERRED,
    "ok": STATE_OK,
    "success": STATE_OK,
    "fail": STATE_FAIL,
    "failed": STATE_FAIL,
    "rejected": STATE_REJECTED,
    "engine_error": STATE_ENGINE_ERROR,
    "empty": STATE_EMPTY,
    "empty_result": STATE_EMPTY,
    "unknown": STATE_UNKNOWN_DONE,
}


@dataclass
class MonitorTask:
    uuid: str
    command: str
    depends: set
    retry: int = 0
    result_path: str = ""
    idempotency_key: str = ""
    engine: str = ""
    model: str = ""


@dataclass
class Row:
    """One display row. ``state`` is the language-pack label for ``state_id``."""

    uuid: str
    state: str
    cmd_preview: str
    tree_ts: str = ""
    engine_model: str = ""
    order_path: str = ""
    result_path: str = ""
    state_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_ts14(s: str) -> datetime:
    return datetime.strptime(s, "%Y%m%d%H%M%S")


def max_ts_in_command(cmd: str) -> Optional[datetime]:
    best: Optional[datetime] = None
    for m in QUEUE_TS.finditer(cmd):
        try:
            t = _parse_ts14(m.group(1))
        except ValueError:
            continue
        if best is None or t > best:
            best = t
    return best


def topo_sort_tasks(tasks: dict[str, MonitorTask], file_order: list[str]) -> list[str]:
    file_idx = {u: i for i, u in enumerate(file_order)}
    in_deg = {u: sum(1 for d in tasks[u].depends if d in tasks) for u in tasks}
    rev: dict[str, list[str]] = defaultdict(list)
    for u, t in tasks.items():
        for d in t.depends:
            if d in tasks:
                rev[d].append(u)
    for d in rev:
        rev[d].sort(key=lambda x: file_idx.get(x, 10**9))

    ready = [u for u in tasks if in_deg[u] == 0]
    ready.sort(key=lambda x: file_idx.get(x, 10**9))
    result: list[str] = []
    while ready:
        u = ready.pop(0)
        result.append(u)
        for v in rev.get(u, []):
            in_deg[v] -= 1
            if in_deg[v] == 0:
                ready.append(v)
                ready.sort(key=lambda x: file_idx.get(x, 10**9))
    rest = [u for u in tasks if u not in result]
    rest.sort(key=lambda x: file_idx.get(x, 10**9))
    return result + rest


def ts_display(cmd: str) -> str:
    t = max_ts_in_command(cmd)
    if t is None:
        return "\u2014"
    return t.strftime("%Y-%m-%d %H:%M")


def task_state(
    uuid: str,
    task_depends: set[str],
    exec_done_dir: Path,
    running_uuids: Optional[set[str]] = None,
    deferred_uuids: Optional[set[str]] = None,
) -> str:
    """Return the state identifier via ``pipeline.status.task_status``.

    Status judgment is centralized in ``ghdag.status.compute_step_status``
    (shared with ``issue_status``); this wrapper only forwards arguments.
    """
    return task_status(
        uuid,
        exec_done_dir,
        task_depends=task_depends or set(),
        running_uuids=running_uuids,
        deferred_uuids=deferred_uuids,
    )


def _ps_command_blob() -> str:
    for argv in (
        ["ps", "auxww"],
        ["ps", "ax", "-o", "command="],
    ):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
            if r.returncode == 0 and (r.stdout or "").strip():
                return r.stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
    return ""


def running_uuids_from_ps(uuids: Iterable[str]) -> set[str]:
    lower = _ps_command_blob().lower()
    return {u for u in uuids if u.lower() in lower}


def running_uuids_from_jobs_dir(
    jobs_running_dir: Path,
    uuids: Iterable[str],
) -> set[str]:
    """Return uuids that have a ``jobs/running/<uuid>.json`` marker file."""
    if not jobs_running_dir.is_dir():
        return set()
    wanted = set(uuids)
    return {
        p.stem
        for p in jobs_running_dir.glob("*.json")
        if p.stem in wanted
    }


def _normalize_exec_field(value: object) -> str:
    if value is None or not isinstance(value, str):
        return ""
    return value.strip()


def _format_engine_model_display(engine: str, model: str | None) -> str:
    if not engine:
        return ""
    spec = ENGINE_SPECS.get(engine)
    if spec is not None and spec.input_mode is InputMode.ARGV:
        return ""
    if not model:
        return engine
    display_model = model
    prefix = f"{engine}-"
    if display_model.startswith(prefix):
        display_model = display_model[len(prefix) :]
    return f"{engine}/{display_model}"


def _resolve_engine_model_display(
    command: str,
    record_engine: str,
    record_model: str,
) -> str:
    if record_engine:
        return _format_engine_model_display(record_engine, record_model or None)
    engine, model = parse_engine_model(command)
    if engine is None:
        return ""
    return _format_engine_model_display(engine, model)


def extract_engine_model(cmd: str) -> str:
    engine, model = parse_engine_model(cmd)
    if engine is None:
        return ""
    return _format_engine_model_display(engine, model)


_ORDER_PATH_RE = re.compile(r"(?:queue|jobs)/\S+-order-\S+\.md")
_TASK_NAME_MAX = 30


def extract_order_path(cmd: str) -> str:
    m = _ORDER_PATH_RE.search(cmd)
    return m.group(0) if m else ""


_RESULT_PATH_RE = re.compile(r"(?:queue|jobs)/\S+-result-\S+\.md")


def extract_result_path(cmd: str) -> str:
    m = _RESULT_PATH_RE.search(cmd)
    return m.group(0) if m else ""


def _normalize_result_path(result_path: str, repo_root: Path) -> str:
    """Normalize an absolute result_path to a path relative to the repo root."""
    if not result_path or not result_path.startswith("/"):
        return result_path
    try:
        return str(Path(result_path).relative_to(repo_root))
    except ValueError:
        relative = extract_result_path(result_path)
        return relative if relative else result_path


def order_task_name(cmd: str, repo_root: Path) -> Optional[str]:
    m = _ORDER_PATH_RE.search(cmd)
    if not m:
        return None
    order_path = repo_root / m.group(0)
    try:
        first = order_path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first or first.startswith("#"):
        return None
    if len(first) <= _TASK_NAME_MAX:
        return first
    return None


_WORKFLOW_KEY_RE = re.compile(r"^([^:]+):([^:]+):(\d+)$")


def cmd_preview(cmd: str, n: int = 48, repo_root: Optional[Path] = None, *, idempotency_key: Optional[str] = "") -> str:
    # Defensive: other subsystems (submit/audit/hooks) type idempotency_key as
    # `str | None = None`, so API callers may pass None directly. Normalize to
    # an empty string so `_WORKFLOW_KEY_RE.match(None)` does not raise
    # TypeError.
    if not idempotency_key:
        idempotency_key = ""
    m = _WORKFLOW_KEY_RE.match(idempotency_key)
    if m:
        return f"#{m.group(3)} \u00b7 {m.group(2)}"
    if repo_root is not None:
        name = order_task_name(cmd, repo_root)
        if name:
            return name
    one = " ".join(cmd.split())
    return one if len(one) <= n else one[: n - 1] + "\u2026"


def _rows_with_tree_layout(
    tasks: dict[str, MonitorTask],
    file_order: list[str],
    pending: dict[str, Row],
) -> list[Row]:
    if not pending:
        return []
    topo_order = topo_sort_tasks(tasks, file_order)
    topo_pos = {u: i for i, u in enumerate(topo_order)}
    file_idx = {u: i for i, u in enumerate(file_order)}
    visible = set(pending.keys())

    def root_sort_key(u: str) -> tuple:
        t = max_ts_in_command(tasks[u].command)
        fi = file_idx.get(u, 10**9)
        if t is None:
            return (1, fi)
        return (0, t, fi)

    def primary_visible(task: MonitorTask) -> Optional[str]:
        deps = [d for d in task.depends if d in visible]
        if not deps:
            return None
        return cast(str, max(deps, key=lambda d: topo_pos[d]))

    children: dict[str, list[str]] = defaultdict(list)
    roots: list[str] = []
    for u in topo_order:
        if u not in visible:
            continue
        p = primary_visible(tasks[u])
        if p is None:
            roots.append(u)
        else:
            children[p].append(u)

    roots.sort(key=root_sort_key)

    if not roots and visible:
        children = {}
        roots = sorted(visible, key=root_sort_key)

    rows: list[Row] = []

    def dfs(u: str, base_prefix: str, is_last_child: bool, is_root: bool) -> None:
        task = tasks[u]
        ts = ts_display(task.command)
        if is_root:
            left = ts
        else:
            conn = "\u2514\u2500\u2500 " if is_last_child else "\u251c\u2500\u2500 "
            left = base_prefix + conn + ts
        rows.append(replace(pending[u], tree_ts=left))
        ch = children.get(u, [])
        for i, c in enumerate(ch):
            last = i == len(ch) - 1
            nb = "" if is_root else (base_prefix + ("    " if is_last_child else "\u2502   "))
            dfs(c, nb, last, False)

    for root in roots:
        dfs(root, "", False, True)

    return rows


def _parse_exec_jsonl(path: str) -> tuple[dict[str, MonitorTask], list[str]]:
    """Parse a JSONL exec file into MonitorTask entries."""
    from ghdag.io import exec_jsonl

    tasks: dict[str, MonitorTask] = {}
    file_order: list[str] = []
    try:
        text = exec_jsonl.read(Path(path))
    except FileNotFoundError:
        return tasks, file_order

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        uuid = data.get("uuid", "").strip()
        command = data.get("command", "").strip()
        if not uuid or not command:
            continue
        depends_raw = data.get("depends", [])
        depends = set(depends_raw) if isinstance(depends_raw, list) else set()
        retry = int(data.get("retry", 0))
        result_path = data.get("result_path") or ""
        # The default of `data.get(k, default)` only applies when the key is
        # missing. A JSON null (Python None) value passes through, so normalize
        # with `or ""`; otherwise the downstream `_WORKFLOW_KEY_RE.match(None)`
        # raises TypeError. exec.jsonl can contain `"idempotency_key": null`
        # because submit/audit/hooks type it as `str | None = None`.
        idempotency_key = data.get("idempotency_key") or ""
        engine = _normalize_exec_field(data.get("engine"))
        model = _normalize_exec_field(data.get("model"))
        if uuid not in tasks:
            file_order.append(uuid)
        tasks[uuid] = MonitorTask(
            uuid=uuid,
            command=command,
            depends=depends,
            retry=retry,
            result_path=result_path,
            idempotency_key=idempotency_key,
            engine=engine,
            model=model,
        )

    return tasks, file_order


def _detect_exec_path(repo_root: Path) -> Path:
    """Return the exec.jsonl path."""
    return repo_root / "jobs" / "exec.jsonl"


def _detect_exec_done_dir(repo_root: Path) -> Path:
    """Return the done-marker directory path."""
    return resolve_runtime_paths(repo_root / "jobs" / "exec.jsonl").done_dir


def build_rows(
    repo_root: Path,
    *,
    cmd_preview_len: int = 48,
    running_uuids_override: Optional[set[str]] = None,
    detect_running: bool = True,
) -> tuple[list[Row], dict[str, MonitorTask], list[str]]:
    exec_path = _detect_exec_path(repo_root)
    exec_done_dir = _detect_exec_done_dir(repo_root)
    tasks, file_order = _parse_exec_jsonl(str(exec_path))
    if not tasks:
        return [], tasks, file_order

    if running_uuids_override is not None:
        run_set = running_uuids_override
    elif detect_running:
        jobs_running_dir = resolve_runtime_paths(exec_path).running_dir
        if jobs_running_dir.is_dir():
            run_set = running_uuids_from_jobs_dir(jobs_running_dir, tasks.keys())
        else:
            run_set = running_uuids_from_ps(tasks.keys())
    else:
        run_set = set()
    pending: dict[str, Row] = {}
    for uuid, task in tasks.items():
        st = task_state(uuid, task.depends, exec_done_dir, run_set)
        pending[uuid] = Row(
            uuid=uuid,
            state=state_label(st),
            state_id=st,
            cmd_preview=cmd_preview(
                task.command, n=cmd_preview_len, repo_root=repo_root, idempotency_key=task.idempotency_key,
            ),
            tree_ts="",
            engine_model=_resolve_engine_model_display(
                task.command, task.engine, task.model,
            ),
            order_path=extract_order_path(task.command),
            result_path=_normalize_result_path(task.result_path or extract_result_path(task.command), repo_root),
        )

    rows = _rows_with_tree_layout(tasks, file_order, pending)
    return rows, tasks, file_order


def relayout_tree_for_visible_rows(
    rows: list[Row],
    tasks: dict[str, MonitorTask],
    file_order: list[str],
) -> list[Row]:
    if not rows:
        return rows
    pending = {r.uuid: r for r in rows}
    return _rows_with_tree_layout(tasks, file_order, pending)


def _recency_sort_key(
    row: Row,
    tasks: dict[str, MonitorTask],
    file_idx: dict[str, int],
) -> tuple:
    t = max_ts_in_command(tasks[row.uuid].command)
    fi = float(file_idx.get(row.uuid, -1.0))
    if t is None:
        return (0, 0.0, fi)
    return (1, t.timestamp(), fi)


def apply_default_monitor_filters(
    rows: list[Row],
    tasks: dict[str, MonitorTask],
    file_order: list[str],
    *,
    full: bool,
    max_visible: int,
) -> tuple[list[Row], str]:
    total = len(rows)
    if full:
        return rows, ""

    file_idx = {u: i for i, u in enumerate(file_order)}
    cap = max(1, int(max_visible))
    sorted_rows = sorted(
        rows,
        key=lambda r: _recency_sort_key(r, tasks, file_idx),
        reverse=True,
    )
    out = sorted_rows[:cap]
    hidden = total - len(out)
    note = f"{total} tasks total, showing newest {len(out)}" if hidden > 0 else ""
    return out, note


def filter_rows(
    rows: list[Row],
    uuid_prefix: Optional[str],
    states: Optional[set[str]],
) -> list[Row]:
    """Filter rows by uuid prefix and by state.

    *states* holds identifiers or :data:`STATE_ALIASES` names (case-insensitive)
    and is matched against ``Row.state_id``.
    """
    out = rows
    if uuid_prefix:
        p = uuid_prefix.lower()
        out = [r for r in out if r.uuid.lower().startswith(p)]
    if states:
        resolved = set()
        for s in states:
            resolved.add(STATE_ALIASES.get(s.lower(), s))
        out = [r for r in out if r.state_id in resolved]
    return out
