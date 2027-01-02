"""Tests for RedoManager: redo_spec, can_redo, rewind, launch_info, redo_command, recover."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ghdag.core.vocabulary import FANOUT_SEPARATOR
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.redo_manager import RedoLaunch, RedoManager, redo_spec
from ghdag.io.redo_state import read_state, state_dir, write_state

REDO = {"redo": {"max": 2, "range": ["a", "b"]}}


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.queue = tmp_path / "jobs"
        self.done = self.queue / "done"
        self.done.mkdir(parents=True)
        self.exec_jsonl = self.queue / "exec.jsonl"
        self.audit = self.queue / "audit.jsonl"
        self.state = state_dir(self.queue)
        self.records: list[dict] = []
        cfg = DagConfig(
            exec_jsonl_path=self.exec_jsonl, exec_done_dir=self.done, cwd=tmp_path, timezone="UTC"
        )
        self.mgr = RedoManager(cfg, self.audit)

    def res(self, name: str) -> Path:
        return self.root / f"{name}.out"

    def add(self, uuid: str, annotations: dict | None = None, result: bool = True, done: bool = True) -> None:
        rec = {"uuid": uuid, "command": "true", "result_path": str(self.res(uuid))}
        if annotations is not None:
            rec["annotations"] = annotations
        self.records.append(rec)
        self.exec_jsonl.write_text("".join(json.dumps(r) + "\n" for r in self.records), encoding="utf-8")
        if result:
            self.res(uuid).write_text(f"old-{uuid}", encoding="utf-8")
        if done:
            (self.done / uuid).touch()

    def task(self, uuid: str = "c", annotations: dict | None = None) -> Task:
        return Task(uuid=uuid, command="true", annotations=REDO if annotations is None else annotations,
                    result_path=str(self.res(uuid)))

    def archives(self, uuid: str) -> list[Path]:
        return list(self.root.glob(f"{uuid}.out.prev-*"))

    def basic(self) -> None:
        self.add("a")
        self.add("b")
        self.add("c", REDO)


@pytest.fixture
def env(tmp_path, monkeypatch) -> Env:
    for k in ("GHDAG_REDO_ATTEMPT", "GHDAG_REDO_REASON_PATH", "GHDAG_REDO_PREVIOUS_RESULT"):
        monkeypatch.delenv(k, raising=False)
    return Env(tmp_path)


# 1. redo_spec


def test_redo_spec_valid_lowercases_range():
    assert redo_spec({"redo": {"max": 2, "range": ["A", "b"]}}) == (2, ["a", "b"])


@pytest.mark.parametrize(
    "ann",
    [
        {},
        {"redo": "x"},
        {"redo": {"max": 0, "range": ["a"]}},
        {"redo": {"max": -1, "range": ["a"]}},
        {"redo": {"max": True, "range": ["a"]}},
        {"redo": {"max": "2", "range": ["a"]}},
        ["redo"],
        None,
    ],
)
def test_redo_spec_invalid(ann):
    assert redo_spec(ann) is None


# 2. can_redo


def test_can_redo_without_state(env):
    env.basic()
    assert env.mgr.can_redo("c", env.task()) is True


def test_can_redo_false_after_max_used(env):
    env.basic()
    for _ in range(2):
        assert env.mgr.can_redo("c", env.task())
        env.mgr.rewind("c", env.task(), str(env.res("c")))
        env.res("c").write_text("again")
    assert read_state(env.state, "c")["used"] == 2
    assert env.mgr.can_redo("c", env.task()) is False


def test_can_redo_false_when_range_step_missing(env):
    env.add("a")
    env.add("c", REDO)
    assert env.mgr.can_redo("c", env.task()) is False


def test_can_redo_false_without_annotation(env):
    env.basic()
    assert env.mgr.can_redo("c", env.task(annotations={})) is False


# 3. rewind


def test_rewind_archives_results_and_removes_markers(env):
    env.basic()
    env.mgr.rewind("c", env.task(), str(env.res("c")))
    for u in "abc":
        assert not env.res(u).exists()
        (arch,) = env.archives(u)
        assert arch.read_text() == f"old-{u}"
        assert not (env.done / u).exists()
    state = read_state(env.state, "c")
    assert state["rewinding"] is False
    assert state["used"] == 1


def test_rewind_removes_fanout_children(env):
    env.basic()
    child = f"a{FANOUT_SEPARATOR}1"
    env.add(child, result=False)
    env.mgr.rewind("c", env.task(), str(env.res("c")))
    assert not (env.done / child).exists()
    assert child not in env.exec_jsonl.read_text()
    assert '"uuid": "a"' in env.exec_jsonl.read_text()


def test_rewind_resets_nested_check_used(env):
    nested = {"redo": {"max": 3, "range": ["a"]}}
    outer = {"redo": {"max": 2, "range": ["a", "n", "b"]}}
    env.add("a")
    env.add("n", nested)
    env.add("b")
    env.add("c", outer)
    write_state(env.state, "n", {"check": "n", "used": 2, "max": 3, "rewinding": False, "steps": {}})
    env.mgr.rewind("c", env.task(annotations=outer), str(env.res("c")))
    assert read_state(env.state, "n")["used"] == 0
    assert read_state(env.state, "c")["used"] == 1


def test_take_rewound_once(env):
    env.basic()
    assert env.mgr.take_rewound() is False
    env.mgr.rewind("c", env.task(), str(env.res("c")))
    assert env.mgr.take_rewound() is True
    assert env.mgr.take_rewound() is False


def test_rewind_without_annotation_is_noop(env):
    env.basic()
    env.mgr.rewind("c", env.task(annotations={}), str(env.res("c")))
    assert env.res("a").exists()
    assert (env.done / "a").exists()
    assert not env.state.exists()
    assert env.mgr.take_rewound() is False


# 4. launch_info


def test_launch_info_once_after_rewind(env):
    env.basic()
    env.mgr.rewind("c", env.task(), str(env.res("c")))
    info = env.mgr.launch_info("A")
    (a_arch,) = env.archives("a")
    (c_arch,) = env.archives("c")
    assert info == RedoLaunch(attempt=2, reason_path=str(c_arch), previous_result=str(a_arch))
    assert env.mgr.launch_info("a") is None


def test_launch_info_none_for_unknown_or_no_state_dir(env):
    assert env.mgr.launch_info("a") is None
    env.basic()
    env.mgr.rewind("c", env.task(), str(env.res("c")))
    assert env.mgr.launch_info("zzz") is None


def test_redo_launch_env():
    assert RedoLaunch(2, None, None).env() == {"GHDAG_REDO_ATTEMPT": "2"}
    assert RedoLaunch(3, "/r", "/p").env() == {
        "GHDAG_REDO_ATTEMPT": "3",
        "GHDAG_REDO_REASON_PATH": "/r",
        "GHDAG_REDO_PREVIOUS_RESULT": "/p",
    }


# 5. redo_command


def test_redo_command_writes_redo_instruction(env):
    instr = env.root / "instr.md"
    instr.write_bytes(b"do the thing")
    info = RedoLaunch(2, "/reason.md", "/prev.md")
    out = env.mgr.redo_command(f"claude -p < {instr}", "claude", info)
    redo = env.root / "instr-redo2.md"
    assert out == f"claude -p < {redo}"
    text = redo.read_text()
    assert text.startswith("do the thing")
    assert "attempt 2" in text
    assert "/reason.md" in text
    assert instr.read_bytes() == b"do the thing"


def test_redo_command_reads_original_for_redo_suffix(env):
    instr = env.root / "instr.md"
    instr.write_text("orig\n")
    (env.root / "instr-redo1.md").write_text("stale")
    out = env.mgr.redo_command(f"claude -p < {env.root / 'instr-redo1.md'}", "claude", RedoLaunch(3, None, None))
    assert out.endswith("instr-redo3.md")
    assert (env.root / "instr-redo3.md").read_text().startswith("orig\n")


def test_redo_command_relative_path_resolves_against_cwd(env):
    (env.root / "instr.md").write_text("x")
    out = env.mgr.redo_command("claude -p < instr.md", "claude", RedoLaunch(2, None, None))
    assert out == "claude -p < instr-redo2.md"
    assert (env.root / "instr-redo2.md").is_file()


@pytest.mark.parametrize(
    ("command", "engine"),
    [
        ("claude -p", "claude"),
        ("bash run.sh < {instr}", "shell"),
        ("claude -p < {instr}", None),
        ("claude -p < {missing}", "claude"),
    ],
)
def test_redo_command_unchanged(env, command, engine):
    instr = env.root / "instr.md"
    instr.write_text("x")
    cmd = command.format(instr=instr, missing=env.root / "nope.md")
    assert env.mgr.redo_command(cmd, engine, RedoLaunch(2, None, None)) == cmd
    assert not (env.root / "instr-redo2.md").exists()


# 6. recover


def test_recover_finishes_interrupted_rewind(env):
    env.basic()
    steps = {
        u: {
            "attempt": 2,
            "previous_result": str(env.res(u)) + ".prev-20200101T000000Z",
            "result": str(env.res(u)),
            "launch_pending": True,
        }
        for u in ("a", "b", "c")
    }
    write_state(
        env.state,
        "c",
        {"check": "c", "used": 1, "max": 2, "reason_path": steps["c"]["previous_result"], "rewinding": True, "steps": steps},
    )
    assert env.mgr.recover() == ["c"]
    for u in "abc":
        assert not env.res(u).exists()
        assert Path(steps[u]["previous_result"]).read_text() == f"old-{u}"
        assert not (env.done / u).exists()
    assert read_state(env.state, "c")["rewinding"] is False
    assert env.mgr.recover() == []


def test_recover_empty_without_state_dir(env):
    assert env.mgr.recover() == []


# 7. audit


def test_rewind_writes_audit_line(env):
    env.basic()
    env.mgr.rewind("c", env.task(), str(env.res("c")))
    (line,) = env.audit.read_text().splitlines()
    rec = json.loads(line)
    assert rec["event_type"] == "task_redo"
    assert rec["uuid"] == "c"
    assert rec["range"] == ["a", "b", "c"]


def test_redo_command_path_with_space(env):
    import subprocess

    d = env.root / "my project"
    d.mkdir()
    (d / "instr.md").write_text("hello\n")
    out = env.mgr.redo_command(f"cat < '{d / 'instr.md'}'", "claude", RedoLaunch(2, None, None))
    assert "instr-redo2.md" in out
    assert (d / "instr-redo2.md").is_file()
    res = subprocess.run(["bash", "-c", out], capture_output=True, text=True, check=True)
    assert res.stdout.startswith("hello")
