"""Tests for NodeLaunch — node steps around a task launch."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from ghdag.dag._node_groups import NodeGroups
from ghdag.dag._node_launch import NodeLaunch
from ghdag.dag._node_state import NodeState
from ghdag.dag._nodes import NodeSpec
from ghdag.dag._process_host import PushError, SshProcessHost, build_ssh_argv
from ghdag.dag.launch_gates import LaunchPlan
from ghdag.dag.models import Task
from ghdag.dag.redo_manager import RedoLaunch
from ghdag.quota import QuotaGate

_NODE = NodeSpec(
    name="build-1",
    labels=("linux",),
    ssh="build-1",
    workdir="/srv/w",
    label_limits=(("linux", 1),),
)


class _RecordingHost(SshProcessHost):
    def __init__(
        self, push_result: PushError | None = None, deliver_to: Path | None = None,
    ) -> None:
        super().__init__(_NODE)
        self.push_result = push_result
        self.deliver_to = deliver_to
        self.pushed: list[str] = []
        self.released: list[str] = []

    def push_inputs(self, uuid, files):  # type: ignore[override]
        self.pushed.append(uuid)
        if self.deliver_to is not None:
            for src, rel in files:
                dest = self.deliver_to / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
        return self.push_result

    def release_inputs(self, uuid: str) -> None:
        self.released.append(uuid)


@pytest.fixture
def clock() -> list[float]:
    return [1_000.0]


def _make(
    tmp_path: Path, host: SshProcessHost, clock: list[float],
) -> tuple[NodeLaunch, NodeGroups, NodeState]:
    groups = NodeGroups(tmp_path / "node-groups.json", lambda: clock[0])
    state = NodeState(
        tmp_path, now_fn=lambda: clock[0], audit_path=tmp_path / "audit.jsonl",
    )
    holder = [QuotaGate(tmp_path / "quota-gate.json")]
    launch = NodeLaunch(
        nodes_file=None,
        node_hosts={_NODE.name: host},
        node_groups=groups,
        node_state=state,
        audit_path=tmp_path / "audit.jsonl",
        quota_gate_holder=holder,
    )
    return launch, groups, state


def _plan(
    cwd: Path, *, group: str | None = None, engine: str | None = None,
) -> LaunchPlan:
    return LaunchPlan(
        cwd=str(cwd),
        engine=engine,
        busy_counts={},
        node=_NODE.name,
        node_group=group,
    )


def test_prepare_returns_fail_when_input_cannot_be_delivered(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9416 AC6."""
    host = _RecordingHost()
    launch, _groups, _state = _make(tmp_path, host, clock)
    missing = tmp_path / "queue" / "a-result.md"
    dep = Task(uuid="a", command=":", result_path=str(missing))
    task = Task(
        uuid="b",
        command=f"bash {missing}",
        engine="shell",
        annotations={"node_label": "linux"},
    )

    prep = launch.prepare(
        "b", task, _plan(tmp_path, engine="shell"), [dep], str(tmp_path),
    )

    assert prep.outcome == "fail"
    assert prep.message is not None
    assert prep.message.startswith("cannot deliver ")
    assert host.pushed == []


def test_prepare_returns_requeue_and_marks_unreachable_on_connection_failure(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9416 AC7."""
    host = _RecordingHost(
        PushError(
            message="cannot deliver x to node build-1: ssh exited 255: refused",
            unreachable=True,
        ),
    )
    launch, groups, state = _make(tmp_path, host, clock)
    dep_file = tmp_path / "dep-result.md"
    dep_file.write_text("payload\n", encoding="utf-8")
    dep = Task(uuid="a", command=":", result_path=str(dep_file))
    task = Task(
        uuid="b",
        command="echo hi",
        annotations={"node_label": "linux", "node_group": "G"},
    )

    prep = launch.prepare("b", task, _plan(tmp_path, group="G"), [dep], str(tmp_path))

    assert prep.outcome == "requeue"
    assert _NODE.name in state.excluded()
    assert groups.lookup("G") is None


def test_prepare_returns_fail_when_push_fails_without_connection_loss(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9416."""
    host = _RecordingHost(
        PushError(message="cannot deliver x to node build-1: ssh exited 1",
                  unreachable=False),
    )
    launch, _groups, state = _make(tmp_path, host, clock)
    dep_file = tmp_path / "dep-result.md"
    dep_file.write_text("payload\n", encoding="utf-8")
    dep = Task(uuid="a", command=":", result_path=str(dep_file))
    task = Task(uuid="b", command="echo hi", annotations={"node_label": "linux"})

    prep = launch.prepare("b", task, _plan(tmp_path), [dep], str(tmp_path))

    assert prep.outcome == "fail"
    assert prep.message == "cannot deliver x to node build-1: ssh exited 1"
    assert _NODE.name not in state.excluded()


def test_started_acquires_group_only_after_spawn(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9416 AC8."""
    host = _RecordingHost()
    launch, groups, _state = _make(tmp_path, host, clock)
    first = Task(
        uuid="g1",
        command="echo one",
        annotations={"node_label": "linux", "node_group": "G"},
    )

    prep = launch.prepare("g1", first, _plan(tmp_path, group="G"), [], str(tmp_path))
    assert prep.outcome == "proceed"
    assert groups.lookup("G") is None

    launch.started("g1", first, prep, first.command)
    binding = groups.lookup("G")
    assert binding is not None
    assert binding.node == _NODE.name

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other_launch, other_groups, _ = _make(other_dir, _RecordingHost(), clock)
    second = Task(
        uuid="g2",
        command="echo two",
        annotations={"node_label": "linux", "node_group": "G"},
    )
    prep2 = other_launch.prepare(
        "g2", second, _plan(other_dir, group="G"), [], str(other_dir),
    )
    other_launch.abort("g2", prep2)
    assert other_groups.lookup("G") is None


def test_abort_releases_pushed_inputs_on_remote_host(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9416."""
    host = _RecordingHost()
    launch, _groups, _state = _make(tmp_path, host, clock)
    task = Task(uuid="b", command="echo hi", annotations={"node_label": "linux"})

    prep = launch.prepare("b", task, _plan(tmp_path), [], str(tmp_path))
    launch.abort("b", prep)

    assert host.released == ["b"]


def test_launch_ctx_records_new_group_for_remote_start(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9416 — exit handling can undo a group bound by this launch."""
    host = _RecordingHost()
    launch, groups, _state = _make(tmp_path, host, clock)
    task = Task(
        uuid="g1",
        command="echo resumed",
        annotations={"node_label": "linux", "node_group": "G"},
    )
    prep = launch.prepare("g1", task, _plan(tmp_path, group="G"), [], str(tmp_path))
    launch.started("g1", task, prep, "echo original")

    ctx = launch.pop_launch_ctx("g1")
    assert ctx == ("echo original", "G")
    assert launch.pop_launch_ctx("g1") is None
    launch.discard_group("G")
    assert groups.lookup("G") is None


def test_busy_counts_skip_group_tasks_and_add_held_group_slots(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9416."""
    launch, groups, _state = _make(tmp_path, _RecordingHost(), clock)
    groups.acquire("G", "build-1", "linux")
    placed = [
        ("build-1", Task(uuid="a", command=":", annotations={"node_label": "linux"})),
        (None, Task(uuid="b", command=":", annotations={"node_label": "linux"})),
        (
            "build-1",
            Task(
                uuid="c",
                command=":",
                annotations={"node_label": "linux", "node_group": "G"},
            ),
        ),
    ]

    assert launch.busy_counts(placed) == {"build-1": {"linux": 2}}


def test_redo_reason_and_previous_result_reach_the_node_command(
    tmp_path: Path, clock: list[float],
) -> None:
    """Refs #9994 — a 2nd-attempt node step gets the reason file and previous result."""
    node_dir = tmp_path / "node"
    host = _RecordingHost(deliver_to=node_dir)
    launch, _groups, _state = _make(tmp_path, host, clock)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    reason = jobs / "check-result.md.prev-20261214T000000Z"
    reason.write_text("reason: too short\n", encoding="utf-8")
    previous = jobs / "make-result.md.prev-20261214T000000Z"
    previous.write_text("first draft\n", encoding="utf-8")
    task = Task(
        uuid="make",
        command=(
            'echo "$GHDAG_REDO_ATTEMPT"; cat "$GHDAG_REDO_REASON_PATH"; '
            'cat "$GHDAG_REDO_PREVIOUS_RESULT"'
        ),
        annotations={"node_label": "linux"},
    )

    prep = launch.prepare(
        "make", task, _plan(tmp_path), [], str(tmp_path),
        redo=RedoLaunch(2, str(reason), str(previous)),
    )

    assert prep.outcome == "proceed"
    assert prep.redo_env is not None
    node = NodeSpec("n", ("linux",), "n", str(node_dir), (("linux", 1),))
    remote = build_ssh_argv(node, "make", prep.command, None, prep.redo_env)[-1]
    run = subprocess.run(["bash", "-c", remote], capture_output=True, check=False)

    assert run.returncode == 0
    assert run.stdout.decode() == "2\nreason: too short\nfirst draft\n"
