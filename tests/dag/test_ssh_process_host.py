"""Tests for SSH process host argument builders and wrapper script."""

from __future__ import annotations

import os
import shlex
import signal
import stat
import subprocess
import textwrap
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
    split_task_records,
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


_FAKE_LAUNCHCTL = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    from __future__ import annotations

    import os
    import plistlib
    import signal
    import subprocess
    import sys
    from pathlib import Path

    STATE_PATH = Path(os.environ["GHDAG_FAKE_LAUNCHCTL_STATE"])


    def load_state() -> dict:
        if not STATE_PATH.is_file():
            return {"verbs": [], "jobs": {}}
        import json

        return json.loads(STATE_PATH.read_text(encoding="utf-8"))


    def save_state(state: dict) -> None:
        import json

        STATE_PATH.write_text(json.dumps(state), encoding="utf-8")


    def record(verb: str) -> None:
        state = load_state()
        state.setdefault("verbs", []).append(verb)
        save_state(state)


    def main() -> int:
        if len(sys.argv) < 2:
            return 2
        verb = sys.argv[1]
        record(verb)
        if verb == "managername":
            if os.environ.get("GHDAG_FAKE_LAUNCHCTL_AQUA") == "1":
                sys.stdout.write("Aqua")
            else:
                sys.stdout.write("Background")
            return 0
        if verb == "bootstrap":
            label_domain = sys.argv[2]
            plist_path = Path(sys.argv[3])
            plist = plistlib.loads(plist_path.read_bytes())
            label = plist["Label"]
            key = f"{label_domain}/{label}"
            args = plist["ProgramArguments"]
            stdin_path = plist.get("StandardInPath")
            stdout_path = plist["StandardOutPath"]
            stderr_path = plist["StandardErrorPath"]
            stdin_fd = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
            stdout_fd = open(stdout_path, "ab", buffering=0)
            stderr_fd = open(stderr_path, "ab", buffering=0)
            proc = subprocess.Popen(
                args,
                stdin=stdin_fd,
                stdout=stdout_fd,
                stderr=stderr_fd,
                start_new_session=True,
            )
            if stdin_fd not in (subprocess.DEVNULL, None):
                stdin_fd.close()
            stdout_fd.close()
            stderr_fd.close()
            state = load_state()
            state.setdefault("jobs", {})[key] = proc.pid
            save_state(state)
            return 0
        if verb == "print":
            target = sys.argv[2]
            state = load_state()
            pid = state.get("jobs", {}).get(target)
            if pid is None:
                return 1
            try:
                os.kill(pid, 0)
            except OSError:
                return 1
            return 0
        if verb == "bootout":
            target = sys.argv[2]
            state = load_state()
            pid = state.get("jobs", {}).pop(target, None)
            save_state(state)
            if pid is not None:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            return 0
        return 2


    if __name__ == "__main__":
        raise SystemExit(main())
    """
)


@pytest.fixture
def fake_launchctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install a fake launchctl on PATH and return the node workdir."""
    state_file = tmp_path / "launchctl-state.json"
    monkeypatch.setenv("GHDAG_FAKE_LAUNCHCTL_STATE", str(state_file))
    monkeypatch.setenv("GHDAG_GUI_TEST_WORKDIR", str(tmp_path))
    monkeypatch.delenv("GHDAG_FAKE_LAUNCHCTL_AQUA", raising=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "launchctl"
    script.write_text(_FAKE_LAUNCHCTL, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    ps_stub = bin_dir / "ps"
    ps_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/sh
            workdir={shlex.quote(str(tmp_path))}
            if [ -f "$workdir/.ghdag/parent-gone" ]; then
              if [ "$1" = "-o" ] && [ "$2" = "ppid=" ]; then
                echo 99999
                exit 0
              fi
            fi
            exec /bin/ps "$@"
            """
        ),
        encoding="utf-8",
    )
    ps_stub.chmod(ps_stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return tmp_path


def _gui_node(workdir: Path) -> NodeSpec:
    return NodeSpec(
        "gui-1",
        ("mac",),
        "host",
        str(workdir),
        (("mac", 1),),
        max_parallel=1,
        session="gui",
    )


def _launchctl_verbs(tmp_path: Path) -> list[str]:
    import json

    state_path = Path(os.environ["GHDAG_FAKE_LAUNCHCTL_STATE"])
    return json.loads(state_path.read_text(encoding="utf-8")).get("verbs", [])


def _run_build_ssh_remote(
    node: NodeSpec,
    uuid: str,
    command: str,
    *,
    stdin: bytes = b"",
    previous_attempt: str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    argv = build_ssh_argv(node, uuid, command, previous_attempt)
    remote = argv[-1]
    parts = shlex.split(remote)
    bash = parts[0] if parts[0].endswith("bash") else NODE_BASH
    if bash != parts[0]:
        run_argv = [NODE_BASH, *parts]
    else:
        run_argv = parts
    return subprocess.run(
        run_argv,
        input=stdin,
        capture_output=True,
        check=False,
    )


def test_build_ssh_argv_without_session_matches_wrapper_invocation() -> None:
    """Refs #9895 AC2."""
    node = NodeSpec("n1", ("linux",), "build-1", "/srv/ghdag", (("linux", 1),), max_parallel=1)
    wrapper = build_wrapper_script()
    argv = build_ssh_argv(node, "task-uuid", "echo ok", None)
    remote = argv[-1]
    parts = shlex.split(remote)
    assert parts == [
        "bash",
        "-c",
        wrapper,
        "ghdag-wrap",
        "/srv/ghdag",
        "task-uuid",
        "",
        "echo ok",
    ]


def test_gui_session_runs_stdout_stderr_and_exit_code(fake_launchctl: Path) -> None:
    """Refs #9895 AC3."""
    node = _gui_node(fake_launchctl)
    proc = _run_build_ssh_remote(
        node,
        "gui-ac3",
        "echo out; echo err >&2; exit 3",
    )
    assert proc.returncode == 3
    assert proc.stdout == b"out\n"
    started, stderr = split_wrapper_marker(proc.stderr)
    assert started is True
    assert stderr == b"err\n"
    gui_root = fake_launchctl / ".ghdag" / "gui"
    assert not gui_root.exists() or not any(gui_root.iterdir())


def test_gui_session_task_records_extracted_from_stderr(fake_launchctl: Path) -> None:
    """Refs #10354 AC14."""
    node = _gui_node(fake_launchctl)
    command = (
        'printf \'%s\\n\' \'{"event":"llm"}\' >> "$GHDAG_TASK_RECORDS"; '
        "echo noise >&2; exit 0"
    )
    proc = _run_build_ssh_remote(node, "gui-records", command)
    assert proc.returncode == 0
    started, stderr = split_wrapper_marker(proc.stderr)
    assert started is True
    stderr, record_lines = split_task_records(stderr)
    assert record_lines == [b'{"event":"llm"}']
    assert stderr == b"noise\n"
    assert not (fake_launchctl / ".ghdag" / "gui-records.records.jsonl").exists()


def test_gui_session_forwards_stdin_exactly(fake_launchctl: Path) -> None:
    """Refs #9895 AC4."""
    node = _gui_node(fake_launchctl)
    payload = 'line1\n"quoted"\n\xe9\x80\x80no-final-newline'
    proc = _run_build_ssh_remote(
        node,
        "gui-ac4",
        "cat; test -t 0",
        stdin=payload.encode(),
    )
    assert proc.returncode == 1
    assert proc.stdout == payload.encode()


def test_gui_session_sigterm_stops_task_group_only(
    fake_launchctl: Path,
) -> None:
    """Refs #9895 AC5."""
    node = _gui_node(fake_launchctl)
    ready = fake_launchctl / ".ghdag" / "gui-ac5-ready"
    bystander_done = fake_launchctl / "bystander-done"
    command = (
        f"touch {shlex.quote(str(ready))}; "
        "(sleep 300 & sleep 301; wait)"
    )
    launcher = subprocess.Popen(
        _run_build_ssh_remote_argv_parts(node, "gui-ac5", command),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        while not ready.is_file():
            if launcher.poll() is not None:
                raise AssertionError(launcher.stderr.read() if launcher.stderr else b"")
        bystander = subprocess.Popen(
            [NODE_BASH, "-c", f"sleep 300; touch {shlex.quote(str(bystander_done))}"],
            start_new_session=True,
        )
        launcher.send_signal(signal.SIGTERM)
        rc = launcher.wait()
        assert rc == 143
        assert bystander.poll() is None
        bystander.kill()
        bystander.wait()
        gui_root = fake_launchctl / ".ghdag" / "gui"
        assert not gui_root.exists() or not any(gui_root.iterdir())
    finally:
        if launcher.poll() is None:
            launcher.kill()
            launcher.wait()


def _run_build_ssh_remote_argv_parts(
    node: NodeSpec,
    uuid: str,
    command: str,
) -> list[str]:
    remote = build_ssh_argv(node, uuid, command, None)[-1]
    return shlex.split(remote)


def test_gui_session_stops_when_parent_exits(fake_launchctl: Path) -> None:
    """Refs #9895 AC6."""
    node = _gui_node(fake_launchctl)
    ready = fake_launchctl / ".ghdag" / "gui-ac6-ready"
    parent_gone = fake_launchctl / ".ghdag" / "parent-gone"
    command = (
        f"touch {shlex.quote(str(ready))}; "
        f"touch {shlex.quote(str(parent_gone))}; "
        "sleep 300"
    )
    proc = subprocess.Popen(
        _run_build_ssh_remote_argv_parts(node, "gui-ac6", command),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    while not ready.is_file():
        if proc.poll() is not None:
            raise AssertionError(proc.stderr.read() if proc.stderr else b"")
    rc = proc.wait()
    assert rc == 143
    pgid_path = fake_launchctl / ".ghdag" / "gui-ac6.pgid"
    assert not pgid_path.exists()
    gui_root = fake_launchctl / ".ghdag" / "gui"
    assert not gui_root.exists() or not any(gui_root.iterdir())


def test_gui_session_aqua_short_circuits_launchctl(fake_launchctl: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs #9895 AC7."""
    monkeypatch.setenv("GHDAG_FAKE_LAUNCHCTL_AQUA", "1")
    node = _gui_node(fake_launchctl)
    proc = _run_build_ssh_remote(
        node,
        "gui-ac7",
        "echo out; echo err >&2; exit 3",
    )
    assert proc.returncode == 3
    assert proc.stdout == b"out\n"
    started, stderr = split_wrapper_marker(proc.stderr)
    assert started is True
    assert stderr == b"err\n"
    assert _launchctl_verbs(fake_launchctl) == ["managername"]


def test_gui_session_prunes_stale_workdirs_without_active_job(
    fake_launchctl: Path,
) -> None:
    """Refs #9895 AC8."""
    gui_root = fake_launchctl / ".ghdag" / "gui"
    gui_root.mkdir(parents=True)
    old_with_job = gui_root / "stale-with-job"
    old_idle = gui_root / "stale-idle"
    for path in (old_with_job, old_idle):
        path.mkdir()
    ancient = (1_000_000, 1_000_000)
    os.utime(old_with_job, ancient)
    os.utime(old_idle, ancient)
    state_path = Path(os.environ["GHDAG_FAKE_LAUNCHCTL_STATE"])
    import json

    state = {"verbs": [], "jobs": {f"gui/{os.getuid()}/ghdag.task.stale-with-job": os.getpid()}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    node = _gui_node(fake_launchctl)
    proc = _run_build_ssh_remote(node, "gui-ac8", "exit 0")
    assert proc.returncode == 0
    assert old_with_job.is_dir()
    assert not old_idle.exists()


def test_start_exports_redo_env_to_the_node_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs #9994 — GHDAG_REDO_* of the task env reach the command on the node."""
    workdir = tmp_path / "node"
    (workdir / "jobs").mkdir(parents=True)
    (workdir / "jobs" / "reason.md").write_text("too short\n", encoding="utf-8")
    node = NodeSpec("n1", ("linux",), "host", str(workdir), (("linux", 1),), max_parallel=1)
    captured: list[list[str]] = []

    class _Proc:
        pid = None

    def fake_popen(argv, **_kwargs):
        captured.append(argv)
        return _Proc()

    monkeypatch.setattr("ghdag.dag._process_host.subprocess.Popen", fake_popen)
    SshProcessHost(node).start(
        'echo "$GHDAG_REDO_ATTEMPT"; cat "$GHDAG_REDO_REASON_PATH"; '
        'echo "prev=${GHDAG_REDO_PREVIOUS_RESULT-unset}"',
        cwd=str(tmp_path),
        env={
            "GHDAG_TASK_UUID": "u-redo",
            "GHDAG_REDO_ATTEMPT": "2",
            "GHDAG_REDO_REASON_PATH": "jobs/reason.md",
        },
        capture_stdout=True,
    )
    monkeypatch.undo()

    run = subprocess.run([NODE_BASH, "-c", captured[0][-1]], capture_output=True, check=False)
    assert run.returncode == 0
    assert run.stdout == b"2\ntoo short\nprev=unset\n"
