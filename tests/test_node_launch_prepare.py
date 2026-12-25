"""NodeLaunch.prepare, abort, started and refresh with a fake ssh executable."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from ghdag.dag import Task
from ghdag.dag._node_groups import NodeGroups
from ghdag.dag._node_launch import NodeLaunch
from ghdag.dag._node_state import NodeState
from ghdag.dag._nodes import NodesFile
from ghdag.dag._process_host import SshProcessHost
from ghdag.dag.launch_gates import LaunchPlan
from ghdag.dag.redo_manager import RedoLaunch
from ghdag.quota import QuotaGate

FAKE_SSH = """#!/bin/bash
d="$FAKE_SSH_DIR"
n=$(cat "$d/count" 2>/dev/null || echo 0)
echo $((n+1)) > "$d/count"
printf '%s\\n' "$@" > "$d/argv.$n"
cat > "$d/stdin.$n"
if [ -n "$FAKE_SSH_ERR" ]; then printf '%s' "$FAKE_SSH_ERR" >&2; fi
exit "${FAKE_SSH_RC:-0}"
"""


class Calls:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def count(self) -> int:
        return len(list(self.dir.glob("argv.*")))

    def argv(self, n: int) -> str:
        return (self.dir / f"argv.{n}").read_text()

    def stdin(self, n: int) -> bytes:
        return (self.dir / f"stdin.{n}").read_bytes()


@pytest.fixture
def ssh(tmp_path, monkeypatch) -> Calls:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ssh"
    script.write_text(FAKE_SSH)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    calls = tmp_path / "calls"
    calls.mkdir()
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_SSH_DIR", str(calls))
    monkeypatch.setenv("FAKE_SSH_RC", "0")
    monkeypatch.setenv("FAKE_SSH_ERR", "")
    monkeypatch.setenv("TMPDIR", str(tmp))
    monkeypatch.setattr("tempfile.tempdir", None)
    return Calls(calls)


def _write_nodes(path: Path, names: list[str]) -> None:
    nodes = [
        {"name": n, "ssh": "h", "workdir": "/w", "labels": {"x": 1}} for n in names
    ]
    path.write_text(json.dumps({"nodes": nodes}), encoding="utf-8")


class Env:
    pass


@pytest.fixture
def env(tmp_path, ssh) -> Env:
    e = Env()
    e.nodes_path = tmp_path / "nodes.yaml"
    _write_nodes(e.nodes_path, ["r"])
    e.nodes_file = NodesFile(e.nodes_path)
    e.hosts = {n.name: SshProcessHost(n) for n in e.nodes_file.nodes}
    e.groups = NodeGroups(tmp_path / "node-groups.json", lambda: 1_700_000_000.0)
    e.audit = tmp_path / "audit.jsonl"
    e.state = NodeState(tmp_path, lambda: 1_700_000_000.0, audit_path=e.audit)
    gate = QuotaGate(tmp_path / "quota-gate.json", audit_path=e.audit)
    e.launch = NodeLaunch(
        nodes_file=e.nodes_file,
        node_hosts=e.hosts,
        node_groups=e.groups,
        node_state=e.state,
        audit_path=e.audit,
        quota_gate_holder=[gate],
    )
    e.base = tmp_path / "base"
    e.base.mkdir()
    return e


def _plan(base, group=None) -> LaunchPlan:
    return LaunchPlan(
        cwd=str(base), engine="shell", busy_counts={}, node="r", node_group=group
    )


def _task(command: str, group=None) -> Task:
    ann = {"node_group": group, "node_label": "x"} if group else {}
    return Task(uuid="u", command=command, depends=[], annotations=ann)


def test_remote_delivery_rewrites_command_and_pushes_files(env, ssh):
    order = env.base / "order.md"
    order.write_text("do it")
    dep = env.base / "dep.txt"
    dep.write_text("dep body")
    reason = env.base / "reason.txt"
    reason.write_text("why")
    task = _task(f"sh run.sh {order}", group="g")
    prep = env.launch.prepare(
        "u",
        task,
        _plan(env.base, "g"),
        deps=[Task(uuid="d", command="true", depends=[], annotations={}, result_path=str(dep))],
        cwd=str(env.base),
        redo=RedoLaunch(2, str(reason), None),
    )
    assert prep.outcome == "proceed"
    assert prep.node == "r"
    assert prep.command.split()[-1] == "order.md"
    assert prep.redo_env["GHDAG_REDO_REASON_PATH"] == "reason.txt"
    assert ssh.count() == 1
    assert "h" in ssh.argv(0).splitlines()
    assert "/w" in ssh.argv(0)
    pushed = ssh.stdin(0)
    for rel, body in (("order.md", b"do it"), ("dep.txt", b"dep body"), ("reason.txt", b"why")):
        assert rel.encode() in pushed
        assert body in pushed
    env.launch.started("u", task, prep, task.command)
    ctx = env.launch.pop_launch_ctx("u")
    assert ctx == (task.command, "g")


def test_order_file_outside_base_fails_without_ssh(env, ssh, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("x")
    prep = env.launch.prepare(
        "u", _task(f"sh run.sh {outside}"), _plan(env.base), deps=[], cwd=str(env.base)
    )
    assert prep.outcome == "fail"
    assert str(outside) in prep.message
    assert "node r" in prep.message
    assert ssh.count() == 0


def _order(env) -> Task:
    order = env.base / "order.md"
    order.write_text("do it")
    return _task(f"sh run.sh {order}", group="g")


def test_unreachable_node_requeues_and_drops_new_group(env, ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_RC", "255")
    monkeypatch.setenv("FAKE_SSH_ERR", "ssh: down")
    prep = env.launch.prepare(
        "u", _order(env), _plan(env.base, "g"), deps=[], cwd=str(env.base)
    )
    assert prep.outcome == "requeue"
    assert "r" in env.state.excluded()
    assert env.groups.lookup("g") is None


def test_unreachable_node_keeps_group_bound_before(env, ssh, monkeypatch):
    env.groups.acquire("g", "r", "x")
    monkeypatch.setenv("FAKE_SSH_RC", "255")
    monkeypatch.setenv("FAKE_SSH_ERR", "ssh: down")
    prep = env.launch.prepare(
        "u", _order(env), _plan(env.base, "g"), deps=[], cwd=str(env.base)
    )
    assert prep.outcome == "requeue"
    assert env.groups.lookup("g") is not None


def test_ssh_failure_other_than_unreachable_fails(env, ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_RC", "1")
    prep = env.launch.prepare(
        "u", _order(env), _plan(env.base, "g"), deps=[], cwd=str(env.base)
    )
    assert prep.outcome == "fail"
    assert "1" in prep.message
    assert "r" not in env.state.excluded()


def test_abort_releases_delivered_files(env, ssh):
    prep = env.launch.prepare(
        "u", _order(env), _plan(env.base), deps=[], cwd=str(env.base)
    )
    assert prep.outcome == "proceed"
    env.launch.abort("u", prep)
    assert ssh.count() == 2
    assert "order.md" in ssh.argv(1)


def test_refresh_adds_host_for_new_remote_node(env):
    _write_nodes(env.nodes_path, ["r", "r2"])
    st = env.nodes_path.stat()
    os.utime(env.nodes_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    env.launch.refresh()
    assert set(env.hosts) == {"r", "r2"}


def test_refresh_survives_invalid_file_and_audits_it(env):
    env.nodes_path.write_text("nodes: 3", encoding="utf-8")
    env.launch.refresh()
    records = [json.loads(line) for line in env.audit.read_text().splitlines()]
    assert [r["event_type"] for r in records].count("nodes_reload_failed") == 1
    assert set(env.hosts) == {"r"}
