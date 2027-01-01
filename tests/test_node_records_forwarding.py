"""Forwarding of task records to hooks, and local record files."""

from __future__ import annotations

import json

import jsonschema

from ghdag.dag import Task
from ghdag.dag._node_records import (
    forward_task_records,
    local_records_path,
    read_local_records,
    records_node_name,
)
from ghdag.dag._nodes import NodeSpec
from ghdag.dag.hooks import DefaultHooks
from ghdag.schemas import load_schema


class _Hook:
    def __init__(self):
        self.calls = []

    def on_task_records(self, uuid, task, node, rows):
        self.calls.append((uuid, task, node, rows))


class _RaisingHook:
    def on_task_records(self, uuid, task, node, rows):
        raise RuntimeError("boom")


def _task():
    return Task(uuid="u", command="echo hi")


def _forward(lines, hooks, audit_path):
    task = _task()
    n = forward_task_records(
        lines, uuid="u", task=task, node="n1", hooks=hooks, audit_path=audit_path
    )
    return n, task


def test_valid_lines_forwarded(tmp_path):
    hook = _Hook()
    n, task = _forward([b'{"a": 1}', b'{"node": "other"}'], hook, tmp_path / "a.jsonl")
    assert n == 2
    [(uuid, got_task, node, rows)] = hook.calls
    assert (uuid, got_task, node) == ("u", task, "n1")
    assert rows[0]["node"] == "n1"
    assert rows[1]["node"] == "other"


def test_malformed_lines_audited(tmp_path):
    hook = _Hook()
    audit = tmp_path / "a.jsonl"
    n, _ = _forward([b"not json", b"[1]", b'{"ok": true}'], hook, audit)
    assert n == 1
    assert [c[3] for c in hook.calls] == [[{"ok": True, "node": "n1"}]]
    recs = [json.loads(x) for x in audit.read_text("utf-8").splitlines()]
    assert [r["event_type"] for r in recs] == ["node_records_invalid"]
    jsonschema.Draft202012Validator(load_schema("audit-record")).validate(recs[0])
    assert recs[0]["count"] == 2


def test_only_bad_lines_without_audit(tmp_path):
    hook = _Hook()
    n, _ = _forward([b"nope"], hook, None)
    assert n == 0
    assert hook.calls == []


def test_audit_write_failure_still_forwards(tmp_path):
    hook = _Hook()
    n, _ = _forward([b"nope", b'{"a": 1}'], hook, tmp_path)
    assert n == 1
    assert len(hook.calls) == 1


def test_hook_without_method(tmp_path):
    n, _ = _forward([b'{"a": 1}'], object(), None)
    assert n == 1


def test_raising_hook_does_not_propagate(tmp_path):
    n, _ = _forward([b'{"a": 1}'], _RaisingHook(), None)
    assert n == 1


def test_read_local_records_consumes_file(tmp_path):
    path = local_records_path(tmp_path, "u")
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"a": 1}\n\n{"b": 2}\n')
    assert read_local_records(path) == [b'{"a": 1}', b'{"b": 2}']
    assert not path.exists()
    assert read_local_records(path) == []


def _spec(name, local):
    return NodeSpec(
        name=name,
        labels=(),
        ssh="h",
        workdir="/w",
        label_limits=(),
        local=local,
    )


def test_records_node_name():
    assert records_node_name("r", []) == "r"
    specs = [_spec("remote", False), _spec("loc", True), _spec("loc2", True)]
    assert records_node_name(None, specs) == "loc"
    assert records_node_name(None, [_spec("remote", False)]) == "local"
    assert records_node_name(None, []) == "local"


def test_default_hooks_accepts_records_and_returns_valid_count(tmp_path):
    n, _ = _forward([b'{"a": 1}', b"bad"], DefaultHooks(), tmp_path / "a.jsonl")
    assert n == 1


def test_default_hooks_subclass_override_receives_records(tmp_path):
    class Hooks(DefaultHooks):
        def __init__(self):
            self.calls = []

        def on_task_records(self, uuid, task, node, records):
            self.calls.append((uuid, node, records))

    hooks = Hooks()
    n, _ = _forward([b'{"a": 1}'], hooks, tmp_path / "a.jsonl")
    assert n == 1
    assert hooks.calls == [("u", "n1", [{"a": 1, "node": "n1"}])]


def test_hooks_without_method_cause_no_error(tmp_path):
    n, _ = _forward([b'{"a": 1}'], object(), tmp_path / "a.jsonl")
    assert n == 1
