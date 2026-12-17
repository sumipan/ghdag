"""Tests for TaskLauncher remote node routing."""

from __future__ import annotations

import io
import json
import logging
import os
import shlex
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ghdag.core.vocabulary import DONE_UNKNOWN_FAILURE
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.hooks import DefaultHooks
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher
from ghdag.io.done import is_done, read_done_content


def _two_impl_nodes_yaml(tmp_path: Path) -> Path:
    node = tmp_path / "node"
    node.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "nodes-two-impl.yml"
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {impl: 1}\n"
        "    ssh: build-1\n"
        f"    workdir: {node}\n"
        "    max_parallel: 1\n"
        "  - name: build-2\n"
        "    labels: {impl: 1}\n"
        "    ssh: build-2\n"
        f"    workdir: {node}\n"
        "    max_parallel: 1\n",
        encoding="utf-8",
    )
    return path


def _two_impl_capacity_two_yaml(tmp_path: Path) -> Path:
    node = tmp_path / "node"
    node.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "nodes-two-impl-cap2.yml"
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {impl: 2}\n"
        "    ssh: build-1\n"
        f"    workdir: {node}\n"
        "    max_parallel: 2\n"
        "  - name: build-2\n"
        "    labels: {impl: 2}\n"
        "    ssh: build-2\n"
        f"    workdir: {node}\n"
        "    max_parallel: 2\n",
        encoding="utf-8",
    )
    return path


def _nodes_yaml(tmp_path: Path, *, max_parallel: int = 1) -> Path:
    node = tmp_path / "node"
    node.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {linux: 1}\n"
        "    ssh: build-1\n"
        f"    workdir: {node}\n"
        f"    max_parallel: {max_parallel}\n",
        encoding="utf-8",
    )
    return path


def _install_fake_ssh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_push: bool = False,
) -> Path:
    log_path = tmp_path / "ssh-log.txt"
    log_path.touch()
    ssh_bin = tmp_path / "ssh"
    fail_flag = "1" if fail_push else "0"
    ssh_bin.write_text(
        f"""#!/usr/bin/env bash
LOG={shlex.quote(str(log_path))}
echo "CALL $*" >> "$LOG"
if [[ "$*" == *ghdag-push* ]]; then
  if [[ "{fail_flag}" == "1" ]]; then
    exit 1
  fi
  workdir=$(printf '%s\\n' "${{@: -1}}" | awk '{{print $NF}}')
  cd "$workdir" || exit 1
  while IFS= read -r p; do
    [ -z "$p" ] && break
    case "$p" in /*|*..*) exit 1;; esac
    IFS= read -r n || exit 1
    d="${{p%/*}}"
    if [ "$d" != "$p" ]; then mkdir -p -- "$d" || exit 1; fi
    dd of="$p" bs=1 count="$n" 2>/dev/null || exit 1
  done
  exit 0
fi
last="${{@: -1}}"
exec /bin/bash -c "$last"
""",
        encoding="utf-8",
    )
    ssh_bin.chmod(ssh_bin.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(
        "PATH",
        f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    return log_path


def _node_dirs(tmp_path: Path) -> tuple[Path, Path]:
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    return ctrl, node


def _nodes_yaml_for_workdir(tmp_path: Path, node_workdir: Path, **kwargs) -> Path:
    max_parallel = kwargs.get("max_parallel", 1)
    path = tmp_path / "nodes.yml"
    path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {linux: 1}\n"
        "    ssh: build-1\n"
        f"    workdir: {node_workdir}\n"
        f"    max_parallel: {max_parallel}\n",
        encoding="utf-8",
    )
    return path


def _wait_launcher_idle(launcher: TaskLauncher, uuid: str) -> None:
    rt = launcher._running.get(uuid)
    if rt is not None:
        rt.proc.wait()
    launcher.check_completions()
    assert uuid not in launcher._running, f"task {uuid} did not finish"


def _ssh_call_count(log_path: Path) -> int:
    if not log_path.is_file():
        return 0
    return sum(1 for line in log_path.read_text(encoding="utf-8").splitlines() if line)


def _make_launcher(
    tmp_path: Path,
    *,
    nodes_path: Path | None = None,
    cwd: Path | None = None,
) -> TaskLauncher:
    done = tmp_path / "jobs" / "done"
    done.mkdir(parents=True)
    (tmp_path / "jobs" / "running").mkdir(parents=True)
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=done,
        nodes_path=nodes_path,
        cwd=cwd,
    )
    hooks = MagicMock()
    return TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )


def test_local_node_runs_in_controller_cwd_when_ssh_node_full(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9390 AC2 — local node runs when SSH capacity is full."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "remote"
    ctrl.mkdir()
    node.mkdir()
    nodes_path = tmp_path / "nodes.yml"
    nodes_path.write_text(
        "nodes:\n"
        "  - name: remote-1\n"
        "    labels: {impl: 1}\n"
        "    ssh: build-1\n"
        f"    workdir: {node}\n"
        "  - name: controller-main\n"
        "    local: true\n"
        "    labels: {impl: 1}\n",
        encoding="utf-8",
    )
    baseline_result = ctrl / "baseline-pwd.md"
    local_result = ctrl / "local-fallback-pwd.md"
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    baseline = Task(
        uuid="baseline",
        command=f"pwd > {baseline_result}",
    )
    assert launcher.launch("baseline", baseline) is True
    _wait_launcher_idle(launcher, "baseline")
    expected_pwd = baseline_result.read_text(encoding="utf-8")

    remote = Task(
        uuid="remote-task",
        command="sleep 600",
        annotations={"node_label": "impl"},
    )
    local_fallback = Task(
        uuid="local-task",
        command=f"pwd > {local_result}",
        result_path=str(local_result),
        annotations={"node_label": "impl"},
    )
    assert launcher.launch("remote-task", remote) is True
    assert launcher.launch("local-task", local_fallback) is True
    running_path = tmp_path / "jobs" / "running" / "local-task.json"
    assert running_path.is_file()
    running = json.loads(running_path.read_text(encoding="utf-8"))
    assert running["node"] == "controller-main"
    remote_rt = launcher._running["remote-task"]
    assert remote_rt.node == "remote-1"

    _wait_launcher_idle(launcher, "local-task")
    assert local_result.read_text(encoding="utf-8") == expected_pwd
    assert launcher._running["remote-task"].node == "remote-1"
    launcher._process_host.terminate_group(remote_rt.proc.pid)
    remote_rt.proc.wait()


def test_same_node_group_launches_on_bound_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1 — second group task uses first task's node."""
    _install_fake_ssh(tmp_path, monkeypatch)
    launcher = _make_launcher(tmp_path, nodes_path=_two_impl_nodes_yaml(tmp_path))
    try:
        return _same_node_group_launches_on_bound_node_body(launcher, tmp_path)
    finally:
        first = launcher._running.get("g-first")
        if first is not None:
            launcher._process_host.terminate_group(first.proc.pid)
            first.proc.wait()


def _same_node_group_launches_on_bound_node_body(
    launcher: TaskLauncher, tmp_path: Path,
) -> None:
    first = Task(
        uuid="g-first",
        command="sleep 600",
        annotations={"node_label": "impl", "node_group": "g"},
    )
    assert launcher.launch("g-first", first) is True
    first_running = json.loads(
        (tmp_path / "jobs" / "running" / "g-first.json").read_text(encoding="utf-8")
    )
    bound_node = first_running["node"]

    second = Task(
        uuid="g-second",
        command="echo two",
        annotations={"node_label": "impl", "node_group": "g"},
    )
    assert launcher.launch("g-second", second) is True
    second_running = json.loads(
        (tmp_path / "jobs" / "running" / "g-second.json").read_text(encoding="utf-8")
    )
    assert second_running["node"] == bound_node


@patch("ghdag.dag._process_host.subprocess.Popen")
def test_task_without_node_label_runs_locally(
    mock_popen: MagicMock,
    tmp_path: Path,
) -> None:
    """Refs sumipan/ghdag#7651 — tasks without node_label stay on LocalProcessHost."""
    proc = MagicMock()
    proc.pid = 99
    proc.stderr = io.BytesIO()
    proc.stdout = io.BytesIO()
    mock_popen.return_value = proc
    launcher = _make_launcher(tmp_path)
    task = Task(uuid="local-1", command="echo hi")
    assert launcher.launch("local-1", task) is True
    rt = launcher._running["local-1"]
    assert rt.node is None
    running = json.loads(
        (tmp_path / "jobs" / "running" / "local-1.json").read_text(encoding="utf-8")
    )
    assert "node" not in running


def test_task_with_missing_label_fails_with_reason(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#7651 — unknown node_label fails with diagnostic."""
    launcher = _make_launcher(tmp_path)
    result_path = tmp_path / "jobs" / "result.md"
    task = Task(
        uuid="gpu-1",
        command="echo hi",
        result_path=str(result_path),
        annotations={"node_label": "gpu"},
    )
    hooks = launcher._hooks
    assert launcher.launch("gpu-1", task) is False
    assert result_path.read_text(encoding="utf-8") == "ghdag: no node has label 'gpu'\n"
    assert read_done_content(tmp_path / "jobs" / "done", "gpu-1") == DONE_UNKNOWN_FAILURE
    hooks.on_task_failure.assert_called_once()
    args = hooks.on_task_failure.call_args[0]
    assert "gpu" in args[3]


def test_task_with_full_nodes_is_not_launched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/ghdag#7651 — full node capacity defers launch without done marker."""
    _install_fake_ssh(tmp_path, monkeypatch)
    nodes_path = _nodes_yaml(tmp_path, max_parallel=1)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path)
    try:
        return _task_with_full_nodes_body(launcher, tmp_path)
    finally:
        first = launcher._running.get("busy-1")
        if first is not None:
            launcher._process_host.terminate_group(first.proc.pid)
            first.proc.wait()


def _task_with_full_nodes_body(launcher: TaskLauncher, tmp_path: Path) -> None:
    first = Task(
        uuid="busy-1",
        command="sleep 600",
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("busy-1", first) is True
    second = Task(
        uuid="busy-2",
        command="echo two",
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("busy-2", second) is False
    assert not is_done(tmp_path / "jobs" / "done", "busy-2")


@patch("ghdag.dag._process_host.subprocess.Popen")
def test_running_file_records_node(
    mock_popen: MagicMock,
    tmp_path: Path,
) -> None:
    """Refs sumipan/ghdag#7651 — running file records node when set."""
    proc = MagicMock()
    proc.pid = 22
    proc.poll.return_value = None
    mock_popen.return_value = proc
    launcher = _make_launcher(tmp_path, nodes_path=_nodes_yaml(tmp_path))
    launcher._write_running_file(
        "rec-1",
        proc,
        Task(uuid="rec-1", command="echo"),
        None,
        node="build-1",
    )
    with_node = json.loads(
        (tmp_path / "jobs" / "running" / "rec-1.json").read_text(encoding="utf-8")
    )
    assert with_node["node"] == "build-1"
    launcher._write_running_file(
        "rec-2",
        proc,
        Task(uuid="rec-2", command="echo"),
        None,
        node=None,
    )
    without_node = json.loads(
        (tmp_path / "jobs" / "running" / "rec-2.json").read_text(encoding="utf-8")
    )
    assert "node" not in without_node


def test_adopt_unknown_node_stops_local_group_with_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refs sumipan/ghdag#7651 — unknown node in running file stops local group only."""
    launcher = _make_launcher(tmp_path)
    running = tmp_path / "jobs" / "running" / "orph-1.json"
    running.parent.mkdir(parents=True, exist_ok=True)
    running.write_text(
        json.dumps(
            {
                "pid": 77,
                "pgid": 77,
                "engine": "",
                "started_at": "2020-01-01T00:00:00+00:00",
                "interrupted_at": "2020-01-01T00:00:01+00:00",
                "node": "vanished-node",
            }
        ),
        encoding="utf-8",
    )
    tasks = {"orph-1": Task(uuid="orph-1", command="sleep 600")}
    launcher._config.kill_grace = 0
    with (
        patch.object(launcher._process_host, "group_exists", return_value=True),
        patch.object(launcher._process_host, "terminate_group") as mock_term,
        patch.object(launcher._process_host, "kill_group"),
        caplog.at_level(logging.WARNING, logger="ghdag.dag.task_launcher"),
    ):
        launcher.adopt_orphans(tasks)
    mock_term.assert_called_once_with(77)
    assert any("unknown node" in r.message and "vanished-node" in r.message for r in caplog.records)


def test_node_task_receives_dep_result_at_same_relpath(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/ghdag#9179 — dependency result files are pushed before launch."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl, node = _node_dirs(tmp_path)
    dep_file = ctrl / "queue" / "a-result.md"
    dep_file.parent.mkdir(parents=True)
    dep_file.write_text("dep-payload\n", encoding="utf-8")
    b_result = ctrl / "queue" / "b-result.md"
    nodes_path = _nodes_yaml_for_workdir(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    dep_task = Task(
        uuid="a",
        command=":",
        result_path=str(dep_file),
    )
    task_b = Task(
        uuid="b",
        command="cat queue/a-result.md",
        result_path=str(b_result),
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("b", task_b, deps=[dep_task]) is True
    _wait_launcher_idle(launcher, "b")
    assert b_result.read_text(encoding="utf-8") == "dep-payload\n"


def test_node_shell_task_runs_delivered_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/ghdag#9179 — ARGV shell orders are pushed and rewritten at launch."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl, node = _node_dirs(tmp_path)
    order_path = ctrl / "queue" / "b-order.md"
    order_path.parent.mkdir(parents=True)
    order_path.write_text("echo delivered\n", encoding="utf-8")
    command = f"bash -o pipefail {order_path}"
    nodes_path = _nodes_yaml_for_workdir(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    b_result = ctrl / "queue" / "b-result.md"
    task = Task(
        uuid="b",
        engine="shell",
        command=command,
        result_path=str(b_result),
        annotations={"node_label": "linux"},
    )
    command_before = task.command
    assert launcher.launch("b", task, deps=[]) is True
    assert (node / "queue" / "b-order.md").is_file()
    _wait_launcher_idle(launcher, "b")
    assert task.command == command_before
    assert b_result.read_text(encoding="utf-8") == "delivered\n"


def test_no_push_without_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/ghdag#9179 — push ssh runs only when inputs exist."""
    ssh_log = _install_fake_ssh(tmp_path, monkeypatch)
    ctrl, node = _node_dirs(tmp_path)
    nodes_path = _nodes_yaml_for_workdir(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    node_task = Task(
        uuid="remote-1",
        command="echo hi",
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("remote-1", node_task) is True
    _wait_launcher_idle(launcher, "remote-1")
    assert _ssh_call_count(ssh_log) == 3

    ssh_log.write_text("", encoding="utf-8")
    local_root = tmp_path / "local-only"
    local_root.mkdir()
    local_launcher = _make_launcher(local_root)
    local_task = Task(uuid="local-1", command="echo hi")
    assert local_launcher.launch("local-1", local_task) is True
    _wait_launcher_idle(local_launcher, "local-1")
    assert _ssh_call_count(ssh_log) == 0


def test_push_failure_fails_task_without_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refs sumipan/ghdag#9179 — failed push skips task launch and reports failure."""
    ssh_log = _install_fake_ssh(tmp_path, monkeypatch, fail_push=True)
    ctrl, node = _node_dirs(tmp_path)
    dep_file = ctrl / "queue" / "a-result.md"
    dep_file.parent.mkdir(parents=True)
    dep_file.write_text("payload\n", encoding="utf-8")
    result_path = ctrl / "queue" / "b-result.md"
    nodes_path = _nodes_yaml_for_workdir(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    dep_task = Task(uuid="a", command=":", result_path=str(dep_file))
    task_b = Task(
        uuid="b",
        command="cat queue/a-result.md",
        result_path=str(result_path),
        annotations={"node_label": "linux"},
    )
    launcher._hooks = MagicMock(wraps=DefaultHooks())
    hooks = launcher._hooks
    with caplog.at_level(logging.ERROR, logger="ghdag.dag.hooks"):
        assert launcher.launch("b", task_b, deps=[dep_task]) is False
    assert _ssh_call_count(ssh_log) == 1
    assert read_done_content(tmp_path / "jobs" / "done", "b") == DONE_UNKNOWN_FAILURE
    body = result_path.read_text(encoding="utf-8")
    assert body.startswith("ghdag: cannot deliver")
    assert "a-result.md" in body
    assert "build-1" in body
    hooks.on_task_failure.assert_called_once()
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(error_records) == 1
    assert "failed" in error_records[0].message.lower()


def test_nodes_file_change_applies_new_label_limit_without_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9392 AC1."""
    _install_fake_ssh(tmp_path, monkeypatch)
    node = tmp_path / "node"
    node.mkdir(parents=True, exist_ok=True)
    nodes_path = tmp_path / "nodes.yml"
    nodes_path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {impl: 1}\n"
        "    ssh: build-1\n"
        f"    workdir: {node}\n",
        encoding="utf-8",
    )
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path)
    first = Task(
        uuid="first",
        command="sleep 600",
        annotations={"node_label": "impl"},
    )
    assert launcher.launch("first", first) is True
    nodes_path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {impl: 2}\n"
        "    ssh: build-1\n"
        f"    workdir: {node}\n",
        encoding="utf-8",
    )
    second = Task(
        uuid="second",
        command="echo ok",
        annotations={"node_label": "impl"},
    )
    assert launcher.launch("second", second) is True
    launcher._process_host.terminate_group(launcher._running["first"].proc.pid)
    launcher._running["first"].proc.wait()


def test_invalid_nodes_file_keeps_previous_definition_and_audits_once(
    tmp_path: Path,
) -> None:
    """Refs #9392 AC2."""
    nodes_path = tmp_path / "nodes.yml"
    nodes_path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {linux: 1}\n"
        "    ssh: build-1\n"
        "    workdir: /srv/w\n",
        encoding="utf-8",
    )
    done = tmp_path / "jobs" / "done"
    done.mkdir(parents=True, exist_ok=True)
    audit = tmp_path / "jobs" / "audit.jsonl"
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=done,
        nodes_path=nodes_path,
        audit_path=audit,
    )
    hooks = MagicMock()
    launcher = TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )
    nodes_path.write_text("not: valid: yaml: [", encoding="utf-8")
    task = Task(
        uuid="gpu-1",
        command="echo",
        result_path=str(tmp_path / "result.md"),
        annotations={"node_label": "gpu"},
    )
    launcher.launch("gpu-1", task)
    launcher.launch("gpu-1", task)
    lines = audit.read_text(encoding="utf-8").strip().splitlines()
    reload_lines = [
        json.loads(line)
        for line in lines
        if json.loads(line).get("event_type") == "nodes_reload_failed"
    ]
    assert len(reload_lines) == 1


def _install_ssh_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    ssh_bin = tmp_path / "ssh"
    ssh_bin.write_text(body, encoding="utf-8")
    ssh_bin.chmod(ssh_bin.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(
        "PATH",
        f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
    )


def test_launch_ssh_255_before_wrapper_requeues_to_local_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9392 AC6."""
    log_path = tmp_path / "ssh-log.txt"
    _install_ssh_script(
        tmp_path,
        monkeypatch,
        f"""#!/usr/bin/env bash
echo "CALL $*" >> {shlex.quote(str(log_path))}
if [[ "$*" == *ghdag-wrap* ]]; then exit 255; fi
if [[ "$*" == *ghdag-push* ]]; then exit 0; fi
exec /bin/bash -c "${{@: -1}}"
""",
    )
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    nodes_path = tmp_path / "nodes.yml"
    nodes_path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {impl: 1}\n"
        "    ssh: build-1\n"
        f"    workdir: {ctrl}\n"
        "    max_parallel: 1\n"
        "  - name: mini\n"
        "    local: true\n"
        "    labels: {impl: 1}\n",
        encoding="utf-8",
    )
    result_remote = ctrl / "remote.md"
    result_local = ctrl / "local.md"
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    remote = Task(
        uuid="remote",
        command=f"echo remote > {result_remote}",
        result_path=str(result_remote),
        annotations={"node_label": "impl"},
    )
    assert launcher.launch("remote", remote) is True
    _wait_launcher_idle(launcher, "remote")
    assert not is_done(tmp_path / "jobs" / "done", "remote")

    audit = tmp_path / "jobs" / "audit.jsonl"
    events = [
        json.loads(line)
        for line in audit.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event_type") == "node_unreachable"
    ]
    assert len(events) == 1
    assert events[0]["node"] == "build-1"

    local = Task(
        uuid="local",
        command=f"echo local > {result_local}",
        result_path=str(result_local),
        annotations={"node_label": "impl"},
    )
    assert launcher.launch("local", local) is True
    _wait_launcher_idle(launcher, "local")
    assert result_local.read_text(encoding="utf-8") == "local\n"


def test_push_inputs_255_requeues_and_waits_without_other_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9392 AC7."""
    _install_ssh_script(
        tmp_path,
        monkeypatch,
        """#!/usr/bin/env bash
if [[ "$*" == *ghdag-push* ]]; then exit 255; fi
if [[ "$*" == *ghdag-wrap* ]]; then exec /bin/bash -c "${@: -1}"; fi
exec /bin/bash -c "${@: -1}"
""",
    )
    ctrl, node = _node_dirs(tmp_path)
    dep_file = ctrl / "queue" / "a-result.md"
    dep_file.parent.mkdir(parents=True)
    dep_file.write_text("payload\n", encoding="utf-8")
    nodes_path = _nodes_yaml_for_workdir(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    task_b = Task(
        uuid="b",
        command="cat queue/a-result.md",
        result_path=str(ctrl / "b-result.md"),
        annotations={"node_label": "linux"},
    )
    dep_task = Task(uuid="a", command=":", result_path=str(dep_file))
    assert launcher.launch("b", task_b, deps=[dep_task]) is False
    assert not is_done(tmp_path / "jobs" / "done", "b")
    assert launcher.launch("b", task_b, deps=[dep_task]) is False


def test_ssh_nonzero_other_than_255_still_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9392 AC9."""
    _install_ssh_script(
        tmp_path,
        monkeypatch,
        """#!/usr/bin/env bash
if [[ "$*" == *ghdag-wrap* ]]; then
  echo "ghdag-wrap: started" >&2
  exit 1
fi
if [[ "$*" == *ghdag-push* ]]; then exit 0; fi
exec /bin/bash -c "${@: -1}"
""",
    )
    ctrl, node = _node_dirs(tmp_path)
    result_path = ctrl / "out.md"
    nodes_path = _nodes_yaml_for_workdir(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    task = Task(
        uuid="fail-1",
        command="exit 0",
        result_path=str(result_path),
        annotations={"node_label": "linux"},
    )
    hooks = launcher._hooks
    assert launcher.launch("fail-1", task) is True
    _wait_launcher_idle(launcher, "fail-1")
    assert read_done_content(tmp_path / "jobs" / "done", "fail-1") == "1"
    hooks.on_task_failure.assert_called_once()
    assert launcher._node_state.excluded() == {}


def test_ssh_255_after_wrapper_started_still_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9392 AC10."""
    _install_ssh_script(
        tmp_path,
        monkeypatch,
        """#!/usr/bin/env bash
if [[ "$*" == *ghdag-wrap* ]]; then
  echo "ghdag-wrap: started" >&2
  exit 255
fi
if [[ "$*" == *ghdag-push* ]]; then exit 0; fi
exec /bin/bash -c "${@: -1}"
""",
    )
    ctrl, node = _node_dirs(tmp_path)
    result_path = ctrl / "out.md"
    nodes_path = _nodes_yaml_for_workdir(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    task = Task(
        uuid="fail-255",
        command="exit 0",
        result_path=str(result_path),
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("fail-255", task) is True
    _wait_launcher_idle(launcher, "fail-255")
    assert read_done_content(tmp_path / "jobs" / "done", "fail-255") == "255"
    if result_path.is_file():
        assert "ghdag-wrap: started" not in result_path.read_text(encoding="utf-8")
    assert launcher._node_state.excluded() == {}


def test_launch_ssh_255_before_wrapper_discards_new_node_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9392 — a group first bound by the requeued launch is released."""
    _install_ssh_script(
        tmp_path,
        monkeypatch,
        """#!/usr/bin/env bash
if [[ "$*" == *ghdag-wrap* ]]; then exit 255; fi
exit 0
""",
    )
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    nodes_path = tmp_path / "nodes.yml"
    nodes_path.write_text(
        "nodes:\n"
        "  - name: build-1\n"
        "    labels: {impl: 1}\n"
        "    ssh: build-1\n"
        f"    workdir: {ctrl}\n"
        "    max_parallel: 1\n",
        encoding="utf-8",
    )
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    task = Task(
        uuid="grouped",
        command="echo hi",
        annotations={"node_label": "impl", "node_group": "G"},
    )
    assert launcher.launch("grouped", task) is True
    assert launcher._node_groups.lookup("G") is not None
    _wait_launcher_idle(launcher, "grouped")
    assert not is_done(tmp_path / "jobs" / "done", "grouped")
    assert launcher._node_groups.lookup("G") is None
    assert task.command == "echo hi"


def test_new_groups_spread_across_nodes_by_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9874 AC7."""
    _install_fake_ssh(tmp_path, monkeypatch)
    launcher = _make_launcher(
        tmp_path, nodes_path=_two_impl_capacity_two_yaml(tmp_path),
    )
    bound_nodes: list[str] = []
    for idx in range(3):
        group = f"g{idx}"
        uid = f"t{idx}"
        task = Task(
            uuid=uid,
            command="echo hi",
            annotations={"node_label": "impl", "node_group": group},
        )
        assert launcher.launch(uid, task) is True
        running = json.loads(
            (tmp_path / "jobs" / "running" / f"{uid}.json").read_text(encoding="utf-8")
        )
        bound_nodes.append(running["node"])
    assert bound_nodes == ["build-1", "build-2", "build-1"]
