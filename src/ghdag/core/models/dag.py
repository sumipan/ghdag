"""Data definitions for the DAG execution engine."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from ghdag.config.env import resolve_runtime_paths
from ghdag.core.exceptions import ConfigError


@dataclass(frozen=True)
class NumberLimit:
    kind: type[int] | type[float]
    minimum: int | float
    optional: bool  # None is accepted

    def describe(self) -> str:
        if self.kind is int:
            text = f"an integer >= {self.minimum}"
        else:
            text = f"a finite number >= {self.minimum}"
        return f"{text} or None" if self.optional else text


DAG_CONFIG_LIMITS: Mapping[str, NumberLimit] = MappingProxyType({
    "max_concurrency": NumberLimit(int, 1, optional=True),
    "poll_interval": NumberLimit(float, 0.01, optional=False),
    "task_timeout": NumberLimit(float, 0.01, optional=True),
    "launch_stagger": NumberLimit(float, 0, optional=False),
    "kill_grace": NumberLimit(float, 0, optional=False),
    "max_consecutive_failures": NumberLimit(int, 0, optional=False),
    "failure_window_sec": NumberLimit(float, 0, optional=False),
})


def check_dag_config_number(name: str, value: object) -> None:
    """Raise ConfigError(code="DAG_CONFIG_INVALID") when value breaks DAG_CONFIG_LIMITS[name]."""
    limit = DAG_CONFIG_LIMITS[name]
    if value is None:
        ok = limit.optional
    elif isinstance(value, bool):
        ok = False
    elif limit.kind is int:
        ok = isinstance(value, int) and value >= limit.minimum
    else:
        ok = (
            isinstance(value, (int, float))
            and math.isfinite(value)
            and value >= limit.minimum
        )
    if not ok:
        raise ConfigError(
            f"DagConfig.{name}={value!r} is invalid: expected {limit.describe()}",
            code="DAG_CONFIG_INVALID",
            hint=f"pass {name} as {limit.describe()}",
        )


@dataclass
class Task:
    uuid: str
    command: str
    depends: list[str] = field(default_factory=list)
    retry: int = 0
    annotations: dict[str, str] = field(default_factory=dict)
    result_path: str | None = None
    idempotency_key: str | None = None
    engine: str | None = None
    model: str | None = None
    result_finalize: str | None = None  # "preserve_nonempty" | "stdout_only"
    cwd: str | None = None


@dataclass
class DagConfig:
    exec_jsonl_path: str | Path
    # ``None`` resolves via ``resolve_runtime_paths`` in ``__post_init__``; readers always
    # see a ``Path``, so the annotation omits ``None`` to keep call sites narrow.
    exec_done_dir: str | Path = None  # type: ignore[assignment]
    poll_interval: float = 1.0
    launch_stagger: float = 0.5
    max_retry: int = 1
    lock_file: str | Path | None = None
    timezone: str | None = None
    cwd: str | Path | None = None
    task_timeout: float | None = None
    kill_grace: float = 10.0
    max_concurrency: int | None = None
    serialize_mutating: bool = False
    max_consecutive_failures: int = 5
    failure_window_sec: float = 60.0
    quota_state_path: str | Path | None = None
    quota_audit_path: str | Path | None = None
    audit_path: Path | None = None
    quota_pause_ttl_seconds: int | None = 3600
    engine_limits: dict[str, int] = field(default_factory=dict)
    max_repair_turns: int = 1
    nodes_path: str | Path | None = None

    def __post_init__(self) -> None:
        for name in DAG_CONFIG_LIMITS:
            check_dag_config_number(name, getattr(self, name))
        paths = resolve_runtime_paths(self.exec_jsonl_path)
        queue_dir = paths.queue_dir
        if self.exec_done_dir is None:
            self.exec_done_dir = paths.done_dir
        else:
            self.exec_done_dir = Path(self.exec_done_dir)
        if self.lock_file is None:
            self.lock_file = queue_dir / ".ghdag.lock"
        else:
            self.lock_file = Path(self.lock_file)
        if self.quota_state_path is None:
            self.quota_state_path = paths.quota_state_path
        else:
            self.quota_state_path = Path(self.quota_state_path)
        if self.quota_audit_path is None:
            self.quota_audit_path = paths.audit_path
        else:
            self.quota_audit_path = Path(self.quota_audit_path)
        if self.audit_path is None:
            self.audit_path = paths.audit_path
        else:
            self.audit_path = Path(self.audit_path)
