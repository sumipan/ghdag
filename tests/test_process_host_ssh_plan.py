"""Tests for input planning, argv builders and SSH/local hosts in ``_process_host``.

Only the ``ssh`` executable is faked (a script placed first on ``PATH``).
"""

from __future__ import annotations

import logging
import os
import shlex
import signal
import stat
from pathlib import Path

import pytest

from ghdag.dag._nodes import NodeSpec
from ghdag.dag._process_host import (
    ENV_TASK_UUID,
    QUOTA_REPORTS_BEGIN_MARKER,
    QUOTA_REPORTS_END_MARKER,
    TASK_RECORDS_BEGIN_MARKER,
    TASK_RECORDS_END_MARKER,
    WRAPPER_STARTED_MARKER,
    LocalProcessHost,
    NodeInputError,
    PushError,
    SshProcessHost,
    build_push_argv,
    build_release_argv,
    build_remote_signal_argv,
    build_ssh_argv,
    find_stdin_redirect,
    replace_stdin_path,
    plan_node_inputs,
    split_quota_reports,
    split_stdin_redirect,
    split_task_records,
    split_wrapper_marker,
)

FAKE_SSH = """#!/bin/bash
d="$GHDAG_FAKE_SSH_DIR"
n=$(( $(find "$d" -name 'argv.*' | wc -l) ))
printf '%s\\0' "$@" > "$d/argv.$n"
cat > "$d/stdin.$n"
if [ -n "$GHDAG_FAKE_SSH_ERR" ]; then printf '%b' "$GHDAG_FAKE_SSH_ERR" >&2; fi
exit "${GHDAG_FAKE_SSH_RC:-0}"
"""

WORKDIR = "/srv/work dir"


class FakeSsh:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def calls(self) -> list[list[str]]:
        files = sorted(self.dir.glob("argv.*"), key=lambda p: int(p.suffix[1:]))
        out = []
        for f in files:
            raw = f.read_bytes().decode()
            out.append(raw.split("\0")[:-1])
        return out

    def stdin(self, n: int = 0) -> bytes:
        return (self.dir / f"stdin.{n}").read_bytes()


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch) -> FakeSsh:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ssh"
    script.write_text(FAKE_SSH)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    calls_dir = tmp_path / "calls"
    calls_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("GHDAG_FAKE_SSH_DIR", str(calls_dir))
    monkeypatch.setenv("GHDAG_FAKE_SSH_RC", "0")
    monkeypatch.setenv("GHDAG_FAKE_SSH_ERR", "")
    return FakeSsh(calls_dir)


@pytest.fixture
def node() -> NodeSpec:
    return NodeSpec(
        name="n1", labels=(), ssh="user@host", workdir=WORKDIR, label_limits=(),
    )


# ---------------------------------------------------------------- plan inputs


def test_plan_collects_sorted_deps_and_skips_missing_and_empty(tmp_path):
    (tmp_path / "b.txt").write_text("b")
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "empty.txt").write_text("")
    plan = plan_node_inputs(
        "echo hi",
        None,
        ["b.txt", "", "missing.txt", "empty.txt", str(tmp_path / "a.txt")],
        str(tmp_path),
    )
    assert [rel for _p, rel in plan.files] == ["a.txt", "b.txt"]
    assert plan.files[0][0] == (tmp_path / "a.txt").resolve()
    assert plan.command == "echo hi"


def test_plan_argv_engine_rewrites_order_path_relative(tmp_path):
    (tmp_path / "sub").mkdir()
    order = tmp_path / "sub" / "order.sh"
    order.write_text("echo go")
    plan = plan_node_inputs(
        f"bash {order}", "shell", [], str(tmp_path),
    )
    assert plan.command == "bash sub/order.sh"
    assert plan.files == ((order.resolve(), "sub/order.sh"),)


def test_plan_non_argv_engine_leaves_command(tmp_path):
    plan = plan_node_inputs("whatever /nope", "no-such-engine", [], str(tmp_path))
    assert plan.command == "whatever /nope"
    assert plan.files == ()


def test_plan_order_outside_base_dir_raises(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    outside = tmp_path / "out.sh"
    outside.write_text("x")
    with pytest.raises(NodeInputError) as ei:
        plan_node_inputs(f"bash {outside}", "shell", [], str(base))
    assert ei.value.reason == "path outside base directory"


def test_plan_empty_order_file_raises(tmp_path):
    (tmp_path / "o.sh").write_text("")
    with pytest.raises(NodeInputError) as ei:
        plan_node_inputs("bash o.sh", "shell", [], str(tmp_path))
    assert ei.value.reason == "file is empty"


def test_plan_missing_order_file_raises(tmp_path):
    with pytest.raises(NodeInputError) as ei:
        plan_node_inputs("bash nope.sh", "shell", [], str(tmp_path))
    assert ei.value.reason == "file not found"


def test_plan_dependency_with_nul_raises(tmp_path):
    (tmp_path / "bin.dat").write_bytes(b"a\0b")
    with pytest.raises(NodeInputError) as ei:
        plan_node_inputs("echo", None, ["bin.dat"], str(tmp_path))
    assert ei.value.reason == "file contains NUL"


def test_plan_dependency_outside_base_dir_raises(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    (tmp_path / "x.txt").write_text("x")
    with pytest.raises(NodeInputError) as ei:
        plan_node_inputs("echo", None, [str(tmp_path / "x.txt")], str(base))
    assert ei.value.reason == "path outside base directory"


# ------------------------------------------------------------ stdin redirect


def test_split_stdin_redirect_extracts_path():
    remainder, path = split_stdin_redirect("claude -p < order.md")
    assert path == "order.md"
    assert "<" not in remainder
    assert remainder.startswith("claude -p")


def test_split_stdin_redirect_none_without_redirect():
    assert split_stdin_redirect("echo hi") == ("echo hi", None)


def test_split_stdin_redirect_ignores_heredoc():
    cmd = "cat <<EOF\nhello\nEOF"
    assert split_stdin_redirect(cmd) == (cmd, None)


# ------------------------------------------------------------- argv builders


def test_build_ssh_argv_structure(node):
    argv = build_ssh_argv(node, "uuid-1", "echo 'a b'", "prev-1")
    assert argv[:3] == ["ssh", "-o", "BatchMode=yes"]
    assert argv[-2] == "user@host"
    words = shlex.split(argv[-1])
    assert words[:2] == ["bash", "-c"]
    assert words[3:] == ["ghdag-wrap", WORKDIR, "uuid-1", "prev-1", "echo 'a b'"]
    assert "ghdag-wrap: started" in words[2]


def test_build_ssh_argv_exports_engine_env_before_command(node):
    env = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
    words = shlex.split(build_ssh_argv(node, "u", "true", None, engine_env=env)[-1])
    assert words[-1] == "export CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1; true"


def test_build_ssh_argv_without_engine_env_is_unchanged(node):
    base = build_ssh_argv(node, "u", "true", None)
    assert build_ssh_argv(node, "u", "true", None, engine_env=None) == base
    assert build_ssh_argv(node, "u", "true", None, engine_env={}) == base


def test_build_ssh_argv_no_previous_attempt_is_empty_word(node):
    words = shlex.split(build_ssh_argv(node, "u", "true", None)[-1])
    assert words[-3:] == ["u", "", "true"]


def test_build_ssh_argv_redo_env_prefix_in_command(node):
    argv = build_ssh_argv(
        node, "u", "run", None,
        {"GHDAG_REDO_REASON_PATH": "r.md", "GHDAG_REDO_NOTE": "a b", "OTHER": "x"},
    )
    command = shlex.split(argv[-1])[-1]
    assert command.startswith(
        'export GHDAG_REDO_NOTE=\'a b\' GHDAG_REDO_REASON_PATH="$PWD"/r.md; '
    )
    assert command.endswith("run")
    assert "OTHER" not in command


def test_build_ssh_argv_redo_env_absolute_path_and_bad_key(node):
    argv = build_ssh_argv(
        node, "u", "run", None,
        {"GHDAG_REDO_REASON_PATH": "/abs/r.md", "GHDAG_REDO_": "skipped"},
    )
    command = shlex.split(argv[-1])[-1]
    assert command == "export GHDAG_REDO_REASON_PATH=/abs/r.md; run"


def test_build_ssh_argv_gui_session_wraps_inner_remote(node):
    gui = NodeSpec(
        name="g", labels=(), ssh="user@host", workdir=WORKDIR,
        label_limits=(), session="gui",
    )
    inner = build_ssh_argv(node, "u", "echo x", None)[-1]
    words = shlex.split(build_ssh_argv(gui, "u", "echo x", None)[-1])
    assert words[:2] == ["/bin/bash", "-c"]
    assert "launchctl" in words[2]
    assert words[3:] == ["ghdag-gui", WORKDIR, "u", inner]


def test_build_push_argv(node):
    argv = build_push_argv(node)
    assert argv[-2] == "user@host"
    words = shlex.split(argv[-1])
    assert words[:2] == ["bash", "-c"]
    assert words[3:] == ["ghdag-push", WORKDIR]
    assert "ghdag-push: refused path" in words[2]


def test_build_release_argv(node):
    assert build_release_argv(node, []) == []
    argv = build_release_argv(node, ["a b.txt", "c.txt"])
    assert argv[-2] == "user@host"
    assert argv[-1] == "cd -- '/srv/work dir' && rm -f -- 'a b.txt' c.txt"


def test_build_remote_signal_argv(node):
    term = build_remote_signal_argv(node, "u1", signal.SIGTERM)[-1]
    kill = build_remote_signal_argv(node, "u1", signal.SIGKILL)[-1]
    assert "kill -TERM" in term and "kill -KILL" not in term
    assert "kill -KILL" in kill and "kill -TERM" not in kill
    assert shlex.quote(f"{WORKDIR}/.ghdag/u1.pgid") in term


# --------------------------------------------------------------- push inputs


def test_push_inputs_no_files_runs_nothing(node, fake_ssh):
    assert SshProcessHost(node).push_inputs("u", []) is None
    assert fake_ssh.calls() == []


def test_push_inputs_success_sends_framed_payload(node, fake_ssh, tmp_path):
    f1 = tmp_path / "one.txt"
    f1.write_bytes(b"hello")
    f2 = tmp_path / "two.txt"
    f2.write_bytes(b"xy")
    host = SshProcessHost(node)
    assert host.push_inputs("u", [(f1, "d/one.txt"), (f2, "two.txt")]) is None
    assert fake_ssh.stdin() == b"d/one.txt\n5\nhellotwo.txt\n2\nxy"
    assert fake_ssh.calls()[0][-1] == build_push_argv(node)[-1]


def test_push_inputs_failure_reports_tail_and_reachable(
    node, fake_ssh, tmp_path, monkeypatch,
):
    f = tmp_path / "f.txt"
    f.write_text("x")
    monkeypatch.setenv("GHDAG_FAKE_SSH_RC", "1")
    monkeypatch.setenv("GHDAG_FAKE_SSH_ERR", "l1\\nl2\\nl3\\nl4\\n")
    err = SshProcessHost(node).push_inputs("u", [(f, "f.txt")])
    assert isinstance(err, PushError)
    assert "ssh exited 1" in err.message
    assert err.message.endswith("l2 | l3 | l4")
    assert "l1" not in err.message
    assert err.unreachable is False


def test_push_inputs_exit_255_is_unreachable(node, fake_ssh, tmp_path, monkeypatch):
    f = tmp_path / "f.txt"
    f.write_text("x")
    monkeypatch.setenv("GHDAG_FAKE_SSH_RC", "255")
    err = SshProcessHost(node).push_inputs("u", [(f, "f.txt")])
    assert isinstance(err, PushError)
    assert err.unreachable is True
    assert "ssh exited 255" in err.message


def test_push_inputs_failure_does_not_register_rels(
    node, fake_ssh, tmp_path, monkeypatch,
):
    f = tmp_path / "f.txt"
    f.write_text("x")
    host = SshProcessHost(node)
    monkeypatch.setenv("GHDAG_FAKE_SSH_RC", "1")
    assert host.push_inputs("u", [(f, "f.txt")]) is not None
    host.release_inputs("u")
    assert len(fake_ssh.calls()) == 1  # only the push


def test_push_inputs_ssh_missing_returns_error(node, tmp_path, monkeypatch):
    f = tmp_path / "f.txt"
    f.write_text("x")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    err = SshProcessHost(node).push_inputs("u", [(f, "f.txt")])
    assert isinstance(err, PushError)
    assert err.unreachable is False
    assert "n1" in err.message


# ------------------------------------------------------------ release inputs


def _push(host, tmp_path, uuid, rel="shared.txt"):
    f = tmp_path / "shared.txt"
    f.write_text("data")
    assert host.push_inputs(uuid, [(f, rel)]) is None


def test_release_shared_rel_only_removed_by_last_holder(node, fake_ssh, tmp_path):
    host = SshProcessHost(node)
    _push(host, tmp_path, "u1")
    _push(host, tmp_path, "u2")
    assert len(fake_ssh.calls()) == 2
    host.release_inputs("u1")
    assert len(fake_ssh.calls()) == 2  # still held by u2
    host.release_inputs("u2")
    calls = fake_ssh.calls()
    assert len(calls) == 3
    assert calls[2][-1] == "cd -- '/srv/work dir' && rm -f -- shared.txt"


def test_release_unknown_uuid_runs_nothing(node, fake_ssh):
    SshProcessHost(node).release_inputs("ghost")
    assert fake_ssh.calls() == []


def test_release_nonzero_exit_logs_warning(node, fake_ssh, tmp_path, monkeypatch, caplog):
    host = SshProcessHost(node)
    _push(host, tmp_path, "u1")
    monkeypatch.setenv("GHDAG_FAKE_SSH_RC", "3")
    with caplog.at_level(logging.WARNING, logger="ghdag.dag._process_host"):
        host.release_inputs("u1")
    assert any("non-zero exit" in r.getMessage() and "rc=3" in r.getMessage()
               and "check the ghdag install" in r.getMessage()
               for r in caplog.records)


def test_release_ssh_missing_logs_and_does_not_raise(node, fake_ssh, tmp_path, monkeypatch, caplog):
    host = SshProcessHost(node)
    _push(host, tmp_path, "u1")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with caplog.at_level(logging.WARNING, logger="ghdag.dag._process_host"):
        host.release_inputs("u1")
    assert any("release_inputs failed" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------ marker splitting


def test_split_wrapper_marker_present_and_absent():
    started, rest = split_wrapper_marker(b"a\n" + WRAPPER_STARTED_MARKER + b"b\n")
    assert started is True
    assert rest == b"a\nb\n"
    assert split_wrapper_marker(b"plain\n") == (False, b"plain\n")


@pytest.mark.parametrize(
    ("func", "begin", "end"),
    [
        (split_quota_reports, QUOTA_REPORTS_BEGIN_MARKER, QUOTA_REPORTS_END_MARKER),
        (split_task_records, TASK_RECORDS_BEGIN_MARKER, TASK_RECORDS_END_MARKER),
    ],
)
class TestBlockSplitting:
    def test_block_between_markers(self, func, begin, end):
        stderr = b"before\n" + begin + b'{"a":1}\n\n{"b":2}\n' + end + b"after\n"
        rest, lines = func(stderr)
        assert lines == [b'{"a":1}', b'{"b":2}']
        assert rest == b"before\nafter\n"

    def test_block_at_end_keeps_before_text(self, func, begin, end):
        rest, lines = func(b"err\n" + begin + b"x\n" + end)
        assert lines == [b"x"]
        assert rest == b"err"

    def test_no_begin_marker(self, func, begin, end):
        assert func(b"just stderr\n") == (b"just stderr\n", [])

    def test_missing_end_marker_takes_rest(self, func, begin, end):
        rest, lines = func(b"e\n" + begin + b"l1\nl2\n")
        assert lines == [b"l1", b"l2"]
        assert rest == b"e"


# ------------------------------------------------------------------ start


def _start_env(**extra):
    return {ENV_TASK_UUID: "uuid-9", **extra}


def test_start_forwards_redo_env_in_command(node, fake_ssh, tmp_path):
    host = SshProcessHost(node)
    proc = host.start(
        "echo done",
        cwd=str(tmp_path),
        env=_start_env(GHDAG_REDO_REASON_PATH="r.md", GHDAG_PREVIOUS_ATTEMPT="p1"),
        capture_stdout=True,
    )
    out, _err = proc.communicate(timeout=30)
    assert proc.returncode == 0
    assert out == b""
    remote = fake_ssh.calls()[0][-1]
    words = shlex.split(remote)
    assert words[-3:-1] == ["uuid-9", "p1"]
    assert words[-1] == 'export GHDAG_REDO_REASON_PATH="$PWD"/r.md; echo done'
    assert host.group_id(proc.pid) is None or isinstance(host.group_id(proc.pid), int)


def test_start_stdin_redirect_sends_file_bytes(node, fake_ssh, tmp_path):
    (tmp_path / "order.md").write_bytes(b"order body\n")
    host = SshProcessHost(node)
    proc = host.start(
        "claude -p < order.md",
        cwd=str(tmp_path),
        env=_start_env(),
        capture_stdout=False,
    )
    proc.communicate(timeout=30)
    assert fake_ssh.stdin() == b"order body\n"
    command = shlex.split(fake_ssh.calls()[0][-1])[-1]
    assert "order.md" not in command
    assert command.startswith("claude -p")


def test_start_without_redirect_gives_empty_stdin(node, fake_ssh, tmp_path):
    proc = SshProcessHost(node).start(
        "true", cwd=str(tmp_path), env=_start_env(), capture_stdout=True,
    )
    proc.communicate(timeout=30)
    assert fake_ssh.stdin() == b""


def test_fake_ssh_records_call_zero_when_wc_pads_output(node, fake_ssh, tmp_path):
    fake_wc = tmp_path / "bin" / "wc"
    fake_wc.write_text(
        "#!/bin/bash\n"
        "c=0\n"
        "while read -r _; do c=$((c + 1)); done\n"
        "printf '%8d\\n' \"$c\"\n"
    )
    fake_wc.chmod(fake_wc.stat().st_mode | stat.S_IXUSR)
    proc = SshProcessHost(node).start(
        "true", cwd=str(tmp_path), env=_start_env(), capture_stdout=True,
    )
    proc.communicate(timeout=30)
    assert fake_ssh.stdin(0) == b""
    assert (fake_ssh.dir / "argv.0").exists()


def test_terminate_tree_signals_remote_then_local(node, fake_ssh, tmp_path):
    host = SshProcessHost(node)
    proc = host.start("true", cwd=str(tmp_path), env=_start_env(), capture_stdout=True)
    proc.communicate(timeout=30)
    host.terminate_tree(proc)
    host.kill_tree(proc)
    remotes = [c[-1] for c in fake_ssh.calls()[1:]]
    assert "kill -TERM" in remotes[0]
    assert "kill -KILL" in remotes[1]
    assert "uuid-9.pgid" in remotes[0]


def test_signal_remote_true_on_zero_false_on_nonzero(node, fake_ssh, monkeypatch):
    host = SshProcessHost(node)
    assert host.signal_remote("u", signal.SIGTERM) is True
    monkeypatch.setenv("GHDAG_FAKE_SSH_RC", "1")
    assert host.signal_remote("u", signal.SIGKILL) is False
    calls = fake_ssh.calls()
    assert "kill -TERM" in calls[0][-1]
    assert "kill -KILL" in calls[1][-1]


# ------------------------------------------------------------ local host


def test_local_host_start_runs_bash_and_captures_output(tmp_path):
    host = LocalProcessHost()
    proc = host.start(
        "echo out; echo err >&2; pwd",
        cwd=str(tmp_path),
        env={"PATH": "/usr/bin:/bin"},
        capture_stdout=True,
    )
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0
    assert out.split() == [b"out", str(tmp_path.resolve()).encode()]
    assert err == b"err\n"


def test_local_host_group_id_and_terminate_tree(tmp_path):
    host = LocalProcessHost()
    proc = host.start(
        "sleep 60", cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"},
        capture_stdout=False,
    )
    pgid = host.group_id(proc.pid)
    assert isinstance(pgid, int)
    assert host.group_exists(pgid) is True
    host.terminate_tree(proc)
    proc.wait(timeout=30)
    assert proc.returncode == -signal.SIGTERM
    proc.stderr.close()
    assert host.group_exists(pgid) is False


def test_local_host_kill_tree_and_group_id_dead_pid(tmp_path):
    host = LocalProcessHost()
    proc = host.start(
        "sleep 60", cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"},
        capture_stdout=False,
    )
    host.kill_tree(proc)
    proc.wait(timeout=30)
    assert proc.returncode == -signal.SIGKILL
    proc.stderr.close()
    assert host.group_id(proc.pid) is None


def test_pid_file_records_process_id_equal_to_group_id(tmp_path):
    host = LocalProcessHost()
    pid_file = tmp_path / "t.pid"
    proc = host.start(
        "echo ready; sleep 30", cwd=str(tmp_path), env=dict(os.environ),
        capture_stdout=True, pid_file=pid_file,
    )
    try:
        assert proc.stdout.readline() == b"ready\n"
        assert int(pid_file.read_text()) == proc.pid
        assert host.group_id(proc.pid) == proc.pid
    finally:
        host.kill_tree(proc)
        proc.communicate(timeout=30)


def test_existing_pid_file_stops_command(tmp_path):
    host = LocalProcessHost()
    pid_file = tmp_path / "t.pid"
    pid_file.write_text("-")
    marker = tmp_path / "ran"
    proc = host.start(
        f"touch {marker}", cwd=str(tmp_path), env=dict(os.environ),
        capture_stdout=False, pid_file=pid_file,
    )
    proc.communicate(timeout=30)
    assert proc.returncode == 75
    assert not marker.exists()
    assert pid_file.read_text() == "-"


def _run_with_pid_file(tmp_path, command):
    host = LocalProcessHost()
    pid_file = tmp_path / "t.pid"
    proc = host.start(
        command, cwd=str(tmp_path), env=dict(os.environ),
        capture_stdout=False, pid_file=pid_file,
    )
    _, stderr = proc.communicate(timeout=30)
    return proc, stderr


def test_wrapper_records_exit_code_and_keeps_return_code(tmp_path):
    proc, _ = _run_with_pid_file(tmp_path, "exit 3")
    assert proc.returncode == 3
    assert (tmp_path / "t.exit").read_text() == "3\n"
    assert not (tmp_path / "t.exit.tmp").exists()


def test_wrapper_keeps_negative_return_code_for_signal(tmp_path):
    proc, _ = _run_with_pid_file(tmp_path, "kill -TERM $$; sleep 5")
    assert proc.returncode == -15
    assert not (tmp_path / "t.exit.tmp").exists()


def test_claimed_pid_file_leaves_no_exit_file(tmp_path):
    (tmp_path / "t.pid").write_text("-")
    proc, _ = _run_with_pid_file(tmp_path, "exit 0")
    assert proc.returncode == 75
    assert not (tmp_path / "t.exit").exists()


def test_wrapper_exit_255_is_not_treated_as_signal(tmp_path):
    proc, stderr = _run_with_pid_file(tmp_path, "exit 255")
    assert proc.returncode == 255
    assert (tmp_path / "t.exit").read_text() == "255\n"
    assert b"kill" not in (stderr or b"")


def test_wrapper_exit_143_is_treated_as_sigterm(tmp_path):
    proc, _ = _run_with_pid_file(tmp_path, "exit 143")
    assert proc.returncode == -15
    assert (tmp_path / "t.exit").read_text() == "143\n"


@pytest.mark.parametrize(
    "command",
    [
        "awk '$1 < 5' data.txt",
        'awk "\\$1 < 5" data.txt',
        "cat \\< x",
        "cat <<EOF\nx\nEOF",
        "cat <<< word",
        "echo 'unterminated < x",
    ],
)
def test_find_stdin_redirect_none_for_non_redirects(command):
    assert find_stdin_redirect(command) is None
    assert split_stdin_redirect(command) == (command, None)


def test_find_stdin_redirect_quoted_path_with_space():
    cmd = "claude -p < '/work/my project/order.md' | tee r.md"
    redirect = find_stdin_redirect(cmd)
    assert redirect is not None
    assert redirect.path == "/work/my project/order.md"
    remainder, path = split_stdin_redirect(cmd)
    assert path == "/work/my project/order.md"
    assert remainder == "claude -p  | tee r.md"


def test_stdin_redirect_round_trip_with_render_exec_command():
    from ghdag.core.command import render_exec_command
    from ghdag.core.engine_spec import ENGINE_SPECS, InputMode

    name = next(n for n, s in ENGINE_SPECS.items() if s.input_mode is InputMode.STDIN)
    order = "/work/my project/order.md"
    cmd = render_exec_command(ENGINE_SPECS[name], order_path=order, model=None)
    redirect = find_stdin_redirect(cmd)
    assert redirect is not None and redirect.path == order
    new_cmd = replace_stdin_path(cmd, redirect, "/work/my project/order-redo1.md")
    again = find_stdin_redirect(new_cmd)
    assert again is not None and again.path == "/work/my project/order-redo1.md"
    assert new_cmd[: redirect.start] == cmd[: redirect.start]
    assert new_cmd[again.end :] == cmd[redirect.end :]


def test_plan_node_inputs_argv_path_with_space_quoted_once(tmp_path):
    from ghdag.core.engine_spec import ENGINE_SPECS, InputMode

    name = next(n for n, s in ENGINE_SPECS.items() if s.input_mode is InputMode.ARGV)
    (tmp_path / "a b.md").write_text("x", encoding="utf-8")
    command = shlex.join(["tool", "exec", "a b.md"])
    planned = plan_node_inputs(command, name, [], str(tmp_path))
    assert shlex.split(planned.command)[-1] == "a b.md"
