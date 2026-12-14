"""Runner redo: a check step that replies ``rejected`` sends its range back (#9994)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest
from ghdag_dag_conftest_helpers import (
    MemoryHooks,
    _make_jsonl_config,
    _read_done_status,
    _run_engine_with_timeout,
)

from ghdag.core.vocabulary import DONE_DEP_FAILED, DONE_REJECTED_FINAL, FANOUT_SEPARATOR
from ghdag.dag import redo_manager as redo_manager_mod
from ghdag.dag.engine import DagEngine
from ghdag.dag.models import DagConfig
from ghdag.dag.redo_manager import RedoLaunch, RedoManager
from ghdag.io import redo_state

A = "step-a"
B = "step-b"
C = "step-c"


class _Flow:
    """A small workflow of shell steps written straight into exec.jsonl."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.jobs = tmp_path / "jobs"
        (self.jobs / "done").mkdir(parents=True)
        self.records: list[dict] = []
        self._config: DagConfig | None = None

    def result(self, uuid: str) -> Path:
        return self.jobs / f"20261214000000-shell-result-{uuid}.md"

    def counter(self, uuid: str) -> Path:
        return self.tmp / f"count-{uuid}"

    def _count(self, uuid: str) -> str:
        cnt = shlex.quote(str(self.counter(uuid)))
        return f"n=$(( $(cat {cnt} 2>/dev/null || echo 0) + 1 )); echo $n > {cnt}; "

    def make_step(self, uuid: str, *, depends: tuple[str, ...] = (), extra: str = "") -> None:
        res = shlex.quote(str(self.result(uuid)))
        cmd = (
            self._count(uuid)
            + f"env | grep '^GHDAG_REDO_' > {shlex.quote(str(self.tmp))}/env-{uuid}-$n.txt; "
            + f"echo made-{uuid}-$n > {res}{extra}"
        )
        self._add(uuid, cmd, depends)

    def check_step(
        self,
        uuid: str,
        *,
        depends: tuple[str, ...],
        rejects: tuple[int, ...],
        redo_from: list[str] | None,
        max_redo: int = 2,
    ) -> None:
        res = shlex.quote(str(self.result(uuid)))
        cases = "|".join(str(n) for n in rejects) or "0"
        cmd = (
            self._count(uuid)
            + f"case $n in {cases}) printf '%s\\n' body '```ghdag' 'status: rejected' "
            + f"\"reason: {uuid}-try-$n\" '```' > {res};; "
            + f"*) echo checked-$n > {res};; esac"
        )
        annotations = {}
        if redo_from is not None:
            annotations["redo"] = {"max": max_redo, "range": redo_from}
        self._add(uuid, cmd, depends, annotations)

    def _add(self, uuid: str, cmd: str, depends: tuple[str, ...], annotations: dict | None = None) -> None:
        self.records.append(
            {
                "uuid": uuid,
                "engine": "shell",
                "command": cmd,
                "depends": list(depends),
                "result_path": str(self.result(uuid)),
                "retry": 0,
                "annotations": annotations or {},
            }
        )

    def config(self) -> DagConfig:
        if self._config is not None:
            return self._config
        config = _make_jsonl_config(self.tmp, self.records, poll_interval=0.01)
        exec_path = Path(config.exec_jsonl_path)
        text = exec_path.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):
            exec_path.write_text(text + "\n", encoding="utf-8")
        self._config = config
        return config

    def run(self, config: DagConfig | None = None) -> tuple[DagConfig, MemoryHooks]:
        config = config or self.config()
        hooks = MemoryHooks()
        _run_engine_with_timeout(DagEngine(config, hooks))
        return config, hooks

    def audit(self, event_type: str) -> list[dict]:
        path = Path(self.config().audit_path)
        if not path.exists():
            return []
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [r for r in records if r.get("event_type") == event_type]


def _starts(hooks: MemoryHooks, uuids: tuple[str, ...] = (A, B, C)) -> list[str]:
    return [uuid for uuid, _task in hooks.starts if uuid in uuids]


def _a_b_c(tmp_path: Path, rejects: tuple[int, ...]) -> _Flow:
    flow = _Flow(tmp_path)
    flow.make_step(A)
    flow.check_step(B, depends=(A,), rejects=rejects, redo_from=[A])
    flow.make_step(C, depends=(B,))
    return flow


def test_rejected_check_reruns_from_the_make_step_and_flow_succeeds(tmp_path: Path) -> None:
    """Refs #9994 AC1."""
    flow = _a_b_c(tmp_path, rejects=(1,))
    config, hooks = flow.run()

    assert _starts(hooks) == [A, B, A, B, C]
    for uuid in (A, B, C):
        assert _read_done_status(config.exec_done_dir, uuid) == "0"
    assert hooks.dep_failed == []
    assert [e[3] for e in hooks.rejected_events] == [False]


def test_rejected_at_the_limit_is_final_and_dependents_fail(tmp_path: Path) -> None:
    """Refs #9994 AC2."""
    flow = _a_b_c(tmp_path, rejects=(1, 2, 3))
    config, hooks = flow.run()

    assert _starts(hooks) == [A, B, A, B, A, B]
    assert _read_done_status(config.exec_done_dir, B) == DONE_REJECTED_FINAL
    assert "reason: step-b-try-3" in flow.result(B).read_text(encoding="utf-8")
    assert _read_done_status(config.exec_done_dir, C) == DONE_DEP_FAILED
    assert [(e[0], e[3]) for e in hooks.rejected_events] == [(B, False), (B, False), (B, True)]


def _env_file(tmp_path: Path, uuid: str, n: int) -> dict[str, str]:
    lines = (tmp_path / f"env-{uuid}-{n}.txt").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def test_second_run_of_make_step_gets_attempt_reason_and_previous_result(tmp_path: Path) -> None:
    """Refs #9994 AC3."""
    flow = _a_b_c(tmp_path, rejects=(1,))
    flow.run()

    assert _env_file(tmp_path, A, 1) == {}
    env = _env_file(tmp_path, A, 2)
    assert env["GHDAG_REDO_ATTEMPT"] == "2"
    assert "reason: step-b-try-1" in Path(env["GHDAG_REDO_REASON_PATH"]).read_text(encoding="utf-8")
    assert Path(env["GHDAG_REDO_PREVIOUS_RESULT"]).read_text(encoding="utf-8") == "made-step-a-1\n"


def test_each_redo_records_one_task_redo_audit(tmp_path: Path) -> None:
    """Refs #9994 — task_redo carries the check uuid, attempt, max, range and reason."""
    flow = _a_b_c(tmp_path, rejects=(1, 2))
    flow.run()

    redo = flow.audit("task_redo")
    assert [r["attempt"] for r in redo] == [2, 3]
    first = redo[0]
    assert first["uuid"] == B
    assert first["max"] == 2
    assert first["range"] == [A, B]
    assert "reason: step-b-try-1" in Path(first["reason_path"]).read_text(encoding="utf-8")


def test_outer_redo_restarts_the_inner_count(tmp_path: Path) -> None:
    """Refs #9994 — nested ranges: the outer redo counts the inner check from 0 again."""
    flow = _Flow(tmp_path)
    flow.make_step(A)
    flow.check_step(B, depends=(A,), rejects=(1, 3), redo_from=[A], max_redo=1)
    flow.check_step(C, depends=(B,), rejects=(1,), redo_from=[A, B], max_redo=1)
    config, hooks = flow.run()

    assert _starts(hooks) == [A, B, A, B, C, A, B, A, B, C]
    for uuid in (A, B, C):
        assert _read_done_status(config.exec_done_dir, uuid) == "0"


class _Crash(BaseException):
    """Stands in for the runner process dying."""


def test_rewind_cut_short_after_state_write_is_finished_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9994 — runner stops right after writing the state file."""
    flow = _a_b_c(tmp_path, rejects=(1,))
    config = flow.config()

    real_write = redo_state.write_state

    def write_then_crash(state_dir, check_uuid, state):
        path = real_write(state_dir, check_uuid, state)
        if state.get("rewinding") is True:
            raise _Crash
        return path

    monkeypatch.setattr(redo_manager_mod.redo_state, "write_state", write_then_crash)
    first = DagEngine(config, MemoryHooks())
    crashed: list[BaseException] = []
    real_run = first.run

    def run_until_crash() -> None:
        try:
            real_run()
        except _Crash as exc:
            crashed.append(exc)

    first.run = run_until_crash  # type: ignore[method-assign]
    _run_engine_with_timeout(first)
    assert crashed
    assert first._lock_fh is not None
    first._lock_fh.close()
    monkeypatch.setattr(redo_manager_mod.redo_state, "write_state", real_write)

    # Before restart: A still has its done marker and B its result.
    assert (Path(config.exec_done_dir) / A).exists()
    assert flow.result(B).exists()

    _config, hooks = flow.run(config)

    assert _starts(hooks) == [A, B, C]
    for uuid in (A, B, C):
        assert _read_done_status(config.exec_done_dir, uuid) == "0"
    assert flow.result(A).read_text(encoding="utf-8") == "made-step-a-2\n"
    assert len(flow.audit("task_redo")) == 1


def test_fanout_children_of_a_range_step_run_again(tmp_path: Path) -> None:
    """Refs #9994 — a range step with children spawns fresh children on redo."""
    flow = _Flow(tmp_path)
    log = tmp_path / "children.log"
    template = tmp_path / "fanout.md"
    template.write_text(
        "```ghdag\nstatus: ok\nchildren:\n"
        f"  - id: kid\n    command: echo kid >> {log}\n```\n",
        encoding="utf-8",
    )
    flow.make_step(A, extra=f"; cp {shlex.quote(str(template))} {shlex.quote(str(flow.result(A)))}")
    flow.check_step(B, depends=(A,), rejects=(1,), redo_from=[A])
    config, hooks = flow.run()

    assert log.read_text(encoding="utf-8").splitlines() == ["kid", "kid"]
    assert _read_done_status(config.exec_done_dir, B) == "0"
    assert _read_done_status(config.exec_done_dir, f"{A}{FANOUT_SEPARATOR}kid") == "0"


def test_missing_range_line_makes_rejection_final(tmp_path: Path) -> None:
    """Refs #9994 — a range step without an exec.jsonl line: REJECTED_FINAL below the limit."""
    flow = _Flow(tmp_path)
    flow.make_step(A)
    flow.check_step(B, depends=(A,), rejects=(1,), redo_from=[A, "step-gone"])
    config, hooks = flow.run()

    assert _starts(hooks) == [A, B]
    assert _read_done_status(config.exec_done_dir, B) == DONE_REJECTED_FINAL
    assert [e[3] for e in hooks.rejected_events] == [True]


def test_stdin_llm_step_reads_a_redo_instruction(tmp_path: Path) -> None:
    """Refs #9994 — a stdin-instruction LLM step gets <instruction>-redo2.md on its 2nd run."""
    flow = _Flow(tmp_path)
    order = flow.jobs / "20261214000000-claude-order-step-a.md"
    order.write_text("Write the thing.\n", encoding="utf-8")
    copies = tmp_path / "copy"
    cnt = shlex.quote(str(flow.counter(A)))
    flow.records.append(
        {
            "uuid": A,
            "engine": "claude",
            "command": (
                f"n=$(( $(cat {cnt} 2>/dev/null || echo 0) + 1 )); echo $n > {cnt}; "
                f"cat > {shlex.quote(str(copies))}-$n < {order}"
            ),
            "depends": [],
            "retry": 0,
            "annotations": {},
        }
    )
    flow.check_step(B, depends=(A,), rejects=(1,), redo_from=[A])
    config, hooks = flow.run()

    assert _starts(hooks) == [A, B, A, B]
    redo_order = order.with_name("20261214000000-claude-order-step-a-redo2.md")
    second = Path(f"{copies}-2").read_text(encoding="utf-8")
    assert second == redo_order.read_text(encoding="utf-8")
    assert second.startswith("Write the thing.\n")
    reason = redo_state.read_state(redo_state.state_dir(flow.jobs), B)["reason_path"]
    assert "Attempt: 2" in second
    assert reason in second
    assert Path(f"{copies}-1").read_text(encoding="utf-8") == "Write the thing.\n"
    assert order.read_text(encoding="utf-8") == "Write the thing.\n"


def test_redo_command_builds_each_attempt_from_the_original(tmp_path: Path) -> None:
    """Refs #9994 — attempt 3 starts again from the original instruction, not redo2."""
    order = tmp_path / "order.md"
    order.write_text("Base\n", encoding="utf-8")
    config = _make_jsonl_config(tmp_path, [])
    manager = RedoManager(config, tmp_path / "audit.jsonl")

    cmd2 = manager.redo_command(f"claude -p < {order}", "claude", RedoLaunch(2, "r2", "p2"))
    cmd3 = manager.redo_command(cmd2, "claude", RedoLaunch(3, "r3", "p3"))

    assert cmd3 == f"claude -p < {tmp_path / 'order-redo3.md'}"
    text3 = (tmp_path / "order-redo3.md").read_text(encoding="utf-8")
    assert text3.startswith("Base\n")
    assert "r3" in text3 and "p3" in text3
    assert "r2" not in text3
    assert manager.redo_command("bash run.sh < in.txt", "shell", RedoLaunch(2, "r", "p")) == (
        "bash run.sh < in.txt"
    )
