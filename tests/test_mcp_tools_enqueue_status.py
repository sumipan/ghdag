"""Behavior tests for ``ghdag_enqueue`` and ``ghdag_status`` via the MCP registry."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from ghdag.config.env import resolve_runtime_paths
from ghdag.core.engine_spec import ENGINE_SPECS, InputMode
from ghdag.core.exceptions import ConfigError
from ghdag.core.vocabulary import DONE_SUCCESS
from ghdag.mcp.tools import MAX_READ_BYTES, McpRuntime, McpToolRegistry
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue

SHELL = next(n for n, s in ENGINE_SPECS.items() if s.input_mode is InputMode.ARGV)
LLM = next(n for n, s in ENGINE_SPECS.items() if s.input_mode is not InputMode.ARGV)


class _Env:
    def __init__(self, tmp_path: Path) -> None:
        self.exec_jsonl = tmp_path / "q" / "exec.jsonl"
        self.exec_jsonl.parent.mkdir(parents=True, exist_ok=True)
        self.paths = resolve_runtime_paths(self.exec_jsonl)
        queue = TaskQueue(
            state_dir=tmp_path / "state",
            exec_jsonl_path=self.exec_jsonl,
            order_builder=InlineOrderBuilder(),
            queue_dir=str(self.paths.queue_dir),
        )
        runtime = McpRuntime(
            task_queue=queue,
            queue_dir=str(self.paths.queue_dir),
            done_dir=self.paths.done_dir,
            running_dir=self.paths.running_dir,
            repo_root=tmp_path,
        )
        self.registry = McpToolRegistry(runtime)

    def enqueue(self, steps: Any) -> dict[str, Any]:
        return self.registry.call_tool("ghdag_enqueue", {"steps": steps})

    def status(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.registry.call_tool("ghdag_status", args)

    def lines(self) -> list[dict[str, Any]]:
        if not self.exec_jsonl.exists():
            return []
        text = self.exec_jsonl.read_text(encoding="utf-8")
        return [json.loads(x) for x in text.splitlines() if x.strip()]


@pytest.fixture
def env(tmp_path: Path) -> _Env:
    return _Env(tmp_path)


def _shell(**kw: Any) -> dict[str, Any]:
    return {"engine": SHELL, "command": "echo hi", **kw}


def _llm(**kw: Any) -> dict[str, Any]:
    return {"engine": LLM, "prompt": "hello", **kw}


def _code(exc: pytest.ExceptionInfo[ConfigError]) -> str:
    return exc.value.code


# 1. enqueue writes lines


def test_enqueue_maps_ids_to_uuids_and_resolves_depends(env: _Env) -> None:
    reply = env.enqueue([_shell(id="a"), _llm(id="b", depends=["a"])])
    assert set(reply["uuids"]) == {"a", "b"}
    by_step = {x["annotations"]["step_name"]: x for x in env.lines()}
    assert len(env.lines()) == 2
    for sid, uid in reply["uuids"].items():
        assert by_step[sid]["uuid"] == uid
    assert by_step["b"]["depends"] == [reply["uuids"]["a"]]


def test_enqueue_marks_lines_with_source(env: _Env) -> None:
    env.enqueue([_shell(id="a"), _llm(id="b")])
    lines = env.lines()
    assert len(lines) == 2
    assert all(x["annotations"]["_source"] == "mcp" for x in lines)


def test_enqueue_assigns_default_step_ids(env: _Env) -> None:
    reply = env.enqueue([_shell(), _shell()])
    assert set(reply["uuids"]) == {"step-1", "step-2"}


# 2. steps input errors


def _too_many() -> list[dict[str, Any]]:
    steps = []
    for i in range(21):
        steps.append(_shell(id=f"s{i}"))
    return steps


@pytest.mark.parametrize(
    "steps",
    [
        "not-a-list",
        [],
        _too_many(),
        [_shell(id="dup"), _shell(id="dup")],
    ],
    ids=["string", "empty", "too-many", "duplicate-id"],
)
def test_enqueue_rejects_bad_steps(env: _Env, steps: Any) -> None:
    with pytest.raises(ConfigError) as exc:
        env.enqueue(steps)
    assert _code(exc) == "MCP_ARGUMENT_INVALID"
    assert env.lines() == []


def test_duplicate_id_hint_names_the_id(env: _Env) -> None:
    with pytest.raises(ConfigError) as exc:
        env.enqueue([_shell(id="dup-id"), _shell(id="dup-id")])
    assert "dup-id" in str(exc.value) + str(exc.value.hint)


# 3. unknown engine


def test_unknown_engine(env: _Env) -> None:
    name = uuid.uuid4().hex
    with pytest.raises(ConfigError) as exc:
        env.enqueue([{"engine": name, "prompt": "x"}])
    assert _code(exc) == "ENGINE_UNKNOWN"
    for key in ENGINE_SPECS:
        assert key in exc.value.hint


# 4. prompt/command vs input mode


@pytest.mark.parametrize(
    "step",
    [
        {"engine": SHELL, "prompt": "p"},
        {"engine": SHELL},
        {"engine": LLM, "command": "c"},
        {"engine": LLM},
        {"engine": SHELL, "prompt": "p", "command": "c"},
        {"engine": LLM, "prompt": "p", "command": "c"},
    ],
    ids=[
        "shell-prompt",
        "shell-neither",
        "llm-command",
        "llm-neither",
        "shell-both",
        "llm-both",
    ],
)
def test_enqueue_rejects_wrong_body(env: _Env, step: dict[str, Any]) -> None:
    with pytest.raises(ConfigError) as exc:
        env.enqueue([step])
    assert _code(exc) == "MCP_ARGUMENT_INVALID"


# 5. dependency errors


def test_unknown_dependency(env: _Env) -> None:
    with pytest.raises(ConfigError) as exc:
        env.enqueue([_shell(id="a", depends=["missing"])])
    assert _code(exc) == "STEP_DEPENDENCY_UNKNOWN"
    assert env.lines() == []


def test_dependency_cycle(env: _Env) -> None:
    with pytest.raises(ConfigError) as exc:
        env.enqueue([_shell(id="a", depends=["b"]), _shell(id="b", depends=["a"])])
    assert _code(exc) == "STEP_DEPENDENCY_CYCLE"
    assert env.lines() == []


# 6. status scoping


def test_status_by_uuids(env: _Env) -> None:
    reply = env.enqueue([_shell(id="a"), _llm(id="b")])
    ids = [reply["uuids"]["b"], reply["uuids"]["a"]]
    tasks = env.status({"uuids": ids})["tasks"]
    by_uuid = {x["uuid"]: x for x in env.lines()}
    assert [t["uuid"] for t in tasks] == ids
    for t in tasks:
        assert t["status"] == "pending"
        assert t["result_path"] == by_uuid[t["uuid"]]["result_path"]


def test_status_by_issue_on_empty_queue(env: _Env) -> None:
    reply = env.status({"issue": 1, "handler": "h", "workflow": "w"})
    for key in ("generation", "running", "orphan_uuids", "steps", "running_tasks"):
        assert key in reply
    assert reply["steps"] == []


@pytest.mark.parametrize(
    "args",
    [
        {"uuids": ["x"], "issue": 1, "handler": "h", "workflow": "w"},
        {},
        {"include_result": True, "issue": 1, "handler": "h", "workflow": "w"},
    ],
    ids=["both", "neither", "include-result-with-issue"],
)
def test_status_rejects_bad_scope(env: _Env, args: dict[str, Any]) -> None:
    with pytest.raises(ConfigError) as exc:
        env.status(args)
    assert _code(exc) == "MCP_ARGUMENT_INVALID"


# 7. include_result


def _enqueue_one(env: _Env, tmp_path: Path) -> tuple[str, Path]:
    uid = env.enqueue([_shell(id="a")])["uuids"]["a"]
    rp = Path(env.lines()[0]["result_path"])
    target = rp if rp.is_absolute() else tmp_path / rp
    target.parent.mkdir(parents=True, exist_ok=True)
    return uid, target


def _finish(env: _Env, uid: str) -> None:
    env.paths.done_dir.mkdir(parents=True, exist_ok=True)
    (env.paths.done_dir / uid).write_text(f"{DONE_SUCCESS}\n", encoding="utf-8")


def _task(env: _Env, uid: str) -> dict[str, Any]:
    return env.status({"uuids": [uid], "include_result": True})["tasks"][0]


def test_include_result_short(env: _Env, tmp_path: Path) -> None:
    uid, target = _enqueue_one(env, tmp_path)
    target.write_text("result body", encoding="utf-8")
    _finish(env, uid)
    task = _task(env, uid)
    assert task["status"] == "success"
    assert task["result"] == "result body"
    assert task["result_truncated"] is False
    assert task["result_reason"] is None


def test_include_result_truncated(env: _Env, tmp_path: Path) -> None:
    uid, target = _enqueue_one(env, tmp_path)
    target.write_bytes(b"x" * (MAX_READ_BYTES + 1))
    _finish(env, uid)
    task = _task(env, uid)
    assert len(task["result"]) == MAX_READ_BYTES
    assert task["result_truncated"] is True


def test_include_result_missing_file(env: _Env, tmp_path: Path) -> None:
    uid, _ = _enqueue_one(env, tmp_path)
    _finish(env, uid)
    task = _task(env, uid)
    assert task["result"] is None
    assert task["result_reason"] == "not_found"


def test_include_result_pending(env: _Env, tmp_path: Path) -> None:
    uid, _ = _enqueue_one(env, tmp_path)
    task = _task(env, uid)
    assert task["result"] is None
    assert task["result_reason"] == "not_finished"


def test_status_by_uuids_skips_broken_line(env: _Env) -> None:
    u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
    recs = [
        {"uuid": u1, "result_path": "out/one.md"},
        {"uuid": u2, "result_path": "out/two.md"},
    ]
    env.exec_jsonl.write_text(
        json.dumps(recs[0]) + "\n{not json\n" + json.dumps(recs[1]) + "\n",
        encoding="utf-8",
    )
    tasks = env.status({"uuids": [u1, u2]})["tasks"]
    assert [t["result_path"] for t in tasks] == ["out/one.md", "out/two.md"]


# requested_by


def _audit_records(env: _Env) -> list[dict[str, Any]]:
    path = env.exec_jsonl.parent / "audit.jsonl"
    text = path.read_text(encoding="utf-8")
    return [json.loads(x) for x in text.splitlines() if x.strip()]


def _enqueue_requested_by(env: _Env, **extra: Any) -> None:
    env.registry.call_tool("ghdag_enqueue", {"steps": [_shell()], **extra})


def test_requested_by_is_recorded(env: _Env) -> None:
    _enqueue_requested_by(env, requested_by="alice")
    (rec,) = [r for r in _audit_records(env) if r["event_type"] == "task_enqueued"]
    assert rec["requested_by"] == "alice"


@pytest.mark.parametrize("extra", [{}, {"requested_by": ""}])
def test_requested_by_missing_or_empty_is_unknown(env: _Env, extra: dict[str, Any]) -> None:
    _enqueue_requested_by(env, **extra)
    (rec,) = [r for r in _audit_records(env) if r["event_type"] == "task_enqueued"]
    assert rec["requested_by"] == "unknown"


def test_requested_by_must_be_string(env: _Env) -> None:
    with pytest.raises(ConfigError) as exc:
        _enqueue_requested_by(env, requested_by=123)
    assert _code(exc) == "MCP_ARGUMENT_INVALID"
    assert env.lines() == []


def test_requested_by_is_redacted(env: _Env) -> None:
    token = "ghp_" + "a" * 36
    _enqueue_requested_by(env, requested_by=f"alice {token}")
    (rec,) = [r for r in _audit_records(env) if r["event_type"] == "task_enqueued"]
    assert token not in rec["requested_by"]


def test_enqueue_schema_has_requested_by() -> None:
    from ghdag.mcp.tools import _enqueue_schema

    schema = _enqueue_schema()
    assert schema["properties"]["requested_by"]["type"] == "string"
    assert "requested_by" not in schema.get("required", [])


def _order_text(env: _Env) -> str:
    queue_dir = Path(env.paths.queue_dir)
    text = "\n".join(p.read_text(encoding="utf-8") for p in sorted(queue_dir.rglob("*.md")))
    return text


def test_shell_body_kept_as_sent(env: _Env) -> None:
    body = "ts=$(date); echo $$ $ts"
    env.enqueue([_shell(command=body)])
    assert body in _order_text(env)


def test_llm_prompt_kept_as_sent(env: _Env) -> None:
    prompt = "cost $5 and $$ and $ts"
    env.enqueue([_llm(prompt=prompt)])
    assert prompt in _order_text(env)
