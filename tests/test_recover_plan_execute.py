"""plan_recover / execute_recover / format_recover_plan against real files."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ghdag.core.vocabulary import DONE_ENGINE_ERROR, DONE_SUCCESS
from ghdag.dag.recover import (
    RecoverError,
    execute_recover,
    format_recover_plan,
    plan_recover,
    prev_timestamp,
    running_uuids_from_queue_dir,
)
from ghdag.io.done import mark_done
from ghdag.io.exec_jsonl import build_idempotency_key, get_generation

WF, HANDLER, ISSUE = "wf", "h", 7
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
TS = prev_timestamp(NOW)
U = {n: f"{i:08d}-0000-0000-0000-000000000000" for i, n in enumerate("abcd", 1)}


class Env:
    def __init__(self, root: Path) -> None:
        self.queue = root / "q"
        self.queue.mkdir()
        self.jsonl = self.queue / "exec.jsonl"
        self.done = self.queue / "done"
        self.state = root / "state"
        self.state.mkdir()

    def build(self, graph: dict[str, list[str]], status: dict[str, str | None]) -> None:
        key = build_idempotency_key(
            WF, HANDLER, ISSUE, get_generation(self.state, WF, HANDLER, ISSUE)
        )
        rows = []
        for name, deps in graph.items():
            order = self.queue / f"20260101000000-shell-order-{U[name]}.md"
            order.write_text("order", encoding="utf-8")
            rows.append(
                {
                    "uuid": U[name],
                    "command": f"sh {order.name}",
                    "depends": [U[d] for d in deps],
                    "result_path": str(self.queue / f"result-{name}.txt"),
                    "idempotency_key": key,
                    "annotations": {"step_name": f"step-{name}"},
                }
            )
            if status.get(name) is not None:
                mark_done(self.done, U[name], status[name])
        self.jsonl.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def result(self, name: str) -> Path:
        return self.queue / f"result-{name}.txt"

    def plan(self, **kw):
        return plan_recover(
            state_dir=self.state,
            exec_jsonl_path=self.jsonl,
            workflow_name=WF,
            handler_name=HANDLER,
            issue_number=ISSUE,
            queue_dir=self.queue,
            done_dir=self.done,
            **kw,
        )

    def execute(self, plan, **kw):
        return execute_recover(
            plan, queue_dir=self.queue, done_dir=self.done, now=NOW, **kw
        )

    def marker(self, name: str) -> Path:
        return self.done / U[name]


GRAPH = {"a": [], "b": ["a"], "c": ["b"], "d": []}
STATUS = {"a": DONE_SUCCESS, "b": DONE_ENGINE_ERROR, "c": None, "d": DONE_ENGINE_ERROR}


@pytest.fixture
def env(tmp_path: Path) -> Env:
    e = Env(tmp_path)
    e.build(GRAPH, STATUS)
    return e


def test_plan_selects_non_success_in_topological_order(env: Env) -> None:
    plan = env.plan()
    assert set(plan.rerun_uuids) == {U["b"], U["c"], U["d"]}
    assert len(plan.rerun_uuids) == 3
    assert plan.rerun_uuids.index(U["b"]) < plan.rerun_uuids.index(U["c"])
    assert U["a"] not in plan.rerun_uuids


def test_plan_from_step_limits_to_downstream(env: Env) -> None:
    assert env.plan(from_step="step-b").rerun_uuids == [U["b"], U["c"]]


def test_plan_from_step_succeeded_start_selects_only_dependents(tmp_path: Path) -> None:
    e = Env(tmp_path)
    e.build(GRAPH, {"a": DONE_SUCCESS, "b": DONE_SUCCESS, "c": DONE_ENGINE_ERROR, "d": None})
    assert e.plan(from_step="step-a").rerun_uuids == [U["c"]]


def test_plan_unknown_step_raises(env: Env) -> None:
    with pytest.raises(RecoverError):
        env.plan(from_step="nope")


def test_plan_empty_run(tmp_path: Path) -> None:
    e = Env(tmp_path)
    plan = e.plan()
    assert plan.steps == []
    assert plan.rerun_uuids == []


def test_plan_with_running_uuid_excludes_it(env: Env) -> None:
    plan = env.plan(running_uuids={U["b"]})
    assert U["b"] not in plan.rerun_uuids


def test_execute_archives_results_and_clears_markers(env: Env) -> None:
    plan = env.plan()
    env.result("b").write_text("rb", encoding="utf-8")
    env.result("d").write_text("rd", encoding="utf-8")
    res = env.execute(plan)
    assert res.recovered == len(plan.rerun_uuids)
    assert not env.marker("b").exists()
    assert not env.marker("d").exists()
    assert env.marker("a").exists()
    expected = []
    for n in ("b", "d"):
        src = env.result(n)
        dst = Path(f"{src}.prev-{TS}")
        assert not src.exists()
        assert dst.read_text(encoding="utf-8") == f"r{n}"
        expected.append((str(src), str(dst)))
    assert sorted(res.archived) == sorted(expected)


def test_execute_does_not_overwrite_earlier_archive(env: Env) -> None:
    plan = env.plan()
    earlier = Path(f"{env.result('b')}.prev-{TS}")
    earlier.write_text("old", encoding="utf-8")
    env.result("b").write_text("new", encoding="utf-8")
    env.execute(plan)
    assert earlier.read_text(encoding="utf-8") == "old"
    assert Path(f"{earlier}-1").read_text(encoding="utf-8") == "new"


def test_execute_keep_results(env: Env) -> None:
    plan = env.plan()
    env.result("b").write_text("rb", encoding="utf-8")
    res = env.execute(plan, keep_results=True)
    assert env.result("b").read_text(encoding="utf-8") == "rb"
    assert res.archived == []
    assert not env.marker("b").exists()


def test_execute_running_step_warns_and_keeps_result(env: Env) -> None:
    plan = env.plan()
    env.result("b").write_text("rb", encoding="utf-8")
    res = env.execute(plan, running_uuids={U["b"]})
    assert len(res.warnings) == 1
    assert "step-b" in res.warnings[0]
    assert "running" in res.warnings[0]
    assert env.result("b").read_text(encoding="utf-8") == "rb"


def test_execute_running_step_keeps_marker_and_not_counted(env: Env) -> None:
    plan = env.plan()
    res = env.execute(plan, running_uuids={U["b"]})
    assert env.marker("b").exists()
    assert res.recovered == len(plan.rerun_uuids) - 1


def test_execute_running_step_keeps_result_and_resets_others(env: Env) -> None:
    env.result("b").write_text("rb", encoding="utf-8")
    env.result("d").write_text("rd", encoding="utf-8")
    res = env.execute(env.plan(), running_uuids={U["b"]})
    assert env.result("b").read_text(encoding="utf-8") == "rb"
    assert not list(env.result("b").parent.glob("result-b.txt.prev-*"))
    assert env.marker("b").exists()
    assert any("is running" in w for w in res.warnings)
    assert not env.marker("d").exists()
    assert not env.result("d").exists()
    assert Path(f"{env.result('d')}.prev-{TS}").read_text(encoding="utf-8") == "rd"
    assert res.recovered == 2


def test_execute_dry_run_changes_nothing(env: Env) -> None:
    plan = env.plan()
    env.result("b").write_text("rb", encoding="utf-8")
    env.result("d").write_text("rd", encoding="utf-8")
    res = env.execute(plan, dry_run=True)
    assert res.recovered == 0
    for n in ("a", "b", "d"):
        assert env.marker(n).exists()
    assert env.result("b").read_text(encoding="utf-8") == "rb"
    assert env.result("d").read_text(encoding="utf-8") == "rd"
    assert sorted(res.archived) == sorted(
        (str(env.result(n)), f"{env.result(n)}.prev-{TS}") for n in ("b", "d")
    )
    assert all(not Path(dst).exists() for _, dst in res.archived)


def test_format_recover_plan(env: Env) -> None:
    plan = env.plan()
    text = format_recover_plan(plan)
    assert plan.idempotency_key in text
    step_lines = [ln for ln in text.splitlines() if "uuid=" in ln]
    assert len(step_lines) == len(plan.steps) == 4
    for ln in step_lines:
        in_plan = any(f"uuid={u}" in ln for u in plan.rerun_uuids)
        assert ln.endswith("[rerun]") == in_plan


def test_execute_missing_order_file_raises(env: Env) -> None:
    plan = env.plan()
    (env.queue / f"20260101000000-shell-order-{U['c']}.md").unlink()
    with pytest.raises(RecoverError, match="step-c"):
        env.execute(plan)


def test_running_uuids_from_queue_dir(tmp_path: Path) -> None:
    assert running_uuids_from_queue_dir(tmp_path) == set()
    (tmp_path / "running").mkdir()
    (tmp_path / "running" / "x.json").write_text("{}", encoding="utf-8")
    (tmp_path / "running" / "y.txt").write_text("", encoding="utf-8")
    assert running_uuids_from_queue_dir(tmp_path) == {"x"}


def _snapshot(env: Env) -> dict[str, bytes]:
    return {
        str(p.relative_to(env.queue.parent)): p.read_bytes()
        for p in env.queue.parent.rglob("*")
        if p.is_file()
    }


def test_missing_later_order_file_changes_nothing(env: Env) -> None:
    for n in "bcd":
        env.result(n).write_text(n, encoding="utf-8")
    plan = env.plan()
    assert plan.rerun_uuids.index(U["b"]) < plan.rerun_uuids.index(U["c"])
    (env.queue / f"20260101000000-shell-order-{U['c']}.md").unlink()
    before = _snapshot(env)
    with pytest.raises(RecoverError, match="step-c"):
        env.execute(plan)
    assert _snapshot(env) == before
    assert not [p for p in env.queue.parent.rglob("*") if ".prev-" in p.name]


def test_every_missing_order_file_is_named(env: Env) -> None:
    plan = env.plan()
    for n in "bc":
        (env.queue / f"20260101000000-shell-order-{U[n]}.md").unlink()
    with pytest.raises(RecoverError) as ei:
        env.execute(plan)
    msg = str(ei.value)
    assert "step-b" in msg and "step-c" in msg
    assert msg.count("Recover is not possible") == 1
    assert ei.value.code == "RECOVER_NOT_POSSIBLE"
    assert ei.value.exit_code == 1


def test_dry_run_missing_order_files_match_real_run(env: Env) -> None:
    plan = env.plan()
    for n in "bc":
        (env.queue / f"20260101000000-shell-order-{U[n]}.md").unlink()
    with pytest.raises(RecoverError) as dry:
        env.execute(plan, dry_run=True)
    with pytest.raises(RecoverError) as real:
        env.execute(plan)
    assert "step-b" in str(dry.value) and "step-c" in str(dry.value)
    assert dry.value.code == "RECOVER_NOT_POSSIBLE"
    assert dry.value.exit_code == 1
    assert str(dry.value) == str(real.value)
