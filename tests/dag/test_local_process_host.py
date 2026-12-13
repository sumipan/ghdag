"""Tests for local process host subprocess stdin isolation."""

from __future__ import annotations

import os
import termios
from collections.abc import Iterator
from pathlib import Path

import pytest

from ghdag.core.command import render_exec_command
from ghdag.core.engine_spec import EngineSpec, InputMode, PromptFlag
from ghdag.dag._process_host import LocalProcessHost
from ghdag.llm.ndjson_prompt import wrap_prompt

_ORDER_BODY = "order-instruction-body\n"
_SRC = str(Path(__file__).resolve().parents[2] / "src")


@pytest.fixture
def tty_stdin() -> Iterator[None]:
    """Point fd 0 at a pty preloaded with typed input and EOF; echo disabled on slave."""
    master, slave = os.openpty()
    saved_stdin = os.dup(0)
    attrs = termios.tcgetattr(slave)
    attrs[3] = attrs[3] & ~termios.ECHO
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    os.write(master, b"typed\n\x04")
    os.dup2(slave, 0)
    os.close(slave)
    try:
        yield
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(master)


def _task_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{_SRC}{os.pathsep}{existing}" if existing else _SRC
    )
    return env


def _run_local(
    command: str,
    tmp_path: Path,
    *,
    env: dict[str, str] | None = None,
) -> tuple[int, bytes, bytes]:
    host = LocalProcessHost()
    proc = host.start(
        command,
        cwd=str(tmp_path),
        env=dict(os.environ) if env is None else env,
        capture_stdout=True,
    )
    stdout, stderr = proc.communicate()
    return proc.returncode, stdout or b"", stderr or b""


def test_local_task_stdin_is_not_a_tty(tmp_path: Path, tty_stdin: None) -> None:
    """Refs #9869 — local tasks do not inherit the runner terminal on stdin."""
    rc, _stdout, _stderr = _run_local("test -t 0", tmp_path)
    assert rc == 1


def test_local_task_cat_does_not_read_runner_tty(tmp_path: Path, tty_stdin: None) -> None:
    """Refs #9869 — cat on a DEVNULL stdin exits without leaking tty bytes."""
    rc, stdout, _stderr = _run_local("cat", tmp_path)
    assert rc == 0
    assert stdout == b""


def test_local_task_stdin_redirect_still_works(tmp_path: Path, tty_stdin: None) -> None:
    """Refs #9869 — shell stdin redirects open their own file descriptor."""
    (tmp_path / "in.txt").write_text("hello", encoding="utf-8")
    rc, stdout, _stderr = _run_local("cat < in.txt", tmp_path)
    assert rc == 0
    assert stdout == b"hello"


@pytest.mark.parametrize(
    ("spec", "expected_stdout"),
    [
        (
            EngineSpec(
                name="stdin-cat",
                cli="cat",
                input_mode=InputMode.STDIN,
                prompt_flag=PromptFlag.NONE,
                prompt_flag_token=None,
                model_flag=None,
                default_model=None,
            ),
            _ORDER_BODY.encode(),
        ),
        (
            EngineSpec(
                name="ndjson-cat",
                cli="cat",
                input_mode=InputMode.STDIN_NDJSON,
                prompt_flag=PromptFlag.NONE,
                prompt_flag_token=None,
                model_flag=None,
                default_model=None,
            ),
            wrap_prompt(_ORDER_BODY).encode(),
        ),
        (
            EngineSpec(
                name="argv-bash",
                cli="bash",
                input_mode=InputMode.ARGV,
                prompt_flag=PromptFlag.NONE,
                prompt_flag_token=None,
                model_flag=None,
                default_model=None,
                extra_args=("-o", "pipefail"),
            ),
            b"done\n",
        ),
    ],
)
def test_render_exec_command_delivery_via_local_host(
    tmp_path: Path,
    tty_stdin: None,
    spec: EngineSpec,
    expected_stdout: bytes,
) -> None:
    """Refs #9869 — render_exec_command output reaches engines without Popen stdin."""
    order_path = tmp_path / "order.md"
    if spec.input_mode is InputMode.ARGV:
        order_path.write_text("echo done\n", encoding="utf-8")
    else:
        order_path.write_text(_ORDER_BODY, encoding="utf-8")
    command = render_exec_command(
        spec,
        order_path=str(order_path),
        model=None,
    )
    env = _task_env() if spec.input_mode is InputMode.STDIN_NDJSON else dict(os.environ)
    rc, stdout, _stderr = _run_local(command, tmp_path, env=env)
    assert rc == 0
    assert stdout == expected_stdout
