"""pipeline/task_queue.py — TaskQueue: order files, exec.jsonl, and idempotency in one place."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import string
import tempfile
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ghdag.core.exceptions import ConfigError, EnginePausedError
from ghdag.io import exec_jsonl
from ghdag.io.audit import AuditContext, file_ts
from ghdag.pipeline.llm_pipeline import redo_range, validate_depends
from ghdag.pipeline.order import OrderBuilder, _check_missing_vars
from ghdag.quota import QuotaGate

if TYPE_CHECKING:
    from ghdag.core.capabilities import Permission
    from ghdag.core.models.workflow import StepConfig


def _expand_step_annotation(
    raw: str | None, context: dict[str, Any], key: str
) -> str | None:
    """Expand a step annotation template; return None when unset or blank."""
    if raw is None:
        return None
    tmpl = string.Template(raw)
    _check_missing_vars(tmpl, context, key)
    return tmpl.substitute(context).strip() or None


def _paused_step(gate: QuotaGate, step: StepConfig) -> EnginePausedError | None:
    if step.route is not None and len(step.route) >= 2:
        candidates = [engine for engine, _model in step.route]
    else:
        candidates = [step.engine]
    step_id = step.id if step.id else step.template
    decisions = [
        gate.admit(task_uuid="skip-if-paused-check", engine=engine, phase="enqueue")
        for engine in candidates
    ]
    if not all(
        not decision.allowed and decision.cause == "paused" for decision in decisions
    ):
        return None
    reason = decisions[0].reason
    resume_candidates = [
        decision.resume_at for decision in decisions if decision.resume_at is not None
    ]
    resume_at = min(resume_candidates) if resume_candidates else None
    return EnginePausedError(
        f"Engine quota paused for step {step_id!r}",
        step_id=step_id,
        engines=tuple(candidates),
        reason=reason,
        resume_at=resume_at,
    )


def _validate_step_cwd(steps: list[StepConfig], queue_dir: str) -> None:
    for step in steps:
        if not step.cwd:
            continue
        if not os.path.isabs(step.cwd):
            raise ConfigError(
                f"Step cwd must be an absolute path, got {step.cwd!r}",
                code="STEP_CWD_INVALID",
            )
        if not os.path.isabs(queue_dir):
            raise ConfigError(
                "queue_dir must be an absolute path when a step sets cwd "
                f"(got queue_dir={queue_dir!r})",
                code="STEP_CWD_INVALID",
            )


class TaskQueue:
    """Handles order/result files, exec.jsonl enqueue, and pipeline bookkeeping."""

    def __init__(
        self,
        state_dir: str | Path,
        exec_jsonl_path: str | Path,
        *,
        queue_dir: str = "queue",
        order_builder: OrderBuilder | None = None,
        order_builders: dict[str, OrderBuilder] | None = None,
        timezone: str | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._exec_jsonl_path = Path(exec_jsonl_path)
        self._queue_dir = queue_dir
        self._order_builder = order_builder
        self._order_builders: dict[str, OrderBuilder] = dict(order_builders or {})
        self._timezone = timezone
        self._quota_gate = QuotaGate(
            self._exec_jsonl_path.parent / "quota-gate.json",
            audit_path=self._exec_jsonl_path.parent / "audit.jsonl",
        )

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def exec_jsonl_path(self) -> Path:
        return self._exec_jsonl_path

    @property
    def _generations_path(self) -> Path:
        return self._state_dir / "generations.json"

    @classmethod
    def from_repo_root(
        cls,
        repo_root: str | Path,
        *,
        queue_dir: str = "queue",
        order_builder: OrderBuilder | None = None,
        order_builders: dict[str, OrderBuilder] | None = None,
        timezone: str | None = None,
    ) -> TaskQueue:
        """Create TaskQueue with standard paths under the repository root."""
        root = Path(repo_root)
        return cls(
            state_dir=root / ".pipeline-state",
            exec_jsonl_path=root / "jobs" / "exec.jsonl",
            queue_dir=queue_dir,
            order_builder=order_builder,
            order_builders=order_builders,
            timezone=timezone,
        )

    def set_order_builders(self, mapping: Mapping[str, OrderBuilder]) -> None:
        """Replace the per-workflow order builder map (default builder unchanged)."""
        self._order_builders = dict(mapping)

    def order_builder_for(self, workflow_name: str | None) -> OrderBuilder:
        """Resolve OrderBuilder for workflow_name; raise ConfigError if none configured."""
        if workflow_name and workflow_name in self._order_builders:
            return self._order_builders[workflow_name]
        if self._order_builder is not None:
            return self._order_builder
        raise ConfigError(
            "No order builder configured",
            code="ORDER_BUILDER_MISSING",
            hint="pass order_builder or order_builders",
        )

    def check_idempotency(self, key: str) -> bool:
        return exec_jsonl.check_idempotency(self._exec_jsonl_path, key)

    def get_generation(
        self,
        workflow_name: str,
        handler_name: str,
        issue_number: int,
    ) -> int:
        return exec_jsonl.get_generation(
            self._state_dir, workflow_name, handler_name, issue_number,
        )

    def increment_generation(
        self,
        workflow_name: str,
        handler_name: str,
        issue_number: int,
    ) -> int:
        key = exec_jsonl.handler_generation_key(workflow_name, handler_name, issue_number)
        self._state_dir.mkdir(parents=True, exist_ok=True)
        with open(self._generations_path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                raw = f.read()
                data: dict[str, int] = json.loads(raw) if raw.strip() else {}
                current = int(data.get(key, 0)) if isinstance(data.get(key, 0), int) else 0
                new_value = current + 1
                data[key] = new_value
                fd, tmp = tempfile.mkstemp(dir=str(self._state_dir), suffix=".tmp")
                try:
                    with os.fdopen(fd, "w") as tf:
                        json.dump(data, tf, ensure_ascii=False, indent=2)
                        tf.write("\n")
                    os.replace(tmp, str(self._generations_path))
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise
                return new_value
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def find_records_by_idempotency_key(self, key: str) -> list[dict]:
        return exec_jsonl.find_records_by_idempotency_key(self._exec_jsonl_path, key)

    def remove_idempotency_matching(self, workflow_name: str, issue_number: int) -> int:
        def should_remove(rec: dict) -> bool:
            key = rec.get("idempotency_key")
            if not isinstance(key, str):
                return False
            parsed = exec_jsonl.parse_idempotency_key(key)
            if parsed is None:
                return False
            wf, _handler, issue, _gen = parsed
            return wf == workflow_name and issue == issue_number

        return exec_jsonl.remove_by_predicate(self._exec_jsonl_path, should_remove)

    def remove_idempotency_for_handler(
        self,
        workflow_name: str,
        handler_name: str,
        issue_number: int,
    ) -> int:
        def should_remove(rec: dict) -> bool:
            key = rec.get("idempotency_key")
            if not isinstance(key, str):
                return False
            parsed = exec_jsonl.parse_idempotency_key(key)
            if parsed is None:
                return False
            wf, handler, issue, _gen = parsed
            return (
                wf == workflow_name
                and handler == handler_name
                and issue == issue_number
            )

        return exec_jsonl.remove_by_predicate(self._exec_jsonl_path, should_remove)

    def enqueue_records(
        self,
        records: list[dict],
        audit_context: AuditContext | None = None,
    ) -> None:
        exec_jsonl.append(
            self._exec_jsonl_path,
            records,
            audit_context or AuditContext(),
            audit_path=self._exec_jsonl_path.parent / "audit.jsonl",
            quota_gate=self._quota_gate,
        )

    def write_order(
        self,
        ts: str,
        order_uuid: str,
        content: str,
        queue_dir: str,
        engine: str = "claude",
        order_footer_fn: Callable[[str, str, str], str] | None = None,
    ) -> str:
        if not engine:
            raise ConfigError(
                "engine must not be empty",
                code="TASK_QUEUE_INPUT_INVALID",
                hint="pass a non-empty engine name to write_order, e.g. engine='claude'",
            )
        if order_footer_fn is not None:
            content = content + order_footer_fn(ts, order_uuid, engine)
        filename = f"{ts}-{engine}-order-{order_uuid}.md"
        path = os.path.join(queue_dir, filename)
        with open(path, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                f.truncate()
                f.write(content)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return filename

    def enqueue(
        self,
        steps: list[StepConfig],
        base_context: dict[str, str],
        *,
        idempotency_key: str | None = None,
        audit_context: AuditContext,
        metadata: dict[str, str] | None = None,
        order_builder: OrderBuilder | None = None,
    ) -> list[str]:
        validate_depends(steps)
        _validate_step_cwd(steps, self._queue_dir)
        for step in steps:
            if not step.skip_if_paused:
                continue
            paused = _paused_step(self._quota_gate, step)
            if paused is not None:
                raise paused

        ts = file_ts(self._timezone)
        if order_builder is None:
            order_builder = self.order_builder_for(base_context.get("workflow_name"))
        step_uuid_map: dict[str, str] = {}
        step_engine_map: dict[str, str] = {}

        return self._enqueue_jsonl(
            steps,
            base_context,
            idempotency_key,
            ts,
            order_builder,
            step_uuid_map,
            step_engine_map,
            audit_context,
            metadata=metadata,
        )

    def _enqueue_jsonl(
        self,
        steps: list[StepConfig],
        base_context: dict[str, str],
        idempotency_key: str | None,
        ts: str,
        order_builder: OrderBuilder,
        step_uuid_map: dict[str, str],
        step_engine_map: dict[str, str],
        audit_context: AuditContext,
        *,
        metadata: dict[str, str] | None = None,
    ) -> list[str]:
        records: list[dict] = []

        step_uuid_list: list[str] = []
        for step in steps:
            step_uuid = str(uuid.uuid4())
            engine = step.engine
            step_id = step.id if step.id else step_uuid
            step_uuid_map[step_id] = step_uuid
            step_engine_map[step_id] = engine
            step_uuid_list.append(step_uuid)

        for step_index, (step, step_uuid) in enumerate(
            zip(steps, step_uuid_list, strict=True)
        ):
            engine = step.engine
            step_id = step.id if step.id else step_uuid

            result_filename = f"{ts}-{engine}-result-{step_uuid}.md"
            context = dict(base_context)
            context.update({
                "ts": ts,
                "order_uuid": step_uuid,
                "result_uuid": step_uuid,
                "result_filename": result_filename,
            })
            for dep_id in step.depends:
                dep_uuid = step_uuid_map[dep_id]
                dep_engine = step_engine_map[dep_id]
                dep_result_filename = f"{ts}-{dep_engine}-result-{dep_uuid}.md"
                context[f"{dep_id}_result_filename"] = dep_result_filename

                dep_result_path = os.path.join(self._queue_dir, dep_result_filename)
                if os.path.isfile(dep_result_path):
                    with open(dep_result_path, encoding="utf-8") as f:
                        context[f"{dep_id}_result_content"] = f.read()
                else:
                    context[f"{dep_id}_result_content"] = ""

            resolved_annotations = {
                "node_label": _expand_step_annotation(step.node_label, context, "node_label"),
                "node_group": _expand_step_annotation(step.node_group, context, "node_group"),
            }

            order_content = order_builder.build_order(step.template, context)
            order_filename = self.write_order(
                ts, step_uuid, order_content, self._queue_dir, engine=engine,
            )
            depends_uuids = [step_uuid_map[d] for d in step.depends]

            def _record(candidate_engine: str, candidate_model: str | None) -> dict[str, Any]:
                return self._build_exec_record(
                    step_uuid=step_uuid,
                    depends=depends_uuids,
                    order_filename=order_filename,
                    result_filename=result_filename,
                    permission=step.permission,
                    engine=candidate_engine,
                    model=candidate_model,
                )

            if step.route and len(step.route) >= 2:
                route_payload: list[dict[str, object]] = []
                for cand_engine, cand_model in step.route:
                    cand_record = _record(cand_engine, cand_model)
                    route_payload.append(
                        {
                            "engine": cand_record["engine"],
                            "model": cand_record["model"],
                            "command": cand_record["command"],
                        }
                    )
                record = _record(engine, step.model)
                record.setdefault("annotations", {})["route"] = route_payload
            else:
                record = _record(engine, step.model)
            record.setdefault("annotations", {})["step_name"] = step_id
            for key, value in resolved_annotations.items():
                if value is not None:
                    record.setdefault("annotations", {})[key] = value
            if step.resume_from_task:
                record.setdefault("annotations", {})["resume_from_uuid"] = (
                    step.resume_from_task
                )
            elif step.resume_from:
                record.setdefault("annotations", {})["resume_from_uuid"] = step_uuid_map[
                    step.resume_from
                ]
            if step.resume_required:
                record.setdefault("annotations", {})["resume_required"] = "true"
            if step.env_passthrough:
                record.setdefault("annotations", {})["env_passthrough"] = step.env_passthrough
            if step.exclusive:
                record.setdefault("annotations", {})["_exclusive"] = "true"
            if step.redo is not None:
                record.setdefault("annotations", {})["redo"] = {
                    "max": step.redo.max,
                    "range": [
                        step_uuid_list[i] for i in redo_range(steps, step_index)
                    ],
                }
            if metadata:
                record.setdefault("annotations", {}).update(metadata)
            if idempotency_key:
                record["idempotency_key"] = idempotency_key
            if step.cwd:
                record["cwd"] = step.cwd
            records.append(record)

        self.enqueue_records(records, audit_context=audit_context)
        return [json.dumps(r, ensure_ascii=False) for r in records]

    def _build_exec_record(
        self,
        *,
        step_uuid: str,
        depends: list[str],
        order_filename: str,
        result_filename: str,
        engine: str,
        model: str | None,
        permission: str | Permission | None = None,
    ) -> dict:
        from ghdag.core.capabilities import PERMISSIONS, Permission
        from ghdag.core.command import render_exec_command
        from ghdag.core.engine_spec import ENGINE_SPECS

        preset_keys = sorted(PERMISSIONS.keys())
        safe_default_env: str | None = None
        safe_default_applied = False
        if isinstance(permission, Permission):
            perm = permission
        elif isinstance(permission, str):
            if permission not in PERMISSIONS:
                raise ConfigError(
                    f"Unknown permission preset: {permission!r}. Available: {preset_keys}",
                    code="STEP_PERMISSION_UNKNOWN",
                    hint=f"available presets: {preset_keys}",
                )
            perm = PERMISSIONS[permission]
        elif permission is None:
            safe_default_env = "text_only"
            perm = PERMISSIONS["text_only"]
            safe_default_applied = True
        else:
            raise ConfigError(
                f"Unknown permission preset: {permission!r}. "
                f"Available: {preset_keys} (or a Permission value)",
                code="STEP_PERMISSION_UNKNOWN",
                hint=f"available presets: {preset_keys}",
            )

        if engine not in ENGINE_SPECS:
            from ghdag.llm.engines import EngineModelError

            available = sorted(ENGINE_SPECS.keys())
            raise EngineModelError(
                f"Unknown engine: {engine!r}. Available: {available}",
                code="ENGINE_UNKNOWN",
                hint=f"available engines: {available}",
            )
        spec = ENGINE_SPECS[engine]
        annotations: dict[str, object] = {}
        if permission is None and safe_default_applied:
            annotations["safe_default_applied"] = True
            annotations["safe_default_preset"] = safe_default_env

        return {
            "uuid": step_uuid,
            "engine": spec.name,
            "model": model if spec.model_flag else None,
            "command": render_exec_command(
                spec,
                order_path=f"{self._queue_dir}/{order_filename}",
                model=model,
                permission=perm,
            ),
            "depends": depends,
            "result_path": f"{self._queue_dir}/{result_filename}",
            "retry": 0,
            "annotations": annotations,
        }
