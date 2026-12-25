"""NodeGroups persistence, release, held and waiting slots, and expiry."""

from __future__ import annotations

import json

from ghdag.dag import Task
from ghdag.dag._node_groups import NODE_GROUP_TTL_SEC, NodeGroups

START = 1_700_000_000.0


def _groups(tmp_path, now):
    return NodeGroups(tmp_path / "node-groups.json", lambda: now[0])


def _member(uuid: str, depends=None) -> Task:
    return Task(
        uuid=uuid,
        command="true",
        depends=depends or [],
        annotations={"node_group": "g", "node_label": "x"},
    )


def _entry(**over) -> dict:
    entry = {"node": "r", "label": "x", "holding": True, "last_used": START}
    entry.update(over)
    return entry


def test_first_binding_wins_and_persists(tmp_path):
    now = [START]
    first = _groups(tmp_path, now)
    first.acquire("g", "r", "x")
    first.acquire("g", "r2", "y")
    second = _groups(tmp_path, now)
    binding = second.lookup("g")
    assert binding is not None
    assert (binding.node, binding.label, binding.holding) == ("r", "x", True)


def test_unreadable_files_load_as_empty(tmp_path):
    path = tmp_path / "node-groups.json"
    for text in ("{not json", "[]", json.dumps({"groups": []})):
        path.write_text(text, encoding="utf-8")
        assert NodeGroups(path, lambda: START).lookup("g") is None


def test_only_valid_entries_are_loaded(tmp_path):
    path = tmp_path / "node-groups.json"
    path.write_text(
        json.dumps(
            {
                "groups": {
                    "bad-shape": "r",
                    "bad-node": _entry(node=5),
                    "good": _entry(),
                }
            }
        ),
        encoding="utf-8",
    )
    groups = NodeGroups(path, lambda: START)
    assert groups.lookup("bad-shape") is None
    assert groups.lookup("bad-node") is None
    good = groups.lookup("good")
    assert good is not None and good.node == "r"


def test_discard_removes_binding_from_disk(tmp_path):
    now = [START]
    groups = _groups(tmp_path, now)
    groups.acquire("g", "r", "x")
    groups.discard("g")
    groups.discard("missing")
    assert groups.lookup("g") is None
    assert _groups(tmp_path, now).lookup("g") is None


def test_release_finished_frees_slot_only_when_all_members_done(tmp_path):
    now = [START]
    groups = _groups(tmp_path, now)
    groups.acquire("g", "r", "x")
    tasks = {"u1": _member("u1"), "u2": _member("u2")}
    assert groups.release_finished(tasks, done={"u1"}) == []
    assert groups.held_slots() == {"r": {"x": 1}}
    assert groups.release_finished(tasks, done={"u1", "u2"}) == ["g"]
    assert groups.held_slots() == {}
    binding = groups.lookup("g")
    assert binding is not None and binding.holding is False


def test_waiting_slots_count_released_binding_of_startable_group(tmp_path):
    now = [START]
    groups = _groups(tmp_path, now)
    groups.acquire("g", "r", "x")
    tasks = {"u1": _member("u1"), "u2": _member("u2", depends=["u1"])}
    groups.release_finished(tasks, done={"u1", "u2"})
    groups.update_startable(tasks, done={"u1"})
    assert groups.waiting_slots() == {"r": {"x": 1}}


def test_waiting_slots_ignore_group_with_unfinished_dependency(tmp_path):
    now = [START]
    groups = _groups(tmp_path, now)
    groups.acquire("g", "r", "x")
    tasks = {"u2": _member("u2", depends=["u1"])}
    groups.release_finished(tasks, done={"u2"})
    groups.update_startable(tasks, done=set())
    assert groups.waiting_slots() == {}


def test_released_binding_expires_after_ttl(tmp_path):
    now = [START]
    groups = _groups(tmp_path, now)
    groups.acquire("g", "r", "x")
    tasks = {"u1": _member("u1")}
    groups.release_finished(tasks, done={"u1"})
    assert groups.lookup("g") is not None
    now[0] = START + NODE_GROUP_TTL_SEC + 1
    groups.release_finished(tasks, done={"u1"})
    assert groups.lookup("g") is None
    assert _groups(tmp_path, now).lookup("g") is None
