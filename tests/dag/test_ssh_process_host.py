"""Tests for SSH process host argument builders and wrapper script."""

from __future__ import annotations

import os
import shlex
import signal
import stat
import subprocess
from pathlib import Path

import pytest

from ghdag.dag._nodes import NodeSpec
from ghdag.dag._process_host import (
    NodeInputError,
    SshProcessHost,
    build_remote_signal_argv,
    build_ssh_argv,
    build_wrapper_script,
    plan_node_inputs,
    split_stdin_redirect,
)


def test_split_stdin_redirect() -> None:
    """Refs sumipan/ghdag#7651 — stdin redirect is split without heredocs."""
    assert split_stdin_redirect("cat < /a/b.md") == ("cat ", "/a/b.md")
    assert split_stdin_redirect("echo hi") == ("echo hi", None)
    assert split_stdin_redirect("cat <<EOF") == ("cat <<EOF", None)


def test_build_ssh_argv() -> None:
    """Refs sumipan/ghdag#7651 — ssh argv has batch mode and quoted remote command."""
    node = NodeSpec("n1", ("linux",), "build-1", "/srv/ghdag", max_parallel=1)
    argv = build_ssh_argv(node, "task-uuid", "echo $HOME; exit 0", None)
    assert argv[0] == "ssh"
    assert argv[1:4] == ["-o", "BatchMode=yes", "build-1"]
    assert len(argv) == 5
    remote = argv[4]
    assert "bash" in remote and "ghdag-wrap" in remote
    assert shlex.split(remote)[-1] == "echo $HOME; exit 0"


def test_build_remote_signal_argv() -> None:
    """Refs sumipan/ghdag#7651 — remote signal argv references pgid file and TERM."""
    node = NodeSpec("n1", ("linux",), "host", "/srv/w", max_parallel=1)
    argv = build_remote_signal_argv(node, "u-1", signal.SIGTERM)
    assert "ConnectTimeout=5" in argv
    remote = argv[-1]
    assert "/srv/w/.ghdag/u-1.pgid" in remote
    assert "kill -TERM" in remote


def test_signal_remote_does_not_inherit_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/ghdag#9177 — signal ssh must not inherit unread parent stdin."""
    ssh_script = tmp_path / "ssh"
    ssh_script.write_text(
        """#!/bin/sh
data=$(head -c 1)
[ -z "$data" ]
""",
        encoding="utf-8",
    )
    ssh_script.chmod(ssh_script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")

    node = NodeSpec("n1", ("linux",), "host", "/srv/w", max_parallel=1)
    host = SshProcessHost(node)

    saved_stdin = os.dup(0)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"unread\n")
        os.close(write_fd)
        write_fd = -1
        os.dup2(read_fd, 0)
        os.close(read_fd)
        read_fd = -1
        assert host.signal_remote("u-1", signal.SIGTERM) is True
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        if read_fd >= 0:
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def _invoke_wrapper(
    tmp_path: Path,
    command: str,
    *,
    stdin: bytes = b"",
    previous_attempt: str = "",
) -> subprocess.CompletedProcess[bytes]:
    wrapper = build_wrapper_script()
    uuid = "wrap-test"
    argv = [
        "/bin/bash",
        "-c",
        wrapper,
        "ghdag-wrap",
        str(tmp_path),
        uuid,
        previous_attempt,
        command,
    ]
    return subprocess.run(
        argv,
        input=stdin,
        capture_output=True,
        check=False,
    )


def test_wrapper_passes_stdin_stdout_and_exit_code(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#7651 — wrapper forwards stdin, stdout, and exit codes."""
    proc0 = _invoke_wrapper(tmp_path, "cat; exit 0", stdin=b"payload\n")
    assert proc0.returncode == 0
    assert proc0.stdout == b"payload\n"
    assert proc0.stderr == b""

    proc5 = _invoke_wrapper(tmp_path, "exit 5")
    assert proc5.returncode == 5
    assert proc5.stderr == b""


def test_wrapper_pgid_file_lifecycle_and_term_stops_children(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#7651 — pgid file exists while running; TERM stops children."""
    pgid_path = tmp_path / ".ghdag" / "wrap-test.pgid"
    command = (
        "echo ready; "
        "sleep 300 & sleep 301; "
        "wait"
    )
    proc = subprocess.Popen(
        [
            "/bin/bash",
            "-c",
            build_wrapper_script(),
            "ghdag-wrap",
            str(tmp_path),
            "wrap-test",
            "",
            command,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line.strip() == b"ready"
        assert pgid_path.is_file()
        pgid = int(pgid_path.read_text(encoding="utf-8").strip())
        os.killpg(pgid, signal.SIGTERM)
        rc = proc.wait()
        assert rc == 143
        assert not pgid_path.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_plan_node_inputs_rejects_path_outside_base(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#9179 — paths outside the base dir raise NodeInputError."""
    base = tmp_path / "ctrl"
    base.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("payload\n", encoding="utf-8")
    with pytest.raises(NodeInputError) as exc_info:
        plan_node_inputs("echo hi", None, [str(outside)], str(base))
    assert str(outside) in exc_info.value.path


def test_release_inputs_keeps_files_held_by_other_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs sumipan/ghdag#9179 — shared rel files survive until the last holder exits."""
    node_workdir = tmp_path / "node"
    node_workdir.mkdir()
    ssh_log = tmp_path / "ssh-log.txt"
    ssh_bin = tmp_path / "ssh"
    ssh_bin.write_text(
        f"""#!/usr/bin/env bash
LOG={shlex.quote(str(ssh_log))}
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

    node = NodeSpec("n1", ("linux",), "remote-host", str(node_workdir), max_parallel=2)
    host = SshProcessHost(node)
    ctrl = tmp_path / "ctrl"
    ctrl.mkdir()
    shared = ctrl / "queue" / "shared.md"
    shared.parent.mkdir(parents=True)
    shared.write_text("shared-bytes\n", encoding="utf-8")
    inputs = plan_node_inputs(
        "echo hi",
        None,
        [str(shared)],
        str(ctrl),
    )
    assert host.push_inputs("u1", inputs.files) is None
    assert host.push_inputs("u2", inputs.files) is None
    delivered = node_workdir / "queue" / "shared.md"
    assert delivered.read_bytes() == shared.read_bytes()

    host.release_inputs("u1")
    assert delivered.is_file()

    host.release_inputs("u2")
    assert not delivered.exists()
