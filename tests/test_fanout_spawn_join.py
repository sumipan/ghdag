"""Spawn / join / restore and spec parsing for fan-out (public entry points)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ghdag.core.models.dag import DagConfig, Task
from ghdag.core.models.metrics import FailureClass, TaskMetrics
from ghdag.core.vocabulary import DONE_FANOUT_CHILD_FAILED, FANOUT_SEPARATOR
from ghdag.dag.fanout import FanoutError, FanOutItem, FanOutSpec, parse_fanout_spec
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.fanout_manager import FanOutManager
from ghdag.dag.hooks import DefaultHooks
from ghdag.io import exec_jsonl
from ghdag.io.audit import AuditWriteError
from ghdag.schemas import load_schema
from ghdag.io.done import load_done_from_dir, load_succeeded_from_dir

PARENT = "parent"


def _uuid(child_id: str) -> str:
    return f"{PARENT}{FANOUT_SEPARATOR}{child_id}"


def _write_result(tmp_path: Path, children, status: str = "ok", name: str = "result.md") -> str:
    body = f"status: {status}\n"
    if children is not None:
        body += f"children: {json.dumps(children)}\n"
    path = tmp_path / name
    path.write_text(f"work done\n\n```ghdag\n{body}```\n", encoding="utf-8")
    return str(path)


class RecordingHooks(DefaultHooks):
    def __init__(self) -> None:
        self.successes: list[tuple[str, TaskMetrics]] = []
        self.failures: list[tuple[str, str, TaskMetrics]] = []

    def on_task_success(self, uuid, task, metrics):
        self.successes.append((uuid, metrics))

    def on_task_failure(self, uuid, task, returncode, stderr_text, metrics):
        self.failures.append((uuid, stderr_text, metrics))


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.queue = tmp_path / "queue"
        self.queue.mkdir(exist_ok=True)
        self.exec_jsonl = self.queue / "exec.jsonl"
        self.exec_jsonl.touch()
        self.done_dir = self.queue / "done"
        self.config = DagConfig(
            exec_jsonl_path=self.exec_jsonl,
            exec_done_dir=self.done_dir,
            quota_state_path=self.queue / "quota-gate.json",
        )
        self.hooks = RecordingHooks()
        self.promoted: list[str | None] = []

    def append(self, line: str, parent_uuid: str) -> None:
        with open(self.exec_jsonl, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def manager(self) -> FanOutManager:
        return FanOutManager(self.config, self.hooks, self.append, self.promoted.append)

    def queued(self) -> dict[str, Task]:
        return {t.uuid: t for t in exec_jsonl.parse(self.exec_jsonl.read_text())}

    @property
    def pending_file(self) -> Path:
        return self.queue / "fanout-pending" / f"{PARENT}.json"

    def parent_task(self, **kw) -> Task:
        kw.setdefault("engine", "claude")
        kw.setdefault("model", None)
        kw.setdefault("result_path", str(self.tmp_path / "parent-result.md"))
        return Task(uuid=PARENT, command="echo parent", **kw)


def _metrics(engine: str | None = "claude") -> TaskMetrics:
    return TaskMetrics(
        uuid=PARENT, engine=engine, model=None, wall_time_sec=1.5,
        token_count=10, status="success", started_at=1.0, finished_at=2.5,
    )


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _spec(*items: FanOutItem) -> FanOutSpec:
    return FanOutSpec(children=list(items))


# --- 1. parse_fanout_spec ------------------------------------------------


def test_parse_command_and_prompt_children(tmp_path):
    path = _write_result(tmp_path, [
        {"id": "a", "command": "echo a"},
        {"id": "b", "prompt": "do b", "depends": ["a"], "engine": "claude",
         "permission": "text_only"},
    ])
    spec = parse_fanout_spec(path)
    assert spec is not None
    a, b = spec.children
    assert (a.id, a.command, a.prompt) == ("a", "echo a", None)
    assert (b.id, b.prompt, b.depends, b.engine, b.permission) == (
        "b", "do b", ("a",), "claude", "text_only")


def test_parse_returns_none_cases(tmp_path):
    plain = tmp_path / "plain.md"
    plain.write_text("no reply block here", encoding="utf-8")
    assert parse_fanout_spec(None) is None
    assert parse_fanout_spec(str(tmp_path / "missing.md")) is None
    assert parse_fanout_spec(str(plain)) is None
    assert parse_fanout_spec(_write_result(tmp_path, None, status="rejected\nreason: nope",
                                           name="s.md")) is None
    assert parse_fanout_spec(_write_result(tmp_path, [], name="e.md")) is None


@pytest.mark.parametrize(
    "child",
    [
        {"command": "x"},
        {"id": "a", "prompt": "p", "command": "x"},
        {"id": "a"},
        {"id": "a", "command": "x", "engine": "claude"},
        {"id": "a", "command": "x", "model": "m"},
        {"id": "a", "command": "x", "permission": "text_only"},
        {"id": "a", "prompt": "p", "engine": "no-such-engine"},
        {"id": "a", "prompt": "p", "engine": "shell"},
        {"id": "a", "prompt": "p", "permission": "no-such-permission"},
        {"id": f"a{FANOUT_SEPARATOR}b", "command": "x"},
    ],
)
def test_parse_rejects_malformed_child(tmp_path, child):
    with pytest.raises(FanoutError):
        parse_fanout_spec(_write_result(tmp_path, [child]))


_UNSAFE_IDS = ["x/../../../evil/pwn", "a/b", "..", "a.b", "a b", "a\n", "", "\u00e9"]
_SAFE_IDS = ["a", "A-1", "step_2", "x-y_Z9"]


@pytest.mark.parametrize("child_id", _UNSAFE_IDS)
def test_parse_rejects_unsafe_child_id(tmp_path, child_id):
    with pytest.raises(FanoutError) as exc:
        parse_fanout_spec(_write_result(tmp_path, [{"id": child_id, "command": "x"}]))
    assert "ASCII letters, digits" in str(exc.value)


@pytest.mark.parametrize("child_id", _SAFE_IDS)
def test_parse_accepts_safe_child_id(tmp_path, child_id):
    spec = parse_fanout_spec(_write_result(tmp_path, [{"id": child_id, "command": "x"}]))
    assert spec is not None and spec.children[0].id == child_id


def test_schema_child_id_pattern_matches_validator(tmp_path):
    validator = Draft202012Validator(load_schema("reply-block"))
    # "a\n" is left out: jsonschema evaluates `$` with Python's re, which
    # (unlike ECMA-262) matches before a trailing newline; the validator
    # uses fullmatch and refuses it (see test_parse_rejects_unsafe_child_id).
    for child_id in [i for i in _UNSAFE_IDS if i != "a\n"] + _SAFE_IDS:
        reply = {"status": "ok", "children": [{"id": child_id, "command": "x"}]}
        schema_ok = validator.is_valid(reply)
        try:
            parse_fanout_spec(_write_result(tmp_path, [{"id": child_id, "command": "x"}]))
            parser_ok = True
        except FanoutError:
            parser_ok = False
        assert schema_ok == parser_ok, child_id


def test_parse_rejects_duplicate_ids(tmp_path):
    path = _write_result(tmp_path, [{"id": "a", "command": "x"}, {"id": "a", "command": "y"}])
    with pytest.raises(FanoutError, match="Duplicate"):
        parse_fanout_spec(path)


# --- 2. dependency graph -------------------------------------------------


def test_parse_rejects_cycle(tmp_path):
    path = _write_result(tmp_path, [
        {"id": "a", "command": "x", "depends": ["b"]},
        {"id": "b", "command": "y", "depends": ["a"]},
    ])
    with pytest.raises(FanoutError, match="cyclic"):
        parse_fanout_spec(path)


def test_parse_rejects_unknown_and_self_depends(tmp_path):
    unknown = _write_result(tmp_path, [{"id": "a", "command": "x", "depends": ["zz"]}])
    with pytest.raises(FanoutError, match="unknown depends"):
        parse_fanout_spec(unknown)
    selfdep = _write_result(tmp_path, [{"id": "a", "command": "x", "depends": ["a"]}],
                            name="self.md")
    with pytest.raises(FanoutError, match="own id"):
        parse_fanout_spec(selfdep)


# --- 3. spawn: command children -----------------------------------------


def test_spawn_command_children(env):
    mgr = env.manager()
    mgr.spawn(PARENT, env.parent_task(),
              _spec(FanOutItem(id="a", command="echo a"), FanOutItem(id="b", command="echo b")),
              _metrics())
    queued = env.queued()
    assert set(queued) == {_uuid("a"), _uuid("b")}
    assert queued[_uuid("a")].command == "echo a"
    assert mgr.is_pending(PARENT)
    assert env.pending_file.is_file()
    assert not mgr.is_pending("other")


def test_spawn_command_children_inherit_annotations(env):
    task = env.parent_task(annotations={"workflow_dir": "/wf", "node_label": "lbl"})
    env.manager().spawn(PARENT, task, _spec(FanOutItem(id="a", command="echo a")), _metrics())
    ann = env.queued()[_uuid("a")].annotations
    assert ann["workflow_dir"] == "/wf"
    assert ann["node_label"] == "lbl"


@pytest.mark.parametrize(
    "annotations", [None, {"workflow_dir": "/wf", "node_label": "lbl"}]
)
def test_spawn_command_children_keep_depends(env, annotations):
    task = env.parent_task(annotations=annotations) if annotations else env.parent_task()
    env.manager().spawn(
        PARENT,
        task,
        _spec(
            FanOutItem(id="a", command="echo a"),
            FanOutItem(id="b", command="echo b", depends=("a",)),
        ),
        _metrics(),
    )
    queued = env.queued()
    assert queued[_uuid("a")].depends == []
    assert queued[_uuid("b")].depends == [_uuid("a")]


# --- 4. spawn: prompt children ------------------------------------------


def test_spawn_prompt_child_record(env):
    spec = _spec(
        FanOutItem(id="a", command="echo a"),
        FanOutItem(id="b", prompt="please do b", depends=("a",)),
    )
    env.manager().spawn(PARENT, env.parent_task(), spec, _metrics())
    child = env.queued()[_uuid("b")]
    assert child.depends == [_uuid("a")]
    assert child.annotations["fanout_parent"] == PARENT
    assert child.annotations["step_name"] == "b"
    orders = list(env.queue.glob(f"*order-{_uuid('b')}.md"))
    assert len(orders) == 1
    assert orders[0].read_text(encoding="utf-8") == "please do b"


@pytest.mark.parametrize("parent_engine, child_engine", [(None, None), ("shell", None),
                                                          ("claude", "shell")])
def test_spawn_prompt_child_without_llm_engine_appends_nothing(env, parent_engine, child_engine):
    spec = _spec(
        FanOutItem(id="a", command="echo a"),
        FanOutItem(id="b", prompt="p", engine=child_engine),
    )
    mgr = env.manager()
    with pytest.raises(FanoutError):
        mgr.spawn(PARENT, env.parent_task(engine=parent_engine), spec, _metrics(parent_engine))
    assert env.exec_jsonl.read_text() == ""
    assert not mgr.is_pending(PARENT)
    assert not env.pending_file.exists()


# --- 5. check_completions ------------------------------------------------


def _spawn_two(env) -> FanOutManager:
    mgr = env.manager()
    mgr.spawn(PARENT, env.parent_task(),
              _spec(FanOutItem(id="a", command="a"), FanOutItem(id="b", command="b")),
              _metrics())
    return mgr


def test_check_completions_waits_for_missing_child(env):
    mgr = _spawn_two(env)
    done, ok = {_uuid("a")}, {_uuid("a")}
    mgr.check_completions(done, ok)
    assert mgr.is_pending(PARENT)
    assert env.pending_file.exists()
    assert PARENT not in done
    assert not env.hooks.successes and not env.hooks.failures
    assert env.promoted == []
    assert PARENT not in load_done_from_dir(env.done_dir)


def test_check_completions_success(env):
    mgr = _spawn_two(env)
    done = {_uuid("a"), _uuid("b")}
    ok = set(done)
    mgr.check_completions(done, ok)
    assert not mgr.is_pending(PARENT)
    assert not env.pending_file.exists()
    assert PARENT in done and PARENT in ok
    assert PARENT in load_succeeded_from_dir(env.done_dir)
    assert (env.done_dir / PARENT).read_text().strip() == "0"
    assert [u for u, _ in env.hooks.successes] == [PARENT]
    assert env.hooks.failures == []
    assert env.promoted == [str(env.tmp_path / "parent-result.md")]


def test_check_completions_child_failed(env):
    mgr = _spawn_two(env)
    done = {_uuid("a"), _uuid("b")}
    ok = {_uuid("a")}
    mgr.check_completions(done, ok)
    assert not mgr.is_pending(PARENT)
    assert not env.pending_file.exists()
    assert PARENT in done and PARENT not in ok
    assert PARENT in load_done_from_dir(env.done_dir)
    assert PARENT not in load_succeeded_from_dir(env.done_dir)
    assert DONE_FANOUT_CHILD_FAILED in (env.done_dir / PARENT).read_text()
    assert env.hooks.successes == []
    (uuid, stderr_text, metrics), = env.hooks.failures
    assert uuid == PARENT
    assert stderr_text == DONE_FANOUT_CHILD_FAILED
    assert metrics.failure_class is FailureClass.FANOUT_CHILD_FAILED
    assert env.promoted == []


# --- 6. restore ----------------------------------------------------------


def test_restore_then_complete(env):
    _spawn_two(env)
    task = env.parent_task()
    fresh = env.manager()
    assert not fresh.is_pending(PARENT)
    assert fresh.restore({PARENT: task}, set()) == [PARENT]
    assert fresh.is_pending(PARENT)

    done = {_uuid("a"), _uuid("b")}
    ok = set(done)
    fresh.check_completions(done, ok)
    assert not fresh.is_pending(PARENT)
    assert PARENT in load_succeeded_from_dir(env.done_dir)
    assert [u for u, _ in env.hooks.successes] == [PARENT]
    assert env.promoted == [task.result_path]
    assert not env.pending_file.exists()


@pytest.mark.parametrize("tasks_has_parent, known_done", [(True, {PARENT}), (False, set())])
def test_restore_deletes_stale_pending_file(env, tasks_has_parent, known_done):
    _spawn_two(env)
    tasks = {PARENT: env.parent_task()} if tasks_has_parent else {}
    fresh = env.manager()
    assert fresh.restore(tasks, known_done) == []
    assert not fresh.is_pending(PARENT)
    assert not env.pending_file.exists()


def test_restore_without_pending_dir_returns_empty(env):
    assert env.manager().restore({PARENT: env.parent_task()}, set()) == []


def test_restore_skips_corrupt_file(env):
    env.pending_file.parent.mkdir(parents=True)
    env.pending_file.write_text("{not json", encoding="utf-8")
    fresh = env.manager()
    assert fresh.restore({PARENT: env.parent_task()}, set()) == []
    assert not fresh.is_pending(PARENT)


@pytest.mark.parametrize("payload", [
    [], {"children": "x", "metrics": {}}, {"children": ["a"], "metrics": []},
    {"children": ["a"], "metrics": {"uuid": "p"}},
    {"children": ["a"], "metrics": {"uuid": "p", "wall_time_sec": 1, "status": "s",
                                    "started_at": 1, "finished_at": 2,
                                    "failure_class": "NOPE"}},
])
def test_restore_skips_invalid_payload(env, payload):
    env.pending_file.parent.mkdir(parents=True)
    env.pending_file.write_text(json.dumps(payload), encoding="utf-8")
    fresh = env.manager()
    assert fresh.restore({PARENT: env.parent_task()}, set()) == []
    assert not fresh.is_pending(PARENT)


def test_join_keeps_parent_open_when_terminal_record_fails(env):
    class Failing(RecordingHooks):
        def on_task_success(self, uuid, task, metrics):
            audit = env.tmp_path / "audit.jsonl"
            audit.unlink(missing_ok=True)
            audit.mkdir()
            AuditHooks(audit).on_task_success(uuid, task, metrics)

    env.hooks = Failing()
    mgr = _spawn_two(env)
    done = {_uuid("a"), _uuid("b")}
    with pytest.raises(AuditWriteError):
        mgr.check_completions(done, set(done))
    assert PARENT not in load_done_from_dir(env.done_dir)
