"""Task record forwarding from nodes and local runs to controller metrics."""

from __future__ import annotations

import json
import os
import shlex
import stat
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from ghdag.cli.commands.run import _HookChain, _RunRecorder
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher

JST = timezone(timedelta(hours=9))
_SRC = Path(__file__).resolve().parents[2] / "src"


def _metrics_path(tmp_path: Path) -> Path:
    return tmp_path / "jobs" / "metrics.jsonl"


def _load_metrics(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _task_metric_rows(path: Path) -> list[dict]:
    return [row for row in _load_metrics(path) if "status" in row]


def _record_rows(path: Path, *, key: str) -> list[dict]:
    return [row for row in _load_metrics(path) if key in row]


def _install_fake_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log_path = tmp_path / "ssh-log.txt"
    log_path.touch()
    ssh_bin = tmp_path / "ssh"
    ssh_bin.write_text(
        f"""#!/usr/bin/env bash
LOG={shlex.quote(str(log_path))}
echo "CALL $*" >> "$LOG"
if [[ "$*" == *ghdag-push* ]]; then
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
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    return log_path


def _nodes_yaml(tmp_path: Path, node_workdir: Path, *, extra: str = "") -> Path:
    path = tmp_path / "nodes.yml"
    lines = [
        "nodes:",
        "  - name: build-1",
        "    labels: {linux: 1}",
        "    ssh: build-1",
        f"    workdir: {node_workdir}",
        "    max_parallel: 2",
    ]
    if extra:
        lines.append(extra)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_launcher(
    tmp_path: Path,
    *,
    nodes_path: Path | None,
    cwd: Path,
    hooks=None,
) -> TaskLauncher:
    done = tmp_path / "jobs" / "done"
    done.mkdir(parents=True)
    (tmp_path / "jobs" / "running").mkdir(parents=True)
    audit = tmp_path / "jobs" / "audit.jsonl"
    metrics = _metrics_path(tmp_path)
    if hooks is None:
        hooks = _HookChain([_RunRecorder(audit, metrics, tz_name=None)])
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=done,
        nodes_path=nodes_path,
        cwd=cwd,
        quota_state_path=tmp_path / "jobs" / "quota-gate.json",
        audit_path=audit,
    )
    return TaskLauncher(
        config,
        hooks,
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )


def _wait_done(launcher: TaskLauncher, uuid: str) -> None:
    rt = launcher._running.get(uuid)
    if rt is not None:
        rt.proc.wait()
    launcher.check_completions()
    assert uuid not in launcher._running


def test_node_task_records_forwarded_with_node_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC1."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    command = (
        'printf \'%s\\n\' \'{"kind":"a","v":1}\' \'{"kind":"b","v":2}\' '
        '>> "$GHDAG_TASK_RECORDS"; exit 0'
    )
    task = Task(uuid="rec-forward", command=command, annotations={"node_label": "linux"})
    assert launcher.launch("rec-forward", task) is True
    _wait_done(launcher, "rec-forward")
    rows = _record_rows(_metrics_path(tmp_path), key="kind")
    assert len(rows) == 2
    assert {row["kind"] for row in rows} == {"a", "b"}
    assert all(row["node"] == "build-1" for row in rows)
    assert rows[0]["v"] == 1


def test_node_task_records_preserve_existing_node_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC2."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    command = 'printf \'%s\\n\' \'{"node":"keep-me","x":1}\' >> "$GHDAG_TASK_RECORDS"'
    task = Task(uuid="rec-node", command=command, annotations={"node_label": "linux"})
    assert launcher.launch("rec-node", task) is True
    _wait_done(launcher, "rec-node")
    rows = _record_rows(_metrics_path(tmp_path), key="x")
    assert len(rows) == 1
    assert rows[0]["node"] == "keep-me"


class _FailureStderrSpy:
    def __init__(self) -> None:
        self.stderr_text: str | None = None

    def on_task_failure(self, _uuid, _task, _rc, stderr_text, _metrics) -> None:
        self.stderr_text = stderr_text


def test_failure_stderr_omits_task_record_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC3."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    audit = tmp_path / "jobs" / "audit.jsonl"
    metrics = _metrics_path(tmp_path)
    spy = _FailureStderrSpy()
    hooks = _HookChain([_RunRecorder(audit, metrics, tz_name=None), spy])
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
        hooks=hooks,
    )
    command = (
        'printf \'%s\\n\' \'{"kind":"hidden"}\' >> "$GHDAG_TASK_RECORDS"; '
        'echo user-err >&2; exit 9'
    )
    task = Task(uuid="rec-fail", command=command, annotations={"node_label": "linux"})
    assert launcher.launch("rec-fail", task) is True
    _wait_done(launcher, "rec-fail")
    assert spy.stderr_text == "user-err"
    assert "ghdag-task-records" not in (spy.stderr_text or "")
    assert _record_rows(metrics, key="kind")


def test_quota_reports_and_task_records_both_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC4."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    script = textwrap.dedent(
        """
        import os
        from ghdag.quota import task_quota
        from datetime import datetime, timezone, timedelta
        JST = timezone(timedelta(hours=9))
        observed = datetime(2026, 9, 2, 14, 0, tzinfo=JST)
        gate = task_quota("ignored/quota-gate.json")
        gate.report(
            engine="cursor",
            status="paused",
            observed_at=observed,
            kind="budget",
            reason="hit",
        )
        with open(os.environ["GHDAG_TASK_RECORDS"], "a", encoding="utf-8") as fh:
            fh.write('{"metric":"m"}\\n')
        """,
    ).strip()
    command = f"PYTHONPATH={shlex.quote(str(_SRC))} python3 -c {shlex.quote(script)}"
    task = Task(uuid="rec-quota", command=command, annotations={"node_label": "linux"})
    assert launcher.launch("rec-quota", task) is True
    _wait_done(launcher, "rec-quota")
    snap = launcher.quota_gate.snapshot(now=datetime(2026, 9, 2, 14, 1, tzinfo=JST))
    assert snap.engines["cursor"].status == "paused"
    rows = _record_rows(_metrics_path(tmp_path), key="metric")
    assert len(rows) == 1
    assert rows[0]["node"] == "build-1"


def test_second_launch_without_writes_does_not_duplicate_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC5."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    write_cmd = 'printf \'%s\\n\' \'{"pass":1}\' >> "$GHDAG_TASK_RECORDS"'
    noop_cmd = "exit 0"
    task = Task(uuid="rec-twice", command=write_cmd, annotations={"node_label": "linux"})
    assert launcher.launch("rec-twice", task) is True
    _wait_done(launcher, "rec-twice")
    task.command = noop_cmd
    assert launcher.launch("rec-twice", task) is True
    _wait_done(launcher, "rec-twice")
    rows = _record_rows(_metrics_path(tmp_path), key="pass")
    assert len(rows) == 1


def test_failed_task_still_forwards_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC6."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    command = 'printf \'%s\\n\' \'{"on_fail":true}\' >> "$GHDAG_TASK_RECORDS"; exit 4'
    task = Task(uuid="rec-fail-ok", command=command, annotations={"node_label": "linux"})
    assert launcher.launch("rec-fail-ok", task) is True
    _wait_done(launcher, "rec-fail-ok")
    rows = _record_rows(_metrics_path(tmp_path), key="on_fail")
    assert len(rows) == 1


def test_invalid_record_lines_audit_and_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC7."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    command = (
        'printf \'%s\\n\' "not-json" \'[1,2]\' \'{"good":1}\' >> "$GHDAG_TASK_RECORDS"'
    )
    task = Task(uuid="rec-invalid", command=command, annotations={"node_label": "linux"})
    assert launcher.launch("rec-invalid", task) is True
    _wait_done(launcher, "rec-invalid")
    rows = _record_rows(_metrics_path(tmp_path), key="good")
    assert len(rows) == 1
    audit = [
        json.loads(line)
        for line in (tmp_path / "jobs" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    invalid = [row for row in audit if row.get("event_type") == "node_records_invalid"]
    assert len(invalid) == 1
    assert invalid[0]["count"] == 2
    assert invalid[0]["node"] == "build-1"
    assert invalid[0]["task_uuid"] == "rec-invalid"


def test_preexisting_node_record_file_forwarded_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC8."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    ghdag_dir = node / ".ghdag"
    ghdag_dir.mkdir()
    stale = ghdag_dir / "rec-stale.records.jsonl"
    stale.write_text('{"stale":true}\n', encoding="utf-8")
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    task = Task(uuid="rec-stale", command="exit 0", annotations={"node_label": "linux"})
    assert launcher.launch("rec-stale", task) is True
    _wait_done(launcher, "rec-stale")
    rows = _record_rows(_metrics_path(tmp_path), key="stale")
    assert len(rows) == 1
    assert not stale.exists()


def test_node_record_file_removed_after_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC9."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    launcher = _make_launcher(
        tmp_path,
        nodes_path=_nodes_yaml(tmp_path, node),
        cwd=ctrl,
    )
    command = 'printf \'%s\\n\' \'{"gone":1}\' >> "$GHDAG_TASK_RECORDS"'
    task = Task(uuid="rec-gone", command=command, annotations={"node_label": "linux"})
    assert launcher.launch("rec-gone", task) is True
    _wait_done(launcher, "rec-gone")
    assert not (node / ".ghdag" / "rec-gone.records.jsonl").exists()


def test_local_task_records_use_local_node_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC10."""
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    nodes_path = tmp_path / "nodes.yml"
    nodes_path.write_text(
        "nodes:\n"
        "  - name: my-local\n"
        "    local: true\n"
        "    labels: {impl: 1}\n",
        encoding="utf-8",
    )
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, cwd=ctrl)
    command = 'printf \'%s\\n\' \'{"local":1}\' >> "$GHDAG_TASK_RECORDS"'
    task = Task(
        uuid="local-rec",
        command=command,
        annotations={"node_label": "impl"},
    )
    assert launcher.launch("local-rec", task) is True
    _wait_done(launcher, "local-rec")
    rows = _record_rows(_metrics_path(tmp_path), key="local")
    assert len(rows) == 1
    assert rows[0]["node"] == "my-local"
    assert not (tmp_path / "jobs" / "task-records" / "local-rec.jsonl").exists()


def test_local_task_records_default_node_without_nodes_file(
    tmp_path: Path,
) -> None:
    """Refs #10354 AC10 (no nodes file)."""
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    launcher = _make_launcher(tmp_path, nodes_path=None, cwd=ctrl)
    command = 'printf \'%s\\n\' \'{"only":1}\' >> "$GHDAG_TASK_RECORDS"'
    task = Task(uuid="plain-local", command=command)
    assert launcher.launch("plain-local", task) is True
    _wait_done(launcher, "plain-local")
    rows = _record_rows(_metrics_path(tmp_path), key="only")
    assert rows[0]["node"] == "local"


def test_local_task_records_survive_task_env_deny(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC11."""
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".ghdag").mkdir()
    (tmp_path / ".ghdag" / "config.yml").write_text(
        yaml.safe_dump({"task_env_deny": ["GHDAG_*"]}),
        encoding="utf-8",
    )
    launcher = _make_launcher(tmp_path, nodes_path=None, cwd=ctrl)
    command = 'test -n "$GHDAG_TASK_RECORDS" && printf \'%s\\n\' \'{"deny":1}\' >> "$GHDAG_TASK_RECORDS"'
    task = Task(uuid="deny-rec", command=command)
    assert launcher.launch("deny-rec", task) is True
    _wait_done(launcher, "deny-rec")
    assert _record_rows(_metrics_path(tmp_path), key="deny")


def test_task_without_records_writes_only_task_metric_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #10354 AC12."""
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    launcher = _make_launcher(tmp_path, nodes_path=None, cwd=ctrl)
    task = Task(uuid="no-rec", command="exit 0")
    assert launcher.launch("no-rec", task) is True
    _wait_done(launcher, "no-rec")
    assert len(_load_metrics(_metrics_path(tmp_path))) == len(
        _task_metric_rows(_metrics_path(tmp_path))
    )
    assert len(_task_metric_rows(_metrics_path(tmp_path))) == 1


def test_hooks_without_on_task_records_still_succeed(
    tmp_path: Path,
) -> None:
    """Refs #10354 AC13."""
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    audit = tmp_path / "jobs" / "audit.jsonl"
    hooks = AuditHooks(audit_path=audit, tz_name=None)
    launcher = _make_launcher(tmp_path, nodes_path=None, cwd=ctrl, hooks=hooks)
    command = 'printf \'%s\\n\' \'{"orphan":1}\' >> "$GHDAG_TASK_RECORDS"'
    task = Task(uuid="no-hook", command=command)
    assert launcher.launch("no-hook", task) is True
    _wait_done(launcher, "no-hook")
    assert not _metrics_path(tmp_path).exists()
