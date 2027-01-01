"""Quota gate for deferring DAG tasks while engine quota is paused."""

from __future__ import annotations

import copy
import enum
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal, NoReturn, cast

from ghdag.config.env import ghdag_quota_view
from ghdag.core.exceptions import ConfigError
from ghdag.core.models.metrics import QuotaWindow
from ghdag.core.timefmt import record_now, record_utc
from ghdag.io import audit_query as _audit_query
from ghdag.io.atomic import atomic_write_text, file_lock
from ghdag.io.audit import append_audit_record

logger = logging.getLogger(__name__)

QuotaStatus = Literal["available", "paused"]
AdmissionPhase = Literal["enqueue", "launch", "runtime"]
PauseKind = Literal["budget", "failure", "manual", "drain"]

# Top-level keys QuotaGate writes to the state file.
QUOTA_STATE_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "engines",
        "draining_engines",
        "running_tasks",
        "limits",
        "usage",
        "auth_strikes",
    }
)
_PAUSE_KIND_ORDER: tuple[PauseKind, ...] = ("budget", "failure", "manual", "drain")
_DEFAULT_REPORT_KIND: PauseKind = "failure"
_QUOTA_STATE_CORRUPT_HINT = (
    "check or remove the corrupt quota state file to start from an empty quota state"
)


def _quota_state_file_hint(state_path: Path) -> str:
    return (
        f"check or remove corrupt state file {state_path} "
        "to start from an empty quota state"
    )


def _raise_quota_invalid(message: str, *, hint: str | None = None) -> NoReturn:
    raise ConfigError(message, code="QUOTA_INVALID_INPUT", hint=hint)


@dataclass(frozen=True)
class PauseSource:
    kind: PauseKind
    reason: str
    until: datetime | None
    set_by: str
    observed_at: datetime
    available: bool = False


@dataclass(frozen=True)
class QuotaReportResult:
    engine: str
    status: QuotaStatus
    applied: bool
    stale_ignored: bool
    observed_at: datetime
    resume_at: datetime | None
    reason: str | None


class AdmissionStatus(enum.StrEnum):
    ALLOWED = "ALLOWED"
    DEFERRED = "DEFERRED"


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    status: AdmissionStatus
    reason: str | None
    resume_at: datetime | None
    cause: Literal["paused", "draining", "engine_limit"] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.status, AdmissionStatus):
            return
        try:
            converted = AdmissionStatus(self.status)
        except ValueError:
            raise ConfigError(
                f"AdmissionDecision: unknown status {self.status!r}",
                code="ADMISSION_STATUS_INVALID",
                hint="status must be one of: "
                + ", ".join(m.value for m in AdmissionStatus),
            ) from None
        object.__setattr__(self, "status", converted)


@dataclass(frozen=True)
class EngineQuotaState:
    status: QuotaStatus
    observed_at: datetime
    resume_at: datetime | None
    reason: str | None
    sources: tuple[PauseSource, ...] = ()
    override_until: datetime | None = None


@dataclass(frozen=True)
class EngineUsage:
    observed_at: datetime
    windows: tuple[QuotaWindow, ...]


@dataclass(frozen=True)
class QuotaSnapshot:
    engines: dict[str, EngineQuotaState]
    draining_engines: dict[str, "DrainState"]
    running_tasks: dict[str, "RunningTaskState"]
    limits: dict[str, int]
    usage: dict[str, EngineUsage] = field(default_factory=dict)


@dataclass(frozen=True)
class DrainState:
    started_at: datetime
    reason: str | None


@dataclass(frozen=True)
class RunningTaskState:
    engine: str
    started_at: datetime


class QuotaGate:
    """Store and evaluate engine-level quota availability."""

    def __init__(
        self,
        state_path: str | Path,
        audit_path: str | Path | None = None,
        pause_ttl_seconds: int | None = 3600,
        limits: Mapping[str, int] | None = None,
    ):
        if pause_ttl_seconds is not None and pause_ttl_seconds <= 0:
            _raise_quota_invalid(
                "pause_ttl_seconds must be positive when set",
                hint="set pause_ttl_seconds to a positive integer or omit it",
            )
        if limits is not None:
            for engine_name, limit in limits.items():
                if not isinstance(limit, int) or limit <= 0:
                    _raise_quota_invalid(
                        "limits values must be positive integers",
                        hint="set each engine limit to a positive integer",
                    )
                _require_non_empty(str(engine_name), "limits engine name")
        self._state_path = Path(state_path)
        self._lock_path = self._state_path.with_suffix(self._state_path.suffix + ".lock")
        self._audit_path = Path(audit_path) if audit_path else None
        self._pause_ttl_seconds = pause_ttl_seconds
        self._limits = dict(limits) if limits is not None else None

    def report(
        self,
        *,
        engine: str,
        status: QuotaStatus,
        observed_at: datetime,
        resume_at: datetime | None = None,
        reason: str | None = None,
        kind: PauseKind = _DEFAULT_REPORT_KIND,
        set_by: str = "ghdag",
    ) -> QuotaReportResult:
        engine_name = _require_non_empty(engine, "engine")
        observed = _require_aware(observed_at, "observed_at")
        if status not in {"available", "paused"}:
            _raise_quota_invalid(
                "status must be 'available' or 'paused'",
                hint="pass status='available' or status='paused'",
            )
        if kind not in _PAUSE_KIND_ORDER:
            _raise_quota_invalid(
                f"invalid pause kind: {kind}",
                hint=f"pass kind as one of: {', '.join(_PAUSE_KIND_ORDER)}",
            )
        if resume_at is not None:
            resume_at = _require_aware(resume_at, "resume_at")
        elif status == "paused" and self._pause_ttl_seconds is not None:
            resume_at = observed + timedelta(seconds=self._pause_ttl_seconds)

        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            existing = state["engines"].get(engine_name)
            sources = _sources_from_engine_payload(existing)
            active = _active_sources(sources, observed)

            same_kind = _source_for_kind(sources, kind)
            if same_kind is not None and observed < same_kind.observed_at:
                derived = _derive_from_sources(active, observed)
                return QuotaReportResult(
                    engine=engine_name,
                    status=status,
                    applied=False,
                    stale_ignored=True,
                    observed_at=observed,
                    resume_at=resume_at,
                    reason=reason,
                )

            if status == "paused":
                new_source = PauseSource(
                    kind=kind,
                    reason=reason or "",
                    until=resume_at,
                    set_by=set_by,
                    observed_at=observed,
                    available=False,
                )
                sources = _upsert_source(sources, new_source)
            elif kind == "manual":
                new_source = PauseSource(
                    kind="manual",
                    reason=reason or "",
                    until=resume_at,
                    set_by=set_by,
                    observed_at=observed,
                    available=True,
                )
                sources = _upsert_source(sources, new_source)
            else:
                sources = _remove_source_kind(sources, kind, available_only=False)

            active = _active_sources(sources, observed)
            derived = _derive_from_sources(active, observed)
            manual_override_kept_available = (
                status == "paused"
                and kind != "manual"
                and _effective_manual_override(active, observed) is not None
            )
            if sources:
                state["engines"][engine_name] = _engine_payload_from_sources(sources, derived)
            elif derived.status == "available":
                state["engines"][engine_name] = _engine_payload_from_sources([], derived)
            else:
                state["engines"].pop(engine_name, None)
            if kind == "drain":
                if status == "paused":
                    state["draining_engines"][engine_name] = {
                        "started_at": _iso(observed),
                        "reason": reason,
                    }
                else:
                    state["draining_engines"].pop(engine_name, None)
            self._write_state_unlocked(state)

        self._audit_state_changed(
            engine=engine_name,
            status=derived.status,
            observed_at=observed,
            resume_at=derived.resume_at,
            reason=derived.reason,
            stale_ignored=False,
        )
        return QuotaReportResult(
            engine=engine_name,
            status=status,
            # Preserve the legacy result contract: a pause hidden by an active
            # override is not effective yet, even though its source is retained.
            applied=not manual_override_kept_available,
            stale_ignored=False,
            observed_at=observed,
            resume_at=resume_at if status == "paused" or kind == "manual" else derived.resume_at,
            reason=reason,
        )

    def clear(
        self,
        *,
        engine: str,
        observed_at: datetime,
        kind: PauseKind | None = None,
        ttl_seconds: int | None = None,
    ) -> QuotaReportResult:
        engine_name = _require_non_empty(engine, "engine")
        observed = _require_aware(observed_at, "observed_at")
        if kind is not None and ttl_seconds is not None:
            _raise_quota_invalid(
                "kind and ttl_seconds cannot be specified together",
                hint="pass either kind or ttl_seconds, not both",
            )

        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            existing = state["engines"].get(engine_name)
            sources = _sources_from_engine_payload(existing)
            stale_reference: datetime | None = None
            if ttl_seconds is not None:
                manual_source = _source_for_kind(sources, "manual")
                stale_reference = manual_source.observed_at if manual_source is not None else None
            elif kind is not None:
                same_kind = _source_for_kind(sources, kind)
                stale_reference = same_kind.observed_at if same_kind is not None else None
            elif sources:
                stale_reference = max(source.observed_at for source in sources)
            if stale_reference is not None and observed < stale_reference:
                return QuotaReportResult(
                    engine=engine_name,
                    status="available",
                    applied=False,
                    stale_ignored=True,
                    observed_at=observed,
                    resume_at=None,
                    reason=None,
                )

            if ttl_seconds is not None:
                if ttl_seconds < 0:
                    _raise_quota_invalid(
                        "ttl_seconds must be >= 0",
                        hint="pass ttl_seconds as 0 or a positive number of seconds",
                    )
                override_until = observed + timedelta(seconds=ttl_seconds)
                manual = PauseSource(
                    kind="manual",
                    reason="",
                    until=override_until,
                    set_by="clear_ttl",
                    observed_at=observed,
                    available=True,
                )
                sources = _upsert_source(sources, manual)
            elif kind is None:
                sources = []
            else:
                sources = _remove_source_kind(sources, kind, available_only=False)

            active = _active_sources(sources, observed)
            derived = _derive_from_sources(active, observed)
            if sources:
                state["engines"][engine_name] = _engine_payload_from_sources(sources, derived)
            else:
                state["engines"].pop(engine_name, None)
            if ttl_seconds is None and (kind is None or kind == "drain"):
                state["draining_engines"].pop(engine_name, None)
            self._write_state_unlocked(state)

        self._audit_state_changed(
            engine=engine_name,
            status="available",
            observed_at=observed,
            resume_at=None,
            reason=None,
            stale_ignored=False,
        )
        return QuotaReportResult(
            engine=engine_name,
            status="available",
            applied=True,
            stale_ignored=False,
            observed_at=observed,
            resume_at=None,
            reason=None,
        )

    def drain(
        self,
        *,
        engine: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> None:
        engine_name = _require_non_empty(engine, "engine")
        current = _aware_now(now)
        changed = False

        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            sources = _sources_from_engine_payload(state["engines"].get(engine_name))
            drain_source = PauseSource(
                kind="drain",
                reason=reason or "",
                until=None,
                set_by="drain",
                observed_at=current,
                available=False,
            )
            sources = _upsert_source(sources, drain_source)
            active = _active_sources(sources, current)
            derived = _derive_from_sources(active, current)
            state["engines"][engine_name] = _engine_payload_from_sources(sources, derived)
            if engine_name not in state["draining_engines"]:
                state["draining_engines"][engine_name] = {
                    "started_at": _iso(current),
                    "reason": reason,
                }
                changed = True
            else:
                changed = True
            self._write_state_unlocked(state)

        if changed:
            self._audit_engine_drain_started(engine=engine_name, observed_at=current, reason=reason)

    def resume(
        self,
        *,
        engine: str,
        now: datetime | None = None,
    ) -> list[str]:
        engine_name = _require_non_empty(engine, "engine")
        current = _aware_now(now)
        drain_removed = False

        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            drain_removed = state["draining_engines"].pop(engine_name, None) is not None
            existing = state["engines"].get(engine_name)
            sources = _sources_from_engine_payload(existing)
            if _source_for_kind(sources, "drain") is not None:
                sources = _remove_source_kind(sources, "drain", available_only=False)
                drain_removed = True
            if sources:
                active = _active_sources(sources, current)
                derived = _derive_from_sources(active, current)
                state["engines"][engine_name] = _engine_payload_from_sources(sources, derived)
            elif existing is not None:
                state["engines"].pop(engine_name, None)
            if drain_removed or existing is not None:
                self._write_state_unlocked(state)

        if drain_removed:
            self._audit_engine_drain_resumed(engine=engine_name, observed_at=current)
        return []

    def admit(
        self,
        *,
        task_uuid: str,
        engine: str | None,
        phase: AdmissionPhase,
        now: datetime | None = None,
        reason: str | None = None,
    ) -> AdmissionDecision:
        _require_non_empty(task_uuid, "task_uuid")
        if phase not in {"enqueue", "launch", "runtime"}:
            _raise_quota_invalid(
                "phase must be enqueue/launch/runtime",
                hint="pass phase='enqueue', 'launch' or 'runtime'",
            )
        if engine is None:
            return AdmissionDecision(True, AdmissionStatus.ALLOWED, None, None)

        engine_name = _require_non_empty(engine, "engine")
        current = _aware_now(now)

        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            decision = self._evaluate_admission_unlocked(
                state=state,
                engine=engine_name,
                now=current,
                fallback_reason=reason,
                task_uuid=task_uuid,
            )
            if decision.allowed:
                return AdmissionDecision(True, AdmissionStatus.ALLOWED, None, None)

        return decision

    def begin_run(
        self,
        *,
        task_uuid: str,
        engine: str | None,
        now: datetime | None = None,
    ) -> AdmissionDecision:
        _require_non_empty(task_uuid, "task_uuid")
        if engine is None:
            return AdmissionDecision(True, AdmissionStatus.ALLOWED, None, None)

        engine_name = _require_non_empty(engine, "engine")
        current = _aware_now(now)
        changed = False

        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            decision = self._evaluate_admission_unlocked(
                state=state,
                engine=engine_name,
                now=current,
                fallback_reason=None,
                task_uuid=task_uuid,
                check_engine_limits=True,
            )
            if decision.allowed:
                previous_running = state["running_tasks"].get(task_uuid)
                running_payload: dict[str, Any] = {
                    "engine": engine_name,
                    "started_at": _iso(current),
                }
                limits_changed = False
                if self._limits is not None and state.get("limits") != self._limits:
                    state["limits"] = dict(self._limits)
                    limits_changed = True
                changed = previous_running != running_payload
                state["running_tasks"][task_uuid] = running_payload
                if changed or limits_changed:
                    self._write_state_unlocked(state)

        if changed and decision.allowed:
            self._audit_task_running_started(
                task_uuid=task_uuid,
                engine=engine_name,
                observed_at=current,
            )
        return decision

    def finish_run(self, *, task_uuid: str) -> bool:
        task_id = _require_non_empty(task_uuid, "task_uuid")
        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            running = state["running_tasks"].pop(task_id, None)
            if running is None:
                return False
            self._write_state_unlocked(state)

        engine = str(running.get("engine", "unknown"))
        self._audit_task_running_finished(
            task_uuid=task_id,
            engine=engine,
            observed_at=datetime.now(timezone.utc),
        )
        return True

    def refresh(self, *, now: datetime | None = None) -> None:
        """Expire engine pause sources and reconcile drain metadata."""
        current = _aware_now(now)
        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            state_changed = False
            for engine_name, payload in list(state["engines"].items()):
                sources = _sources_from_engine_payload(payload)
                pruned = _active_sources(sources, current)
                if len(pruned) != len(sources):
                    state_changed = True
                had_drain_source = _source_for_kind(sources, "drain") is not None
                active_drain = _source_for_kind(pruned, "drain")
                if active_drain is not None:
                    drain_payload = {
                        "started_at": _iso(active_drain.observed_at),
                        "reason": active_drain.reason or None,
                    }
                    if state["draining_engines"].get(engine_name) != drain_payload:
                        state["draining_engines"][engine_name] = drain_payload
                        state_changed = True
                elif had_drain_source:
                    if state["draining_engines"].pop(engine_name, None) is not None:
                        state_changed = True
                derived = _derive_from_sources(pruned, current)
                if pruned:
                    state["engines"][engine_name] = _engine_payload_from_sources(pruned, derived)
                elif payload is not None:
                    state["engines"][engine_name] = _engine_payload_from_sources([], derived)
                    state_changed = True
                else:
                    state["engines"].pop(engine_name, None)
                    state_changed = True

            if state_changed:
                self._write_state_unlocked(state)

    def read_state(self) -> dict:
        """Return the raw state dict under a shared lock.

        A missing state file yields the default state (no file is created).
        Invalid JSON or an unknown schema raises ``ValueError``.
        """
        if not self._state_path.exists():
            return self._load_state_unlocked()
        with self._lock(exclusive=False):
            return self._load_state_unlocked()

    def modify(self, fn: Callable[[dict], dict | None]) -> dict:
        """Read-modify-write the raw state dict under an exclusive lock.

        ``fn`` receives the current state and may mutate it in place (return
        ``None``) or return a new dict. The resulting dict is written and
        returned. If ``fn`` raises, nothing is written and the exception
        propagates.
        """
        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            new = fn(state)
            result = state if new is None else new
            self._write_state_unlocked(result)
            return result

    def increment_auth_strike(self, *, engine: str, observed_at: datetime) -> int:
        engine_name = _require_non_empty(engine, "engine")
        _require_aware(observed_at, "observed_at")
        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            strikes = state.setdefault("auth_strikes", {})
            if not isinstance(strikes, dict):
                strikes = {}
                state["auth_strikes"] = strikes
            current = int(strikes.get(engine_name, 0)) + 1
            strikes[engine_name] = current
            self._write_state_unlocked(state)
            return current

    def reset_auth_strike(self, *, engine: str) -> None:
        engine_name = _require_non_empty(engine, "engine")
        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            strikes = state.get("auth_strikes")
            if isinstance(strikes, dict) and engine_name in strikes:
                del strikes[engine_name]
                self._write_state_unlocked(state)

    def observe(
        self,
        *,
        engine: str,
        windows: Sequence[QuotaWindow],
        observed_at: datetime,
    ) -> None:
        if not windows:
            return
        engine_name = _require_non_empty(engine, "engine")
        observed = _require_aware(observed_at, "observed_at")
        with self._lock(exclusive=True):
            state = self._load_state_unlocked()
            usage = state.setdefault("usage", {})
            if not isinstance(usage, dict):
                usage = {}
                state["usage"] = usage
            usage[engine_name] = {
                "observed_at": _iso(observed),
                "windows": [
                    {
                        "window_minutes": window.window_minutes,
                        "used_percent": window.used_percent,
                        "resets_at": _iso(window.resets_at),
                    }
                    for window in windows
                ],
            }
            self._write_state_unlocked(state)

    def snapshot(self, *, now: datetime | None = None) -> QuotaSnapshot:
        current = _aware_now(now)
        if not self._state_path.exists():
            return QuotaSnapshot(
                engines={},
                draining_engines={},
                running_tasks={},
                limits={},
                usage={},
            )
        with self._lock(exclusive=False):
            state = self._load_state_unlocked()
        engines: dict[str, EngineQuotaState] = {}
        for name, payload in state["engines"].items():
            eng = _to_engine_state(payload, now=current)
            if eng is None:
                continue
            engines[name] = eng
        draining_engines: dict[str, DrainState] = {}
        for engine_name, payload in state["draining_engines"].items():
            engine_payload = state["engines"].get(engine_name)
            stored_sources = _sources_from_engine_payload(engine_payload)
            has_stored_drain = _source_for_kind(stored_sources, "drain") is not None
            active_engine = engines.get(engine_name)
            has_active_drain = active_engine is not None and any(
                source.kind == "drain" for source in active_engine.sources
            )
            if has_stored_drain and not has_active_drain:
                continue
            drain_state = _to_drain_state(payload)
            if drain_state is not None:
                draining_engines[engine_name] = drain_state
        for name, eng in engines.items():
            if any(s.kind == "drain" for s in eng.sources) and name not in draining_engines:
                drain_src = next(s for s in eng.sources if s.kind == "drain")
                draining_engines[name] = DrainState(
                    started_at=drain_src.observed_at,
                    reason=drain_src.reason or None,
                )
        running_tasks = {
            task_uuid: _to_running_state(payload)
            for task_uuid, payload in state["running_tasks"].items()
        }
        limits: dict[str, int] = {}
        limits_raw = state.get("limits")
        if isinstance(limits_raw, dict):
            for name, value in limits_raw.items():
                if isinstance(value, int):
                    limits[str(name)] = value
        usage: dict[str, EngineUsage] = {}
        usage_raw = state.get("usage")
        if isinstance(usage_raw, dict):
            for name, payload in usage_raw.items():
                parsed = _to_engine_usage(payload)
                if parsed is not None:
                    usage[str(name)] = parsed
        return QuotaSnapshot(
            engines=engines,
            draining_engines=draining_engines,
            running_tasks=running_tasks,
            limits=limits,
            usage=usage,
        )

    def _load_state_unlocked(self) -> dict:
        """Private: use read_state() / modify()."""
        if not self._state_path.exists():
            return {
                "schema_version": 1,
                "engines": {},
                "draining_engines": {},
                "running_tasks": {},
            }
        try:
            payload = cast(dict[str, Any], json.loads(self._state_path.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            self._audit_state_error(f"invalid_json: {exc}")
            _raise_quota_invalid(
                "quota state file is corrupted",
                hint=_quota_state_file_hint(self._state_path),
            )
        if payload.get("schema_version") != 1:
            self._audit_state_error("unknown_schema_version")
            _raise_quota_invalid(
                "unsupported quota state schema version",
                hint=_quota_state_file_hint(self._state_path),
            )
        payload.setdefault("engines", {})
        payload.setdefault("draining_engines", {})
        payload.setdefault("running_tasks", {})
        payload.pop("deferred_tasks", None)
        return payload

    def _evaluate_admission_unlocked(
        self,
        *,
        state: dict,
        engine: str,
        now: datetime,
        fallback_reason: str | None,
        task_uuid: str = "",
        check_engine_limits: bool = False,
    ) -> AdmissionDecision:
        stored_sources = _sources_from_engine_payload(state["engines"].get(engine))
        has_source_backed_drain = _source_for_kind(stored_sources, "drain") is not None
        active_sources = _active_sources(stored_sources, now)
        drain_blocks = has_source_backed_drain and any(
            src.kind == "drain" and not src.available for src in active_sources
        )
        if drain_blocks and _effective_manual_override(active_sources, now) is None:
            drain_state = _to_drain_state(state["draining_engines"].get(engine))
            deferred_reason = (
                fallback_reason
                or (drain_state.reason if drain_state is not None else None)
                or "engine draining"
            )
            return AdmissionDecision(
                allowed=False,
                status=AdmissionStatus.DEFERRED,
                reason=deferred_reason,
                resume_at=None,
                cause="draining",
            )
        engine_state = _to_engine_state(state["engines"].get(engine), now=now)
        if engine_state is not None and _is_paused(engine_state, now):
            deferred_reason = fallback_reason or engine_state.reason or "quota paused"
            return AdmissionDecision(
                allowed=False,
                status=AdmissionStatus.DEFERRED,
                reason=deferred_reason,
                resume_at=engine_state.resume_at,
                cause="paused",
            )
        drain_state = _to_drain_state(state["draining_engines"].get(engine))
        if drain_state is not None and not has_source_backed_drain:
            deferred_reason = fallback_reason or drain_state.reason or "engine draining"
            return AdmissionDecision(
                allowed=False,
                status=AdmissionStatus.DEFERRED,
                reason=deferred_reason,
                resume_at=None,
                cause="draining",
            )
        if check_engine_limits and self._limits is not None and engine in self._limits:
            if self._count_running_for_engine(state, engine, task_uuid) >= self._limits[engine]:
                return AdmissionDecision(
                    allowed=False,
                    status=AdmissionStatus.DEFERRED,
                    reason="engine_limit",
                    resume_at=None,
                    cause="engine_limit",
                )
        return AdmissionDecision(True, AdmissionStatus.ALLOWED, None, None)

    def _count_running_for_engine(self, state: dict, engine: str, exclude_uuid: str) -> int:
        count = 0
        for task_id, payload in state["running_tasks"].items():
            if task_id == exclude_uuid:
                continue
            running_engine = payload.get("engine")
            if running_engine != engine:
                continue
            if running_engine in ("", None):
                continue
            count += 1
        return count

    def _write_state_unlocked(self, state: dict) -> None:
        """Private: use read_state() / modify()."""
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        state = dict(state)
        state.pop("deferred_tasks", None)
        atomic_write_text(
            self._state_path,
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        )

    def _lock(self, *, exclusive: bool):
        """Private: use read_state() / modify()."""
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        return file_lock(self._lock_path, exclusive=exclusive)

    def _audit_state_changed(
        self,
        *,
        engine: str,
        status: QuotaStatus,
        observed_at: datetime,
        resume_at: datetime | None,
        reason: str | None,
        stale_ignored: bool,
    ) -> None:
        self._append_audit(
            {
                "schema_version": 1,
                "event_type": "quota_state_changed",
                "engine": engine,
                "status": status,
                "observed_at": _iso(observed_at),
                "resume_at": _iso(resume_at),
                "reason": reason,
                "stale_ignored": stale_ignored,
                "correlation_id": f"quota:{engine}",
            }
        )

    def _audit_engine_drain_started(
        self,
        *,
        engine: str,
        observed_at: datetime,
        reason: str | None,
    ) -> None:
        self._append_audit(
            {
                "schema_version": 1,
                "event_type": "engine_drain_started",
                "engine": engine,
                "reason": reason,
                "observed_at": _iso(observed_at),
                "correlation_id": f"quota:{engine}",
            }
        )

    def _audit_engine_drain_resumed(
        self,
        *,
        engine: str,
        observed_at: datetime,
    ) -> None:
        self._append_audit(
            {
                "schema_version": 1,
                "event_type": "engine_drain_resumed",
                "engine": engine,
                "observed_at": _iso(observed_at),
                "correlation_id": f"quota:{engine}",
            }
        )

    def _audit_task_running_started(
        self,
        *,
        task_uuid: str,
        engine: str,
        observed_at: datetime,
    ) -> None:
        self._append_audit(
            {
                "schema_version": 1,
                "event_type": "task_running_started",
                "uuid": task_uuid,
                "engine": engine,
                "observed_at": _iso(observed_at),
                "correlation_id": task_uuid,
            }
        )

    def _audit_task_running_finished(
        self,
        *,
        task_uuid: str,
        engine: str,
        observed_at: datetime,
    ) -> None:
        self._append_audit(
            {
                "schema_version": 1,
                "event_type": "task_running_finished",
                "uuid": task_uuid,
                "engine": engine,
                "observed_at": _iso(observed_at),
                "correlation_id": task_uuid,
            }
        )

    def _audit_state_error(self, reason: str) -> None:
        self._append_audit(
            {
                "schema_version": 1,
                "event_type": "quota_state_error",
                "reason": reason,
                "correlation_id": "quota:state",
            }
        )

    def _append_audit(self, record: dict) -> None:
        if self._audit_path is None:
            return
        try:
            append_audit_record(self._audit_path, {
                **record,
                "timestamp": record_now(),
            })
        except OSError:
            return


def _require_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        _raise_quota_invalid(
            f"{field_name} must not be empty", hint=f"pass a non-empty {field_name}"
        )
    return stripped


def _require_aware(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        _raise_quota_invalid(
            f"{field_name} must be timezone-aware",
            hint=(
                f"pass {field_name} as a timezone-aware datetime, "
                "e.g. datetime.now(timezone.utc)"
            ),
        )
    return value.astimezone(timezone.utc)


def _aware_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return _require_aware(now, "now")


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return record_utc(value)


def _parse_dt(raw: str, field_name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        _raise_quota_invalid(
            f"invalid datetime in {field_name}",
            hint=_QUOTA_STATE_CORRUPT_HINT,
        )
    return _require_aware(parsed, field_name)


def _to_engine_state(payload: dict | None, *, now: datetime | None = None) -> EngineQuotaState | None:
    if payload is None:
        return None
    current = _aware_now(now)
    sources = _sources_from_engine_payload(payload)
    active = _active_sources(sources, current)
    return _derive_from_sources(active, current)


def _source_for_kind(sources: list[PauseSource], kind: PauseKind) -> PauseSource | None:
    for src in sources:
        if src.kind == kind:
            return src
    return None


def _upsert_source(sources: list[PauseSource], new_source: PauseSource) -> list[PauseSource]:
    updated: list[PauseSource] = []
    replaced = False
    for src in sources:
        if src.kind == new_source.kind:
            if not replaced:
                updated.append(new_source)
                replaced = True
        else:
            updated.append(src)
    if not replaced:
        updated.append(new_source)
    return updated


def _remove_source_kind(
    sources: list[PauseSource],
    kind: PauseKind,
    *,
    available_only: bool,
) -> list[PauseSource]:
    return [
        src
        for src in sources
        if src.kind != kind or (available_only and not src.available)
    ]


def _active_sources(sources: list[PauseSource], now: datetime) -> list[PauseSource]:
    active: list[PauseSource] = []
    for src in sources:
        if src.until is not None and src.until <= now:
            continue
        active.append(src)
    return active


def _manual_override_active(sources: list[PauseSource], now: datetime) -> PauseSource | None:
    for src in sources:
        if src.kind == "manual" and src.available:
            if src.until is None or src.until > now:
                return src
    return None


def _effective_manual_override(sources: list[PauseSource], now: datetime) -> PauseSource | None:
    manual = _manual_override_active(sources, now)
    if manual is None:
        return None
    if _failure_beating_manual_override(sources, manual) is not None:
        return None
    return manual


def _failure_beating_manual_override(
    sources: list[PauseSource],
    manual: PauseSource,
) -> PauseSource | None:
    for src in sources:
        if src.kind != "failure" or src.available:
            continue
        if src.observed_at > manual.observed_at:
            return src
    return None


def _sources_from_engine_payload(payload: dict | None) -> list[PauseSource]:
    if payload is None:
        return []
    raw_sources = payload.get("sources")
    if isinstance(raw_sources, list) and raw_sources:
        parsed: list[PauseSource] = []
        for item in raw_sources:
            if isinstance(item, dict):
                parsed.append(_parse_pause_source(item))
        return parsed
    return []


def _parse_pause_source(raw: dict) -> PauseSource:
    kind = raw.get("kind")
    if kind not in _PAUSE_KIND_ORDER:
        _raise_quota_invalid(
            "invalid pause source kind in quota state",
            hint=_QUOTA_STATE_CORRUPT_HINT,
        )
    observed = _parse_dt(str(raw.get("observed_at")), "observed_at")
    until_raw = raw.get("until")
    until = (
        _parse_dt(until_raw, "until")
        if isinstance(until_raw, str) and until_raw
        else None
    )
    reason = raw.get("reason")
    reason_str = str(reason) if reason is not None else ""
    set_by = str(raw.get("set_by", "ghdag"))
    available = bool(raw.get("available", False))
    if available and kind != "manual":
        _raise_quota_invalid(
            "available pause source requires kind=manual",
            hint=_QUOTA_STATE_CORRUPT_HINT,
        )
    return PauseSource(
        kind=kind,
        reason=reason_str,
        until=until,
        set_by=set_by,
        observed_at=observed,
        available=available,
    )


def _derive_from_sources(active: list[PauseSource], now: datetime) -> EngineQuotaState:
    if not active:
        return EngineQuotaState(
            status="available",
            observed_at=now,
            resume_at=None,
            reason=None,
            sources=(),
            override_until=None,
        )

    manual = _effective_manual_override(active, now)
    if manual is not None:
        override_until = manual.until
        observed_at = max(s.observed_at for s in active)
        return EngineQuotaState(
            status="available",
            observed_at=observed_at,
            resume_at=override_until,
            reason=manual.reason or None,
            sources=tuple(_ordered_sources(active)),
            override_until=override_until,
        )

    raw_manual = _manual_override_active(active, now)
    if raw_manual is not None:
        beating = _failure_beating_manual_override(active, raw_manual)
        if beating is not None:
            reason = None if not beating.reason else f"failure: {beating.reason}"
            return EngineQuotaState(
                status="paused",
                observed_at=beating.observed_at,
                resume_at=beating.until,
                reason=reason,
                sources=tuple(_ordered_sources(active)),
                override_until=None,
            )

    unavailable = [s for s in active if not s.available]
    if unavailable:
        observed_at = max(s.observed_at for s in unavailable)
        any_indefinite = any(s.until is None for s in unavailable)
        if any_indefinite:
            resume_at = None
        else:
            resume_at = max(s.until for s in unavailable if s.until is not None)
        if len(unavailable) == 1 and not unavailable[0].reason:
            reason = None
        else:
            reason = "; ".join(f"{s.kind}: {s.reason}" for s in _ordered_sources(unavailable))
        return EngineQuotaState(
            status="paused",
            observed_at=observed_at,
            resume_at=resume_at,
            reason=reason,
            sources=tuple(_ordered_sources(active)),
            override_until=None,
        )

    return EngineQuotaState(
        status="available",
        observed_at=max(s.observed_at for s in active),
        resume_at=None,
        reason=None,
        sources=tuple(_ordered_sources(active)),
        override_until=None,
    )


def _ordered_sources(sources: list[PauseSource]) -> list[PauseSource]:
    order = {kind: idx for idx, kind in enumerate(_PAUSE_KIND_ORDER)}
    return sorted(sources, key=lambda s: order.get(s.kind, len(_PAUSE_KIND_ORDER)))


def _engine_payload_from_sources(
    sources: list[PauseSource],
    derived: EngineQuotaState,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": derived.status,
        "observed_at": _iso(derived.observed_at),
        "resume_at": _iso(derived.resume_at),
        "reason": derived.reason,
        "override_until": _iso(derived.override_until),
        "sources": [
            {
                "kind": s.kind,
                "reason": s.reason,
                "until": _iso(s.until),
                "set_by": s.set_by,
                "observed_at": _iso(s.observed_at),
                "available": s.available,
            }
            for s in _ordered_sources(sources)
        ],
    }
    return payload


def _to_drain_state(payload: dict | None) -> DrainState | None:
    if payload is None:
        return None
    started_at = _parse_dt(str(payload.get("started_at")), "started_at")
    reason = payload.get("reason")
    if reason is not None and not isinstance(reason, str):
        reason = str(reason)
    return DrainState(started_at=started_at, reason=reason)


def _to_running_state(payload: dict | None) -> RunningTaskState:
    if payload is None:
        _raise_quota_invalid(
            "running task payload must not be null",
            hint=_QUOTA_STATE_CORRUPT_HINT,
        )
    engine_raw = payload.get("engine")
    engine = str(engine_raw) if engine_raw is not None else ""
    started_at = _parse_dt(str(payload.get("started_at")), "started_at")
    return RunningTaskState(engine=engine, started_at=started_at)


def _to_quota_window(payload: object) -> QuotaWindow | None:
    if not isinstance(payload, dict):
        return None
    minutes = payload.get("window_minutes")
    used = payload.get("used_percent")
    resets_raw = payload.get("resets_at")
    if not isinstance(minutes, int) or minutes <= 0:
        return None
    if not isinstance(used, (int, float)):
        return None
    if not isinstance(resets_raw, str) or not resets_raw:
        return None
    try:
        resets_at = _parse_dt(resets_raw, "resets_at")
    except ValueError:
        return None
    return QuotaWindow(
        window_minutes=minutes,
        used_percent=float(used),
        resets_at=resets_at,
    )


def _to_engine_usage(payload: object) -> EngineUsage | None:
    if not isinstance(payload, dict):
        return None
    observed_raw = payload.get("observed_at")
    if not isinstance(observed_raw, str) or not observed_raw:
        return None
    try:
        observed_at = _parse_dt(observed_raw, "observed_at")
    except ValueError:
        return None
    windows_raw = payload.get("windows")
    if not isinstance(windows_raw, list):
        return None
    windows: list[QuotaWindow] = []
    for item in windows_raw:
        parsed = _to_quota_window(item)
        if parsed is not None:
            windows.append(parsed)
    return EngineUsage(observed_at=observed_at, windows=tuple(windows))


def _is_paused(state: EngineQuotaState, now: datetime) -> bool:
    if state.status != "paused":
        return False
    if state.resume_at is None:
        return True
    return now < state.resume_at


def _parse_optional_dt(raw: object, _field_name: str) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


_VIEW_SUFFIX = ".quota-view.json"
_REPORTS_SUFFIX = ".quota-reports.jsonl"


def task_quota(state_path: str | Path) -> QuotaGate:
    """Open quota state for the current task context (controller or node view)."""
    view_env = ghdag_quota_view()
    if not view_env:
        return QuotaGate(state_path)
    view_path = Path(view_env)
    if not view_path.is_file():
        _raise_quota_invalid(
            "quota view file is missing",
            hint="ensure the controller pushed a quota view before the task runs",
        )
    return TaskQuotaViewGate(state_path, view_path=view_path)


def build_task_view(
    gate: QuotaGate,
    *,
    node: str,
    unavailable_engines: Sequence[str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a node-local quota view dict from controller state."""
    current = _aware_now(now)
    state = gate.read_state()
    unavailable = tuple(unavailable_engines)
    unavailable_set = set(unavailable)

    view_engines: dict[str, Any] = {}
    for name, payload in (state.get("engines") or {}).items():
        if name not in unavailable_set and isinstance(payload, dict):
            view_engines[name] = copy.deepcopy(payload)

    view_draining: dict[str, Any] = {}
    for name, payload in (state.get("draining_engines") or {}).items():
        if name not in unavailable_set and isinstance(payload, dict):
            view_draining[name] = copy.deepcopy(payload)

    for engine_name in unavailable:
        reason = f"unavailable on {node}"
        drain_source = PauseSource(
            kind="drain",
            reason=reason,
            until=None,
            set_by="node",
            observed_at=current,
            available=False,
        )
        derived = _derive_from_sources([drain_source], current)
        view_engines[engine_name] = _engine_payload_from_sources([drain_source], derived)
        view_draining[engine_name] = {
            "started_at": _iso(current),
            "reason": reason,
        }

    auth_strikes = state.get("auth_strikes")
    if not isinstance(auth_strikes, dict):
        auth_strikes = {}

    return {
        "schema_version": 1,
        "engines": view_engines,
        "draining_engines": view_draining,
        "running_tasks": {},
        "auth_strikes": copy.deepcopy(auth_strikes),
    }


def apply_task_reports(
    gate: QuotaGate,
    lines: Sequence[str],
    *,
    task_uuid: str,
    audit_path: str | Path | None = None,
) -> None:
    """Apply quota report lines collected from a finished node task."""
    audit = Path(audit_path) if audit_path else None
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            _audit_quota_report_skipped(
                audit, task_uuid=task_uuid, line=stripped, reason="invalid_json",
            )
            continue
        if not isinstance(payload, dict):
            _audit_quota_report_skipped(
                audit, task_uuid=task_uuid, line=stripped, reason="not_object",
            )
            continue
        op = payload.get("op")
        try:
            if op == "report":
                _apply_report_op(gate, payload)
            elif op == "observe":
                _apply_observe_op(gate, payload)
            elif op == "increment_auth_strike":
                _apply_increment_auth_strike_op(gate, payload)
            elif op == "reset_auth_strike":
                _apply_reset_auth_strike_op(gate, payload)
            else:
                _audit_quota_report_skipped(
                    audit,
                    task_uuid=task_uuid,
                    line=stripped,
                    reason=f"unknown_op:{op!r}",
                )
        except (ValueError, TypeError, KeyError) as exc:
            _audit_quota_report_skipped(
                audit,
                task_uuid=task_uuid,
                line=stripped,
                reason=str(exc),
            )


class TaskQuotaViewGate(QuotaGate):
    """Quota gate backed by a controller-pushed view on a node."""

    def __init__(self, state_path: str | Path, *, view_path: Path) -> None:
        super().__init__(view_path)
        self._controller_state_path = Path(state_path)
        self._reports_path = view_path.with_name(
            view_path.name.replace(_VIEW_SUFFIX, _REPORTS_SUFFIX),
        )

    def clear(self, **kwargs):  # type: ignore[override]
        _raise_controller_only("clear")

    def drain(self, **kwargs) -> None:  # type: ignore[override]
        _raise_controller_only("drain")

    def resume(self, **kwargs):  # type: ignore[override]
        _raise_controller_only("resume")

    def modify(self, fn):  # type: ignore[override]
        _raise_controller_only("modify")

    def report(self, **kwargs):  # type: ignore[override]
        result = super().report(**kwargs)
        self._append_report({"op": "report", **kwargs})
        return result

    def observe(self, **kwargs) -> None:  # type: ignore[override]
        super().observe(**kwargs)
        windows = kwargs.get("windows") or ()
        self._append_report(
            {
                "op": "observe",
                "engine": kwargs["engine"],
                "observed_at": kwargs["observed_at"],
                "windows": [
                    {
                        "window_minutes": w.window_minutes,
                        "used_percent": w.used_percent,
                        "resets_at": _iso(w.resets_at),
                    }
                    for w in windows
                ],
            },
        )

    def increment_auth_strike(self, **kwargs) -> int:  # type: ignore[override]
        count = super().increment_auth_strike(**kwargs)
        self._append_report({"op": "increment_auth_strike", **kwargs})
        return count

    def reset_auth_strike(self, **kwargs) -> None:  # type: ignore[override]
        super().reset_auth_strike(**kwargs)
        self._append_report({"op": "reset_auth_strike", "engine": kwargs["engine"]})

    def _append_report(self, payload: dict[str, Any]) -> None:
        encoded = _encode_report_line(payload)
        self._reports_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._reports_path, "a", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.write("\n")


def _raise_controller_only(operation: str) -> NoReturn:
    _raise_quota_invalid(
        f"quota operation {operation!r} is not allowed on a task quota view",
        hint="run quota control commands on the controller",
    )


@dataclass(frozen=True)
class QuotaReportLine:
    op: str
    engine: str | None
    observed_at: datetime | None
    fields: dict[str, Any]


def read_quota_reports(path: str | Path) -> list[QuotaReportLine]:
    """Return parsed quota report JSONL lines in file order.

    Unreadable lines (not JSON, not an object, or ``op`` not a string) are
    skipped; a file with skipped lines logs one warning with the path, the
    count, the first reason and a hint, and the same damage in the same file is
    warned about only once per process. An unfinished last line (no trailing
    newline) is logged at debug only.
    """
    reports_path = Path(path)
    if not reports_path.is_file():
        return []

    results: list[QuotaReportLine] = []
    tally = _audit_query._UnreadableLines(reports_path)
    with open(reports_path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                tally.skip(lineno, "not JSON", line)
                continue
            if not isinstance(payload, dict):
                tally.skip(lineno, "not an object", line)
                continue
            op = payload.get("op")
            if not isinstance(op, str):
                tally.skip(lineno, "op is not a string", line)
                continue
            engine_raw = payload.get("engine")
            engine = engine_raw if isinstance(engine_raw, str) else None
            observed_at = _parse_optional_dt(payload.get("observed_at"), "observed_at")
            results.append(
                QuotaReportLine(
                    op=op,
                    engine=engine,
                    observed_at=observed_at,
                    fields=payload,
                ),
            )
    _audit_query._report_unreadable(tally, logger)
    return results


def _encode_report_line(payload: dict[str, Any]) -> str:
    serializable: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, datetime):
            serializable[key] = _iso(value)
        else:
            serializable[key] = value
    return json.dumps(serializable, ensure_ascii=False, sort_keys=True)


def _apply_report_op(gate: QuotaGate, payload: dict[str, Any]) -> None:
    engine = payload["engine"]
    status = payload["status"]
    observed_at = _parse_dt(str(payload["observed_at"]), "observed_at")
    resume_raw = payload.get("resume_at")
    resume_at = (
        _parse_dt(resume_raw, "resume_at")
        if isinstance(resume_raw, str) and resume_raw
        else None
    )
    gate.report(
        engine=str(engine),
        status=status,
        observed_at=observed_at,
        resume_at=resume_at,
        reason=payload.get("reason"),
        kind=payload.get("kind", _DEFAULT_REPORT_KIND),
        set_by=str(payload.get("set_by", "ghdag")),
    )


def _apply_observe_op(gate: QuotaGate, payload: dict[str, Any]) -> None:

    engine = str(payload["engine"])
    observed_at = _parse_dt(str(payload["observed_at"]), "observed_at")
    windows_raw = payload.get("windows")
    if not isinstance(windows_raw, list):
        _raise_quota_invalid(
            "windows must be a list",
            hint="the observe report needs 'windows' as a list of quota window objects",
        )
    windows: list[QuotaWindow] = []
    for item in windows_raw:
        parsed = _to_quota_window(item)
        if parsed is not None:
            windows.append(parsed)
    gate.observe(engine=engine, windows=windows, observed_at=observed_at)


def _apply_increment_auth_strike_op(gate: QuotaGate, payload: dict[str, Any]) -> None:
    engine = str(payload["engine"])
    observed_at = _parse_dt(str(payload["observed_at"]), "observed_at")
    gate.increment_auth_strike(engine=engine, observed_at=observed_at)


def _apply_reset_auth_strike_op(gate: QuotaGate, payload: dict[str, Any]) -> None:
    gate.reset_auth_strike(engine=str(payload["engine"]))


def _audit_quota_report_skipped(
    audit_path: Path | None,
    *,
    task_uuid: str,
    line: str,
    reason: str,
) -> None:
    if audit_path is None:
        return
    try:
        append_audit_record(
            audit_path,
            {
                "schema_version": 1,
                "event_type": "quota_report_skipped",
                "uuid": task_uuid,
                "line": line[:200],
                "reason": reason,
                "correlation_id": task_uuid,
                "timestamp": record_now(),
            },
        )
    except OSError:
        return


__all__ = [
    "AdmissionDecision",
    "AdmissionStatus",
    "EngineQuotaState",
    "EngineUsage",
    "QuotaGate",
    "QuotaReportLine",
    "QuotaSnapshot",
    "read_quota_reports",
    "task_quota",
    "apply_task_reports",
    "build_task_view",
]

