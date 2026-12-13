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
    _encode_push_payload,
    build_push_argv,
    build_push_receiver_script,
    build_release_argv,
    build_remote_signal_argv,
    build_ssh_argv,
    build_wrapper_script,
    plan_node_inputs,
    split_stdin_redirect,
    split_wrapper_marker,
)

NODE_BASH = "/bin/bash"


def test_split_stdin_redirect() -> None:
    """Refs sumipan/ghdag#7651 — stdin redirect is split without heredocs."""
    assert split_stdin_redirect("cat < /a/b.md") == ("cat ", "/a/b.md")
    assert split_stdin_redirect("echo hi") == ("echo hi", None)
    assert split_stdin_redirect("cat <<EOF") == ("cat <<EOF", None)


def _ssh_connect_options(argv: list[str]) -> list[str]:
    assert argv[0] == "ssh"
    options: list[str] = []
    index = 1
    while index + 1 < len(argv) and argv[index] == "-o":
        options.append(argv[index + 1])
        index += 2
    return options


def test_ssh_argv_builders_share_connect_options() -> None:
    """Refs #9869 — push, release, task, and signal ssh calls use the same -o flags."""
    node = NodeSpec("n1", ("linux",), "node-host", "/srv/w", (("linux", 1),), max_parallel=1)
    expected = [
        "BatchMode=yes",
        "ConnectTimeout=5",
        "ServerAliveInterval=15",
        "ServerAliveCountMax=4",
    ]
    builders = [
        build_push_argv(node),
        build_release_argv(node, ["queue/a.md"]),
        build_ssh_argv(node, "task-uuid", "echo ok", None),
        build_remote_signal_argv(node, "u-1", signal.SIGTERM),
    ]
    for argv in builders:
        assert _ssh_connect_options(argv) == expected
        assert argv.count("-o") == 4


def test_build_ssh_argv() -> None:
    """Refs sumipan/ghdag#7651 — ssh argv has batch mode and quoted remote command."""
    node = NodeSpec("n1", ("linux",), "build-1", "/srv/ghdag", (("linux", 1),), max_parallel=1)
    argv = build_ssh_argv(node, "task-uuid", "echo $HOME; exit 0", None)
    assert argv[0] == "ssh"
    assert argv[-2] == "build-1"
    remote = argv[-1]
    assert "bash" in remote and "ghdag-wrap" in remote
    assert shlex.split(remote)[-1] == "echo $HOME; exit 0"


def test_build_remote_signal_argv() -> None:
    """Refs sumipan/ghdag#7651 — remote signal argv references pgid file and TERM."""
    node = NodeSpec("n1", ("linux",), "host", "/srv/w", (("linux", 1),), max_parallel=1)
    argv = build_remote_signal_argv(node, "u-1", signal.SIGTERM)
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

    node = NodeSpec("n1", ("linux",), "host", "/srv/w", (("linux", 1),), max_parallel=1)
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
        NODE_BASH,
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
    _started0, stderr0 = split_wrapper_marker(proc0.stderr)
    assert _started0 is True
    assert stderr0 == b""

    proc5 = _invoke_wrapper(tmp_path, "exit 5")
    assert proc5.returncode == 5
    _started5, stderr5 = split_wrapper_marker(proc5.stderr)
    assert _started5 is True
    assert stderr5 == b""


def test_wrapper_pgid_file_lifecycle_and_signal_script_stops_children(
    tmp_path: Path,
) -> None:
    """Refs sumipan/ghdag#7651 — pgid file exists; remote signal script stops children."""
    pgid_path = tmp_path / ".ghdag" / "wrap-test.pgid"
    command = (
        "echo ready; "
        "sleep 300 & sleep 301; "
        "wait"
    )
    proc = subprocess.Popen(
        [
            NODE_BASH,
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
        node = NodeSpec("n1", ("linux",), "host", str(tmp_path), (("linux", 1),), max_parallel=1)
        remote = build_remote_signal_argv(node, "wrap-test", signal.SIGTERM)[-1]
        sig_proc = subprocess.run(
            [NODE_BASH, "-c", remote],
            capture_output=True,
            check=False,
        )
        assert sig_proc.returncode == 0, sig_proc.stderr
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
    receiver = build_push_receiver_script()
    ssh_bin.write_text(
        f"""#!/usr/bin/env bash
LOG={shlex.quote(str(ssh_log))}
echo "CALL $*" >> "$LOG"
if [[ "$*" == *ghdag-push* ]]; then
  workdir=$(printf '%s\\n' "${{@: -1}}" | awk '{{print $NF}}')
  exec {shlex.quote(NODE_BASH)} -c {shlex.quote(receiver)} ghdag-push "$workdir"
fi
last="${{@: -1}}"
exec {shlex.quote(NODE_BASH)} -c "$last"
""",
        encoding="utf-8",
    )
    ssh_bin.chmod(ssh_bin.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(
        "PATH",
        f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
    )

    node = NodeSpec("n1", ("linux",), "remote-host", str(node_workdir), (("linux", 2),), max_parallel=2)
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


def test_plan_node_inputs_resolves_relative_paths_against_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relative dep/order paths resolve against base_dir, not the process cwd."""
    base = tmp_path / "ctrl"
    (base / "queue").mkdir(parents=True)
    (base / "queue" / "a-result.md").write_text("dep\n", encoding="utf-8")
    (base / "queue" / "b-order.md").write_text("echo hi\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    inputs = plan_node_inputs(
        "bash -o pipefail queue/b-order.md",
        "shell",
        ["queue/a-result.md"],
        str(base),
    )
    assert [rel for _path, rel in inputs.files] == [
        "queue/a-result.md",
        "queue/b-order.md",
    ]
    assert inputs.command == "bash -o pipefail queue/b-order.md"


def test_push_receiver_script_writes_exact_bytes(tmp_path: Path) -> None:
    """Every framed file is written byte-for-byte."""
    src = tmp_path / "src"
    (src / "queue").mkdir(parents=True)
    cases = {
        "queue/a-result.md": "line1\n\nutf8: \u00e9\u3042\ntrailing\n\n".encode(),
        "top.md": b"no newline at end \\ backslash",
        "trailing.md": b"ends with newline\n",
        "blank-lines.md": b"\n\n\nmiddle\n\n",
        "empty.md": b"",
        "multibyte.md": "\u00e9\u3042".encode(),
    }
    files = []
    for rel, data in cases.items():
        path = src / rel
        path.write_bytes(data)
        files.append((path, rel))
    node = tmp_path / "node"
    node.mkdir()
    completed = subprocess.run(
        [NODE_BASH, "-c", build_push_receiver_script(), "ghdag-push", str(node)],
        input=_encode_push_payload(files),
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    for rel, data in cases.items():
        assert (node / rel).is_file(), rel
        assert (node / rel).read_bytes() == data, rel


def test_push_receiver_script_rejects_parent_escape(tmp_path: Path) -> None:
    """The receiver refuses absolute paths and parent-directory escapes."""
    node = tmp_path / "node"
    node.mkdir()
    for rel in ("../evil.md", "/tmp/evil.md"):
        completed = subprocess.run(
            [NODE_BASH, "-c", build_push_receiver_script(), "ghdag-push", str(node)],
            input=f"{rel}\n1\nx".encode(),
            capture_output=True,
            check=False,
        )
        assert completed.returncode == 1
    assert not (tmp_path / "evil.md").exists()


def test_push_receiver_script_fails_on_short_input(tmp_path: Path) -> None:
    """Short stdin fails when declared length is longer."""
    node = tmp_path / "node"
    node.mkdir()
    completed = subprocess.run(
        [NODE_BASH, "-c", build_push_receiver_script(), "ghdag-push", str(node)],
        input=b"file.md\n10\nshort",
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 1
    assert b"short read" in completed.stderr


def test_push_inputs_failure_reason_includes_remote_stderr_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delivery errors include the node's last stderr lines."""
    stderr = b"line-one\nline-two\nline-three\nline-four\nread: -N: invalid option\n"

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    node = NodeSpec("n1", ("linux",), "remote-host", str(tmp_path / "node"), (("linux", 1),), max_parallel=1)
    host = SshProcessHost(node)
    payload_file = tmp_path / "payload.md"
    payload_file.write_text("x\n", encoding="utf-8")
    err = host.push_inputs("u1", [(payload_file, "payload.md")])
    assert err is not None
    assert err.message.endswith(
        "ssh exited 1: line-three | line-four | read: -N: invalid option"
    )
    assert err.unreachable is False
    assert "line-one" not in err.message
    assert "line-two" not in err.message


def test_push_inputs_failure_reason_without_stderr_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty stderr keeps the plain exit reason."""

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=b"  \n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    node = NodeSpec("n1", ("linux",), "remote-host", str(tmp_path / "node"), (("linux", 1),), max_parallel=1)
    host = SshProcessHost(node)
    payload_file = tmp_path / "payload.md"
    payload_file.write_text("x\n", encoding="utf-8")
    err = host.push_inputs("u1", [(payload_file, "payload.md")])
    assert err is not None
    assert err.message.endswith("ssh exited 1")
    assert err.unreachable is False


def test_split_wrapper_marker() -> None:
    """Refs #9392 AC13."""
    raw = b"Warning: something\nghdag-wrap: started\ncommand failed\n"
    started, cleaned = split_wrapper_marker(raw)
    assert started is True
    assert cleaned == b"Warning: something\ncommand failed\n"
    no_marker = b"ssh: connect failed\n"
    started2, cleaned2 = split_wrapper_marker(no_marker)
    assert started2 is False
    assert cleaned2 == no_marker
