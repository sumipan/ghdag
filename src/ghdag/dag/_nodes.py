"""Remote execution node definitions loaded from YAML."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import GhdagError

__all__ = [
    "NODES_FILE_KEYS",
    "NODE_KEYS",
    "NodeSpec",
    "NodesFile",
    "load_nodes",
    "pick_node",
]

_FILE_HINT = (
    "nodes file must be a readable YAML mapping with a 'nodes' list "
    "(unique node names and at most one 'local: true'); see 'Execution nodes' in the README"
)
_ENTRY_HINT = (
    "each entry under 'nodes' must be a mapping with a non-empty 'name', a 'labels' "
    "mapping of label to non-negative integer limit (at least one >= 1), 'ssh' and "
    "'workdir' unless 'local: true', and optional 'max_parallel' (int >= 1), "
    "'spill'/'local' (bool), 'unavailable_engines' (known engines, not local), "
    "and 'session: gui' (not local)"
)

NODES_FILE_KEYS: frozenset[str] = frozenset({"nodes"})
NODE_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "labels",
        "ssh",
        "workdir",
        "max_parallel",
        "local",
        "spill",
        "unavailable_engines",
        "session",
    }
)


@dataclass(frozen=True)
class NodeSpec:
    name: str
    labels: tuple[str, ...]
    ssh: str
    workdir: str
    label_limits: tuple[tuple[str, int], ...]
    max_parallel: int = 1
    local: bool = False
    spill: bool = False
    unavailable_engines: tuple[str, ...] = ()
    session: Literal["gui"] | None = None


def load_nodes(path: str | Path) -> list[NodeSpec]:
    """Load node definitions from a YAML file in file order."""
    p = Path(path)
    if not p.is_file():
        raise GhdagError(
            f"nodes file not found or not readable: {p}",
            code="NODES_FILE_INVALID",
            hint=_FILE_HINT,
        )
    try:
        raw = p.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise GhdagError(
            f"nodes file {p} is not valid UTF-8: {exc}",
            code="NODES_FILE_INVALID",
            hint=f"save {p} as UTF-8",
        ) from exc
    except OSError as exc:
        raise GhdagError(
            f"nodes file not found or not readable: {p}: {exc}",
            code="NODES_FILE_INVALID",
            hint=_FILE_HINT,
        ) from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise GhdagError(
            f"invalid YAML in nodes file {p}: {exc}",
            code="NODES_FILE_INVALID",
            hint=_FILE_HINT,
        ) from exc
    if not isinstance(data, dict):
        raise GhdagError(
            f"nodes file {p}: top-level mapping with 'nodes' key required",
            code="NODES_FILE_INVALID",
            hint=_FILE_HINT,
        )
    unknown_top = sorted(str(k) for k in data if k not in NODES_FILE_KEYS)
    if unknown_top:
        raise GhdagError(
            f"nodes file {p}: unknown key(s): {', '.join(unknown_top)}",
            code="NODES_FILE_UNKNOWN_KEY",
            hint="allowed top-level keys: " + ", ".join(sorted(NODES_FILE_KEYS)),
        )
    entries = data.get("nodes")
    if not isinstance(entries, list):
        raise GhdagError(
            f"nodes file {p}: 'nodes' must be a list",
            code="NODES_FILE_INVALID",
            hint=_FILE_HINT,
        )
    unknown_entry_keys: list[str] = []
    for idx, item in enumerate(entries):
        if isinstance(item, dict):
            unknown_entry_keys.extend(
                f"nodes[{idx}].{key}"
                for key in sorted(str(k) for k in item if k not in NODE_KEYS)
            )
    if unknown_entry_keys:
        raise GhdagError(
            f"nodes file {p}: unknown key(s): {', '.join(unknown_entry_keys)}",
            code="NODES_FILE_UNKNOWN_KEY",
            hint="allowed keys for each entry under 'nodes': " + ", ".join(sorted(NODE_KEYS)),
        )
    specs: list[NodeSpec] = []
    seen_names: set[str] = set()
    local_nodes = 0
    for idx, item in enumerate(entries):
        prefix = f"nodes file {p}: nodes[{idx}]"
        if not isinstance(item, dict):
            raise GhdagError(
                f"{prefix}: must be a mapping",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        try:
            spec = _parse_node_entry(item, prefix)
        except GhdagError:
            raise
        except Exception as exc:
            raise GhdagError(
                f"{prefix}: {exc}", code="NODES_FILE_INVALID", hint=_ENTRY_HINT
            ) from exc
        if spec.name in seen_names:
            raise GhdagError(
                f"nodes file {p}: duplicate node name {spec.name!r}",
                code="NODES_FILE_INVALID",
                hint=_FILE_HINT,
            )
        seen_names.add(spec.name)
        if spec.local:
            local_nodes += 1
        specs.append(spec)
    if local_nodes > 1:
        raise GhdagError(
            f"nodes file {p}: at most one node may have 'local: true'",
            code="NODES_FILE_INVALID",
            hint=_FILE_HINT,
        )
    return specs


def _parse_optional_bool(
    item: dict[object, object],
    key: str,
    prefix: str,
    *,
    default: bool = False,
) -> bool:
    raw = item.get(key, default)
    if not isinstance(raw, bool):
        raise GhdagError(
            f"{prefix}: '{key}' must be a boolean",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    return raw


def _parse_node_entry(item: dict[object, object], prefix: str) -> NodeSpec:
    name = item.get("name")
    if not isinstance(name, str) or not name:
        raise GhdagError(
            f"{prefix}: 'name' must be a non-empty string",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    local = _parse_optional_bool(item, "local", prefix)
    spill = _parse_optional_bool(item, "spill", prefix)
    labels, label_limits, default_max_parallel = _parse_labels(item.get("labels"), prefix)
    if local:
        if "ssh" in item or "workdir" in item:
            raise GhdagError(
                f"{prefix}: 'local: true' cannot be combined with 'ssh' or 'workdir'",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        ssh = ""
        workdir = ""
    else:
        ssh_raw = item.get("ssh")
        if not isinstance(ssh_raw, str) or not ssh_raw:
            raise GhdagError(
                f"{prefix}: 'ssh' must be a non-empty string",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        ssh = ssh_raw
        workdir_raw = item.get("workdir")
        if not isinstance(workdir_raw, str) or not workdir_raw:
            raise GhdagError(
                f"{prefix}: 'workdir' must be a non-empty string",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        workdir = workdir_raw
    if "max_parallel" in item:
        max_parallel = item["max_parallel"]
    else:
        max_parallel = default_max_parallel
    if isinstance(max_parallel, bool) or not isinstance(max_parallel, int):
        raise GhdagError(
            f"{prefix}: 'max_parallel' must be a positive integer",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    if max_parallel < 1:
        raise GhdagError(
            f"{prefix}: 'max_parallel' must be at least 1 (got {max_parallel})",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    unavailable_engines = _parse_unavailable_engines(item, prefix, local=local)
    session = _parse_session(item, prefix, local=local)
    return NodeSpec(
        name=name,
        labels=labels,
        ssh=ssh,
        workdir=workdir,
        max_parallel=max_parallel,
        label_limits=label_limits,
        local=local,
        spill=spill,
        unavailable_engines=unavailable_engines,
        session=session,
    )


def _parse_session(
    item: dict[object, object],
    prefix: str,
    *,
    local: bool,
) -> Literal["gui"] | None:
    if "session" not in item:
        return None
    raw = item.get("session")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise GhdagError(
            f"{prefix}: 'session' must be a string",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    if raw != "gui":
        raise GhdagError(
            f"{prefix}: 'session' must be 'gui' if set",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    if local:
        raise GhdagError(
            f"{prefix}: 'session' cannot be set on a local node",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    return "gui"


def _parse_unavailable_engines(
    item: dict[object, object],
    prefix: str,
    *,
    local: bool,
) -> tuple[str, ...]:
    if "unavailable_engines" not in item:
        return ()
    raw = item.get("unavailable_engines")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise GhdagError(
            f"{prefix}: 'unavailable_engines' must be a list of engine names",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    if local and raw:
        raise GhdagError(
            f"{prefix}: 'unavailable_engines' cannot be set on a local node",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    names: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry:
            raise GhdagError(
                f"{prefix}: 'unavailable_engines' entries must be non-empty strings",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        if entry not in ENGINE_SPECS:
            raise GhdagError(
                f"{prefix}: unknown engine {entry!r} in unavailable_engines",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        names.append(entry)
    return tuple(names)


def _parse_labels(
    raw_labels: object,
    prefix: str,
) -> tuple[tuple[str, ...], tuple[tuple[str, int], ...], int]:
    if not isinstance(raw_labels, dict):
        raise GhdagError(
            f"{prefix}: 'labels' must map each label to a task limit: "
            "write 'labels: {a: 1}', not 'labels: [a]'",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    limits: list[tuple[str, int]] = []
    active: list[str] = []
    total = 0
    for key, value in raw_labels.items():
        if not isinstance(key, str) or not key:
            raise GhdagError(
                f"{prefix}: 'labels' keys must be non-empty strings",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        if isinstance(value, bool) or not isinstance(value, int):
            raise GhdagError(
                f"{prefix}: 'labels' value for {key!r} must be a non-negative integer",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        if value < 0:
            raise GhdagError(
                f"{prefix}: 'labels' value for {key!r} must be non-negative",
                code="NODES_FILE_INVALID",
                hint=_ENTRY_HINT,
            )
        limits.append((key, value))
        total += value
        if value >= 1:
            active.append(key)
    if not active:
        raise GhdagError(
            f"{prefix}: 'labels' mapping must have at least one label with limit >= 1",
            code="NODES_FILE_INVALID",
            hint=_ENTRY_HINT,
        )
    return tuple(active), tuple(limits), total


class NodesFile:
    """Mutable view of a nodes YAML file with mtime-based reload."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.nodes: list[NodeSpec] = load_nodes(self.path)
        self._stamp: tuple[int, int] | None = None
        self._last_reload_error: str | None = None
        self._record_stamp()

    def _record_stamp(self) -> None:
        try:
            st = self.path.stat()
            self._stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._stamp = None

    def refresh(self) -> bool:
        """Reload when the file changed; return True if nodes were updated."""
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return False
        if stamp == self._stamp:
            return False
        self._stamp = stamp
        try:
            new_nodes = load_nodes(self.path)
        except GhdagError as exc:
            msg = exc.message
            if self._last_reload_error == msg:
                return False
            self._last_reload_error = msg
            raise
        self.nodes[:] = new_nodes
        self._last_reload_error = None
        return True


def add_counts(
    base: dict[str, dict[str, int]],
    extra: Mapping[str, Mapping[str, int]],
) -> dict[str, dict[str, int]]:
    """Return base with per-label counts from extra merged in."""
    merged = {name: dict(labels) for name, labels in base.items()}
    for node_name, labels in extra.items():
        node_counts = merged.setdefault(node_name, {})
        for label_name, occupied in labels.items():
            node_counts[label_name] = node_counts.get(label_name, 0) + occupied
    return merged


def pick_node(
    nodes: Sequence[NodeSpec],
    label: str,
    busy: Mapping[str, Mapping[str, int]],
) -> NodeSpec | Literal["wait", "missing"]:
    """Pick the least-loaded matching node with capacity, or wait / missing."""
    matching = [n for n in nodes if label in n.labels]
    if not matching:
        return "missing"
    limits_by_node = {n.name: dict(n.label_limits) for n in matching}
    order = {n.name: index for index, n in enumerate(nodes)}
    candidates: list[NodeSpec] = []
    for node in matching:
        node_busy = busy.get(node.name, {})
        total = sum(node_busy.values())
        label_busy = node_busy.get(label, 0)
        label_cap = limits_by_node[node.name].get(label, 0)
        if label_busy >= label_cap:
            continue
        if total >= node.max_parallel:
            continue
        candidates.append(node)
    if not candidates:
        return "wait"

    def sort_key(node: NodeSpec) -> tuple[bool, float, int]:
        label_cap = limits_by_node[node.name].get(label, 0)
        label_busy = busy.get(node.name, {}).get(label, 0)
        ratio = label_busy / label_cap if label_cap else float("inf")
        return (node.spill, ratio, order[node.name])

    return min(candidates, key=sort_key)
