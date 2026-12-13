"""NodeGroups persistence and release."""

from __future__ import annotations

from pathlib import Path

from ghdag.dag._node_groups import NODE_GROUP_TTL_SEC, NodeGroups
from ghdag.dag.models import Task


def _task(
    uuid: str,
    *,
    group: str | None = None,
    label: str | None = None,
) -> Task:
    annotations: dict[str, str] = {}
    if group is not None:
        annotations["node_group"] = group
    if label is not None:
        annotations["node_label"] = label
    return Task(uuid=uuid, command="echo", annotations=annotations)


def test_release_group_without_loaded_tasks(tmp_path: Path) -> None:
    """Refs #9929 AC1."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, now_fn=lambda: 1.0)
    groups.acquire("g", "n1", "impl")
    assert groups.release_finished({}, set()) == ["g"]
    assert groups.held_slots() == {}
    binding = groups.lookup("g")
    assert binding is not None
    assert binding.node == "n1"
    assert binding.holding is False


def test_acquire_binds_group_to_first_node(tmp_path: Path) -> None:
    """AC1."""
    path = tmp_path / "node-groups.json"
    now = 1000.0
    groups = NodeGroups(path, now_fn=lambda: now)
    groups.acquire("g", "n1", "impl")
    binding = groups.lookup("g")
    assert binding is not None
    assert binding.node == "n1"
    assert binding.label == "impl"
    assert binding.holding is True


def test_release_waits_for_pending_tasks(tmp_path: Path) -> None:
    """AC3."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, now_fn=lambda: 1.0)
    groups.acquire("g", "n1", "impl")
    tasks = {
        "a": _task("a", group="g", label="impl"),
        "b": _task("b", group="g", label="impl"),
        "c": _task("c", group="g", label="impl"),
    }
    assert groups.release_finished(tasks, {"a"}) == []
    assert groups.lookup("g") is not None
    assert groups.lookup("g").holding is True
    assert groups.release_finished(tasks, {"a", "b", "c"}) == ["g"]
    assert groups.lookup("g") is not None
    assert groups.lookup("g").holding is False
    assert groups.held_slots() == {}


def test_rebind_after_release_uses_same_node(tmp_path: Path) -> None:
    """AC4."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, now_fn=lambda: 1.0)
    groups.acquire("g", "n1", "impl")
    tasks = {"a": _task("a", group="g", label="impl")}
    groups.release_finished(tasks, {"a"})
    binding = groups.lookup("g")
    assert binding is not None
    assert binding.node == "n1"
    assert binding.holding is False


def test_binding_survives_reload(tmp_path: Path) -> None:
    """AC6."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, now_fn=lambda: 42.0)
    groups.acquire("g", "n1", "impl")
    reloaded = NodeGroups(path, now_fn=lambda: 42.0)
    binding = reloaded.lookup("g")
    assert binding is not None
    assert binding.node == "n1"
    assert binding.holding is True


def test_released_binding_expires_after_ttl(tmp_path: Path) -> None:
    """AC7."""
    t = 1000.0
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, now_fn=lambda: t)
    groups.acquire("g", "n1", "impl")
    tasks = {"a": _task("a", group="g", label="impl")}
    groups.release_finished(tasks, {"a"})
    assert groups.lookup("g") is not None

    t += NODE_GROUP_TTL_SEC + 1
    groups.release_finished(tasks, set())
    assert groups.lookup("g") is None

    groups.acquire("h", "n2", "impl")
    holding_groups = NodeGroups(path, now_fn=lambda: t)
    holding_groups.acquire("h", "n2", "impl")
    still_holding_tasks = {
        "x": _task("x", group="h", label="impl"),
    }
    t += NODE_GROUP_TTL_SEC + 1
    holding_groups.release_finished(still_holding_tasks, set())
    assert holding_groups.lookup("h") is not None
    assert holding_groups.lookup("h").holding is True


def test_discard_removes_binding(tmp_path: Path) -> None:
    """Refs #9392 AC12."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, now_fn=lambda: 1.0)
    groups.acquire("g", "n1", "impl")
    groups.discard("g")
    assert groups.lookup("g") is None
    assert groups.held_slots() == {}


def test_waiting_slots_counts_released_group_with_startable_work(tmp_path: Path) -> None:
    """Refs #9874 AC5."""
    path = tmp_path / "node-groups.json"
    groups = NodeGroups(path, now_fn=lambda: 1.0)
    groups.acquire("g", "n1", "impl")
    groups.release_finished(
        {"prev": _task("prev", group="g", label="impl")},
        {"prev"},
    )
    assert groups.lookup("g") is not None
    assert groups.lookup("g").holding is False

    tasks = {
        "retry": _task("retry", group="g", label="impl"),
        "blocked": Task(
            uuid="blocked",
            command="echo",
            depends=["missing"],
            annotations={"node_group": "blocked-g", "node_label": "impl"},
        ),
        "hold": _task("hold", group="hold", label="impl"),
        "fin": _task("fin", group="fin-g", label="impl"),
    }
    groups.acquire("blocked-g", "n4", "impl")
    groups.release_finished(
        {"blk-prev": _task("blk-prev", group="blocked-g", label="impl")},
        {"blk-prev"},
    )
    assert groups.lookup("blocked-g").holding is False
    groups.acquire("hold", "n2", "impl")
    groups.acquire("fin-g", "n3", "impl")
    groups.release_finished(tasks, {"fin"})
    assert groups.lookup("fin-g").holding is False
    groups.update_startable(tasks, {"fin"})
    assert groups.waiting_slots() == {"n1": {"impl": 1}}

    groups.acquire("g", "n1", "impl")
    groups.update_startable(tasks, {"fin"})
    assert groups.waiting_slots() == {}
