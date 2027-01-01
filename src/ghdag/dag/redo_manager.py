"""RedoManager — run a check step's redo range again after a ``rejected`` reply.

A check step carries ``annotations.redo = {"max": int, "range": [uuid, ...]}``
in its exec.jsonl record. When it replies ``rejected`` while below ``max`` (and
every range step still has an exec.jsonl line), the runner does not write its
done marker. Instead it rewinds:

1. writes the state file ``<jobs>/redo/<check uuid>.json`` with
   ``rewinding: true`` (attempt numbers and the archive names planned),
2. moves each range step's result to ``<result>.prev-<ts>`` (kept, not deleted),
3. removes the done markers of the range steps (and the check step), and the
   exec.jsonl lines and done markers of their fan-out children,
4. resets the redo count of check steps nested inside the range,
5. writes the state file again with ``rewinding: false`` and records
   ``task_redo`` in the audit log.

Every step is idempotent, so a runner that stops mid-rewind finishes it on the
next start (:meth:`RedoManager.recover`).

The range steps then run again from the first one. Each of them gets
``GHDAG_REDO_ATTEMPT`` / ``GHDAG_REDO_REASON_PATH`` /
``GHDAG_REDO_PREVIOUS_RESULT`` (see :meth:`RedoManager.launch_info`); a step that
reads its instruction from stdin gets ``<instruction>-redo<N>.md`` instead.
Each rewind marks its range steps ``launch_pending: true``; the first launch
after it takes the inputs and clears the mark, so a later launch without a new
rewind (a resumed DAG, a recovered step) runs as a plain launch.

Separately, ``GHDAG_REDO_MAX`` (the ``max`` of the check step's ``redo``
definition, the number of reruns allowed) is set on every launch of a check step
that has a valid ``redo`` definition, the first run included (see
:func:`redo_max_env`).

Attempt numbers and state files belong to :mod:`ghdag.io.redo_state`.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ghdag.core.engine_spec import ENGINE_SPECS, InputMode
from ghdag.core.vocabulary import FANOUT_SEPARATOR
from ghdag.io import exec_jsonl, redo_state
from ghdag.io.audit import write_task_redo_audit

from ._util import _runner_state_dir
from .models import DagConfig, Task
from .recover import prev_result_path, prev_timestamp

logger = logging.getLogger(__name__)

ENV_ATTEMPT = "GHDAG_REDO_ATTEMPT"
ENV_REASON_PATH = "GHDAG_REDO_REASON_PATH"
ENV_PREVIOUS_RESULT = "GHDAG_REDO_PREVIOUS_RESULT"
ENV_MAX = "GHDAG_REDO_MAX"
ENV_PREFIX = "GHDAG_REDO_"

_STDIN_REDIR_RE = re.compile(r"(?<!<)<\s+(\S+)")
_REDO_SUFFIX_RE = re.compile(r"-redo\d+$")


@dataclass(frozen=True)
class RedoLaunch:
    """What a range step receives when it runs again."""

    attempt: int
    reason_path: str | None
    previous_result: str | None

    def env(self) -> dict[str, str]:
        out = {ENV_ATTEMPT: str(self.attempt)}
        if self.reason_path:
            out[ENV_REASON_PATH] = self.reason_path
        if self.previous_result:
            out[ENV_PREVIOUS_RESULT] = self.previous_result
        return out


def redo_spec(annotations: Mapping) -> tuple[int, list[str]] | None:
    """Return ``(max, range)`` of ``annotations.redo`` or None when absent/invalid."""
    redo = annotations.get("redo") if isinstance(annotations, Mapping) else None
    if not isinstance(redo, Mapping):
        return None
    max_redo = redo.get("max")
    if not isinstance(max_redo, int) or isinstance(max_redo, bool) or max_redo < 1:
        return None
    uuids = redo_state.range_uuids({"annotations": dict(annotations)})
    return max_redo, uuids


def redo_max_env(annotations: Mapping) -> dict[str, str]:
    """Return ``{GHDAG_REDO_MAX: "<max>"}`` for a valid ``redo`` definition, else ``{}``."""
    spec = redo_spec(annotations)
    if spec is None:
        return {}
    return {ENV_MAX: str(spec[0])}


def strip_redo_env(env: dict[str, str]) -> dict[str, str]:
    """Drop inherited ``GHDAG_REDO_*`` so no inherited value reaches a task."""
    for key in [k for k in env if k.startswith(ENV_PREFIX)]:
        del env[key]
    return env


class RedoManager:
    """Decide, perform and resume redo rewinds; tell launches what to pass."""

    def __init__(self, config: DagConfig, audit_path: Path) -> None:
        self._config = config
        self._audit_path = audit_path
        self._rewound = False

    # --- paths -------------------------------------------------------------

    def _state_dir(self) -> Path:
        return redo_state.state_dir(_runner_state_dir(self._config))

    def _resolve(self, path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            return p
        base = Path(self._config.cwd) if self._config.cwd else Path.cwd()
        return base / p

    def _load_tasks(self) -> dict[str, Task]:
        path = Path(self._config.exec_jsonl_path)
        try:
            text = exec_jsonl.read(path)
        except FileNotFoundError:
            return {}
        return {t.uuid.lower(): t for t in exec_jsonl.parse(text)}

    # --- attempt numbers ---------------------------------------------------

    def attempt_number(self, uuid: str, retry: int) -> int:
        """Which attempt of ``uuid`` this is (1 for the first run)."""
        return redo_state.attempt_number(self._state_dir(), uuid, retry)

    # --- decision ----------------------------------------------------------

    def can_redo(self, uuid: str, task: Task) -> bool:
        """True when check step ``uuid`` may still send its range back."""
        spec = redo_spec(task.annotations)
        if spec is None:
            return False
        max_redo, range_uuids = spec
        state = redo_state.read_state(self._state_dir(), uuid)
        used = state.get("used", 0)
        if not isinstance(used, int) or used >= max_redo:
            return False
        tasks = self._load_tasks()
        return all(u in tasks for u in range_uuids)

    # --- rewind ------------------------------------------------------------

    def rewind(self, uuid: str, task: Task, result_path: str | None) -> None:
        """Send the range of check step ``uuid`` back to run again.

        ``result_path`` is the check step's result (the reason for the redo).
        """
        spec = redo_spec(task.annotations)
        if spec is None:
            return
        max_redo, range_uuids = spec
        tasks = self._load_tasks()
        order = [tasks[u].uuid for u in range_uuids if u in tasks]
        if uuid.lower() not in {u.lower() for u in order}:
            order.append(uuid)
        state_dir = self._state_dir()
        previous = redo_state.read_state(state_dir, uuid)
        used = previous.get("used", 0)
        used = used + 1 if isinstance(used, int) else 1

        ts = prev_timestamp()
        steps: dict[str, dict] = {}
        reason: str | None = None
        for step_uuid in order:
            step_task = tasks.get(step_uuid.lower())
            retry = step_task.retry if step_task is not None else 0
            is_check = step_uuid.lower() == uuid.lower()
            if is_check:
                src_str = result_path or task.result_path
            else:
                src_str = step_task.result_path if step_task is not None else None
            entry: dict = {
                "attempt": self.attempt_number(step_uuid, retry) + 1,
                "previous_result": None,
                "result": None,
                "launch_pending": True,
            }
            if src_str:
                src = self._resolve(src_str)
                entry["result"] = str(src)
                if src.is_file():
                    entry["previous_result"] = str(prev_result_path(src, ts))
            if is_check:
                reason = entry["previous_result"]
            steps[step_uuid] = entry

        state = {
            "check": uuid,
            "used": used,
            "max": max_redo,
            "reason_path": reason,
            "rewinding": True,
            "steps": steps,
        }
        redo_state.write_state(state_dir, uuid, state)
        self._finish(uuid, state, tasks)

    def recover(self) -> list[str]:
        """Finish rewinds a stopped runner left half done. Return their check uuids."""
        state_dir = self._state_dir()
        if not state_dir.is_dir():
            return []
        finished: list[str] = []
        tasks: dict[str, Task] | None = None
        for path in sorted(state_dir.glob("*.json")):
            if path.name.startswith("."):
                continue
            state = redo_state.read_state(state_dir, path.stem)
            if state.get("rewinding") is not True:
                continue
            check = state.get("check")
            if not isinstance(check, str) or not check:
                check = path.stem
            if tasks is None:
                tasks = self._load_tasks()
            logger.info("Resuming interrupted redo rewind of check step [%s]", check)
            self._finish(check, state, tasks)
            finished.append(check)
        return finished

    def _finish(self, check: str, state: dict, tasks: dict[str, Task]) -> None:
        steps = state.get("steps")
        if not isinstance(steps, dict):
            steps = {}
        for entry in steps.values():
            if not isinstance(entry, dict):
                continue
            src, dst = entry.get("result"), entry.get("previous_result")
            if not isinstance(src, str) or not isinstance(dst, str):
                continue
            src_path, dst_path = Path(src), Path(dst)
            if src_path.is_file() and not dst_path.exists():
                os.replace(src_path, dst_path)

        step_uuids = [str(u) for u in steps]
        children = [
            t.uuid
            for t in tasks.values()
            if any(t.uuid.startswith(f"{u}{FANOUT_SEPARATOR}") for u in step_uuids)
        ]
        done_dir = Path(self._config.exec_done_dir)
        for u in [*step_uuids, *children]:
            (done_dir / u).unlink(missing_ok=True)
        if children:
            exec_jsonl.remove_by_uuids(Path(self._config.exec_jsonl_path), set(children))

        state_dir = self._state_dir()
        for u in step_uuids:
            if u.lower() == check.lower():
                continue
            inner = tasks.get(u.lower())
            if inner is None or redo_spec(inner.annotations) is None:
                continue
            inner_state = redo_state.read_state(state_dir, u)
            if inner_state and inner_state.get("used") != 0:
                inner_state["used"] = 0
                redo_state.write_state(state_dir, u, inner_state)

        state = dict(state)
        state["rewinding"] = False
        redo_state.write_state(state_dir, check, state)
        self._rewound = True

        attempt = next(
            (
                e.get("attempt")
                for u, e in steps.items()
                if u.lower() == check.lower() and isinstance(e, dict)
            ),
            None,
        )
        max_redo = state.get("max")
        write_task_redo_audit(
            self._audit_path,
            uuid=check,
            attempt=attempt if isinstance(attempt, int) else 0,
            max_redo=max_redo if isinstance(max_redo, int) else 0,
            range_uuids=step_uuids,
            reason_path=state.get("reason_path"),
            tz_name=self._config.timezone,
        )
        logger.info(
            "Redo: check step [%s] sent %d step(s) back (attempt %s)",
            check,
            len(step_uuids),
            attempt,
        )

    def take_rewound(self) -> bool:
        """Return True once after a rewind changed exec.jsonl/done markers."""
        rewound, self._rewound = self._rewound, False
        return rewound

    # --- what a launch receives -------------------------------------------

    def launch_info(self, uuid: str) -> RedoLaunch | None:
        """Return the redo inputs for ``uuid`` once after a rewind, else None.

        The latest attempt of ``uuid`` across all state files decides. Its inputs
        are returned only while its entry is ``launch_pending: true``; the mark is
        cleared (state file rewritten) before returning. Entries without the mark
        count as already launched.
        """
        state_dir = self._state_dir()
        if not state_dir.is_dir():
            return None
        key = uuid.lower()
        best: tuple[int, str, str, dict, dict] | None = None
        for path in sorted(state_dir.glob("*.json")):
            if path.name.startswith("."):
                continue
            state = redo_state.read_state(state_dir, path.stem)
            steps = state.get("steps")
            if not isinstance(steps, dict):
                continue
            for step_uuid, entry in steps.items():
                if str(step_uuid).lower() != key or not isinstance(entry, dict):
                    continue
                attempt = entry.get("attempt")
                if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 2:
                    continue
                if best is not None and best[0] >= attempt:
                    continue
                best = (attempt, path.stem, str(step_uuid), state, entry)
        if best is None:
            return None
        attempt, check, step_uuid, state, entry = best
        if entry.get("launch_pending") is not True:
            return None
        state["steps"][step_uuid] = {**entry, "launch_pending": False}
        redo_state.write_state(state_dir, check, state)
        reason = state.get("reason_path")
        prev = entry.get("previous_result")
        return RedoLaunch(
            attempt=attempt,
            reason_path=reason if isinstance(reason, str) and reason else None,
            previous_result=prev if isinstance(prev, str) and prev else None,
        )

    def redo_command(self, command: str, engine: str | None, info: RedoLaunch) -> str:
        """Point a stdin-instruction LLM command at ``<instruction>-redo<N>.md``.

        The new file holds the original instruction followed by the attempt
        number, the reason file and the previous result. The original file is
        not changed. Commands of other engines are returned unchanged.
        """
        spec = ENGINE_SPECS.get(engine) if isinstance(engine, str) else None
        if spec is None or spec.input_mode is InputMode.ARGV:
            return command
        match = _STDIN_REDIR_RE.search(command)
        if match is None:
            return command
        given = match.group(1)
        given_path = Path(given)
        base_stem = _REDO_SUFFIX_RE.sub("", given_path.stem)
        original = given_path.with_name(f"{base_stem}{given_path.suffix}")
        original_abs = self._resolve(str(original))
        try:
            text = original_abs.read_text(encoding="utf-8")
        except OSError:
            logger.warning(
                "Redo: cannot read instruction %s; launching it unchanged; check that the file exists and is readable",
                original_abs,
            )
            return command
        redo_name = f"{base_stem}-redo{info.attempt}{given_path.suffix}"
        redo_rel = given_path.with_name(redo_name)
        redo_abs = original_abs.with_name(redo_name)
        if not text.endswith("\n"):
            text += "\n"
        text += (
            "\n---\n\n"
            f"## Redo (attempt {info.attempt})\n\n"
            "A later check step rejected the previous result; this step runs again.\n\n"
            f"- Attempt: {info.attempt}\n"
            f"- Reason (the check step's result): {info.reason_path or '(none)'}\n"
            f"- Previous result of this step: {info.previous_result or '(none)'}\n"
        )
        redo_abs.write_text(text, encoding="utf-8")
        return f"{command[: match.start(1)]}{redo_rel}{command[match.end(1):]}"
