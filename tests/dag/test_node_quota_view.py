"""Node quota view push and report apply (#9892)."""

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

from ghdag.dag._process_host import (
    QUOTA_REPORTS_BEGIN_MARKER,
    QUOTA_REPORTS_END_MARKER,
    split_quota_reports,
)
from ghdag.dag.circuit_breaker import CircuitBreakerPolicy
from ghdag.dag.models import DagConfig, Task
from ghdag.dag.task_launcher import TaskLauncher

JST = timezone(timedelta(hours=9))
_SRC = Path(__file__).resolve().parents[2] / "src"


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 9, 2, hour, minute, tzinfo=JST)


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
    monkeypatch.setenv(
        "PATH",
        f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    return log_path


def _make_launcher(
    tmp_path: Path,
    *,
    nodes_path: Path,
    node_workdir: Path,
    cwd: Path,
) -> TaskLauncher:
    done = tmp_path / "jobs" / "done"
    done.mkdir(parents=True)
    (tmp_path / "jobs" / "running").mkdir(parents=True)
    config = DagConfig(
        exec_jsonl_path=tmp_path / "jobs" / "exec.jsonl",
        exec_done_dir=done,
        nodes_path=nodes_path,
        cwd=cwd,
        quota_state_path=tmp_path / "jobs" / "quota-gate.json",
        audit_path=tmp_path / "jobs" / "audit.jsonl",
    )
    return TaskLauncher(
        config,
        MagicMock(),
        CircuitBreakerPolicy(float("inf"), 2**31),
        MagicMock(),
        lambda _: None,
    )


def _nodes_yaml(
    tmp_path: Path,
    node_workdir: Path,
    *,
    unavailable: str | None = None,
) -> Path:
    path = tmp_path / "nodes.yml"
    lines = [
        "nodes:",
        "  - name: build-1",
        "    labels: {linux: 1}",
        "    ssh: build-1",
        f"    workdir: {node_workdir}",
        "    max_parallel: 2",
    ]
    if unavailable is not None:
        lines.append(unavailable)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _wait_done(launcher: TaskLauncher, uuid: str) -> None:
    rt = launcher._running.get(uuid)
    if rt is not None:
        rt.proc.wait()
    launcher.check_completions()
    assert uuid not in launcher._running


def test_split_quota_reports_strips_trailing_block() -> None:
    """Refs #9892 AC5."""
    body = b"oops"
    block = (
        b"\n"
        + QUOTA_REPORTS_BEGIN_MARKER
        + b'{"op":"report"}\n'
        + QUOTA_REPORTS_END_MARKER
    )
    cleaned, lines = split_quota_reports(body + block)
    assert cleaned == body
    assert len(lines) == 1


def test_node_task_snapshot_reflects_controller_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9892 AC4."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    nodes_path = _nodes_yaml(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, node_workdir=node, cwd=ctrl)
    gate = launcher.quota_gate
    gate.report(
        engine="claude",
        status="paused",
        observed_at=_dt(10, 0),
        kind="budget",
        reason="cap",
    )
    gate.report(
        engine="claude",
        status="available",
        observed_at=_dt(10, 30),
        kind="manual",
        set_by="operator",
    )
    result = ctrl / "queue" / "out.json"
    result.parent.mkdir(parents=True)
    script = textwrap.dedent(
        """
        import json
        from ghdag.quota import task_quota
        from pathlib import Path
        gate = task_quota(Path("ignored/quota-gate.json"))
        payload = {name: state.status for name, state in gate.snapshot().engines.items()}
        Path(__import__("sys").argv[1]).write_text(json.dumps(payload), encoding="utf-8")
        """,
    ).strip()
    command = (
        f"PYTHONPATH={shlex.quote(str(_SRC))} "
        f"python3 -c {shlex.quote(script)} {shlex.quote(str(result))}"
    )
    task = Task(
        uuid="quota-view",
        command=command,
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("quota-view", task) is True
    _wait_done(launcher, "quota-view")
    payload = json.loads(result.read_text(encoding="utf-8"))
    assert payload["claude"] == "available"
    ghdag_dir = node / ".ghdag"
    assert not any(p.name.startswith("quota-view") for p in ghdag_dir.glob("*"))


def test_node_quota_reports_apply_to_controller_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9892 AC5."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    nodes_path = _nodes_yaml(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, node_workdir=node, cwd=ctrl)
    observed = _dt(14, 0)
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
        view = os.environ["GHDAG_QUOTA_VIEW"]
        reports = view.replace(".quota-view.json", ".quota-reports.jsonl")
        with open(reports, "a", encoding="utf-8") as fh:
            fh.write("not-json\\n")
        import sys
        sys.stderr.write("oops")
        sys.exit(3)
        """,
    ).strip()
    command = f"PYTHONPATH={shlex.quote(str(_SRC))} python3 -c {shlex.quote(script)}"
    task = Task(
        uuid="quota-report",
        command=command,
        annotations={"node_label": "linux"},
    )
    hooks = launcher._hooks
    assert launcher.launch("quota-report", task) is True
    _wait_done(launcher, "quota-report")
    snap = launcher.quota_gate.snapshot(now=_dt(14, 1))
    assert snap.engines["cursor"].status == "paused"
    assert snap.engines["cursor"].observed_at == observed
    hooks.on_task_failure.assert_called_once()
    stderr_arg = hooks.on_task_failure.call_args[0][3]
    assert stderr_arg == "oops"
    audit = (tmp_path / "jobs" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    skipped = [json.loads(line) for line in audit if line.strip()]
    assert any(row.get("event_type") == "quota_report_skipped" for row in skipped)


def test_manual_override_after_launch_wins_over_wait_quota_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9892 AC7."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    nodes_path = _nodes_yaml(tmp_path, node)
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, node_workdir=node, cwd=ctrl)
    gate = launcher.quota_gate
    override_at = _dt(16, 0)
    go_flag = node / ".ghdag" / "late-report.go"
    script = textwrap.dedent(
        """
        from pathlib import Path
        from ghdag.quota import task_quota
        from datetime import datetime, timezone, timedelta
        JST = timezone(timedelta(hours=9))
        flag = Path(".ghdag/late-report.go")
        while not flag.is_file():
            pass
        observed = datetime(2026, 9, 2, 16, 30, tzinfo=JST)
        gate = task_quota("ignored/quota-gate.json")
        gate.report(
            engine="claude",
            status="paused",
            observed_at=observed,
            kind="failure",
            reason="rate",
        )
        print("done")
        """,
    ).strip()
    command = (
        "while [ ! -f .ghdag/late-report.go ]; do :; done; "
        f"PYTHONPATH={shlex.quote(str(_SRC))} python3 -c {shlex.quote(script)}"
    )
    task = Task(
        uuid="late-report",
        command=command,
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("late-report", task) is True
    gate.report(
        engine="claude",
        status="available",
        observed_at=override_at,
        kind="manual",
        set_by="operator",
    )
    go_flag.parent.mkdir(parents=True, exist_ok=True)
    go_flag.touch()
    _wait_done(launcher, "late-report")
    snap = gate.snapshot(now=_dt(17, 0))
    assert snap.engines["claude"].status == "paused"
    assert "rate" in (snap.engines["claude"].reason or "")


def test_unavailable_engine_drains_in_pushed_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9892 AC9."""
    _install_fake_ssh(tmp_path, monkeypatch)
    ctrl = tmp_path / "ctrl"
    node = tmp_path / "node"
    ctrl.mkdir()
    node.mkdir()
    nodes_path = _nodes_yaml(
        tmp_path,
        node,
        unavailable="    unavailable_engines: [codex]",
    )
    launcher = _make_launcher(tmp_path, nodes_path=nodes_path, node_workdir=node, cwd=ctrl)
    gate = launcher.quota_gate
    gate.report(
        engine="codex",
        status="available",
        observed_at=_dt(9, 0),
        kind="manual",
        set_by="operator",
    )
    result = ctrl / "queue" / "begin.json"
    result.parent.mkdir(parents=True)
    script = textwrap.dedent(
        """
        import json
        from ghdag.quota import task_quota
        gate = task_quota("ignored/quota-gate.json")
        decision = gate.begin_run(task_uuid="t", engine="codex")
        payload = {
            "allowed": decision.allowed,
            "cause": decision.cause,
            "codex": gate.snapshot().engines["codex"].status,
        }
        print(json.dumps(payload))
        """,
    ).strip()
    command = (
        f"PYTHONPATH={shlex.quote(str(_SRC))} "
        f"python3 -c {shlex.quote(script)} > {shlex.quote(str(result))}"
    )
    task = Task(
        uuid="unavail",
        command=command,
        annotations={"node_label": "linux"},
    )
    assert launcher.launch("unavail", task) is True
    _wait_done(launcher, "unavail")
    payload = json.loads(result.read_text(encoding="utf-8"))
    assert payload["allowed"] is False
    assert payload["cause"] == "draining"
    assert payload["codex"] == "paused"
