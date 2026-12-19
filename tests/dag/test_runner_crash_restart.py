"""Runner SIGKILL restart tests — persisted task counts and orphan adoption (#10332)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from ghdag_dag_conftest_helpers import _jsonl_task

from ghdag.core.vocabulary import DONE_ORPHANED_ON_RESTART

_CRASH_HOOKS = """\
import os
import signal
import sys

from ghdag.dag.hooks import DefaultHooks


class CrashHooks(DefaultHooks):
    def _emit(self, kind: str, uuid: str) -> None:
        print(f"HOOK {kind} {uuid}", file=sys.stderr, flush=True)

    def on_task_start(self, uuid: str, task) -> None:
        self._emit("start", uuid)
        if os.environ.get("CRASH_BLOCK_START") == uuid:
            signal.pause()

    def on_task_success(self, uuid: str, task, metrics) -> None:
        self._emit("success", uuid)
        if os.environ.get("CRASH_BLOCK_SUCCESS") == uuid:
            signal.pause()

    def on_task_failure(self, uuid: str, task, returncode, stderr_text, metrics) -> None:
        self._emit("failure", uuid)


HOOKS_CLASS = CrashHooks
"""


def _runner_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GHDAG_")}
    env.update(extra)
    return env


def _start_runner(
    tmp_path: Path,
    exec_jsonl: Path,
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    env = _runner_env(tmp_path, **(extra_env or {}))
    return subprocess.Popen(
        [
            "bash",
            "-c",
            'echo $$ > "$2/runner.pid"; exec "$0" -m ghdag run "$1" '
            "--interval-sec 0.05 --hooks crash_hooks",
            sys.executable,
            str(exec_jsonl),
            str(tmp_path),
        ],
        cwd=tmp_path,
        start_new_session=True,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _read_until(proc: subprocess.Popen[str], needle: str) -> str:
    assert proc.stderr is not None
    while True:
        line = proc.stderr.readline()
        if line == "":
            raise AssertionError(f"EOF before seeing {needle!r}")
        if needle in line:
            return line


def _kill_runner(proc: subprocess.Popen[str], tmp_path: Path) -> None:
    pid_file = tmp_path / "runner.pid"
    if pid_file.is_file():
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    else:
        pid = proc.pid
    os.kill(pid, signal.SIGKILL)
    proc.wait()


def _line_count(path: Path) -> int:
    if not path.is_file():
        return 0
    text = path.read_text(encoding="utf-8")
    if not text:
        return 0
    return len(text.splitlines())


def _append_exec_line(exec_jsonl: Path, record: dict) -> None:
    with exec_jsonl.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def _jobs_layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "done").mkdir()
    (jobs / "running").mkdir()
    exec_jsonl = jobs / "exec.jsonl"
    exec_jsonl.write_text("", encoding="utf-8")
    return jobs, jobs / "done", exec_jsonl


def _cleanup_processes(tmp_path: Path, proc: subprocess.Popen[str] | None) -> None:
    if proc is not None and proc.poll() is None:
        _kill_runner(proc, tmp_path)
    jobs = tmp_path / "jobs"
    running_dir = jobs / "running"
    if running_dir.is_dir():
        for path in running_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                pgid = data.get("pgid")
                if isinstance(pgid, int):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
            except (OSError, ValueError, json.JSONDecodeError):
                pass


@pytest.fixture
def crash_workspace(tmp_path: Path) -> Iterator[Path]:
    (tmp_path / "crash_hooks.py").write_text(_CRASH_HOOKS, encoding="utf-8")
    yield tmp_path


def test_kill_right_after_start(crash_workspace: Path) -> None:
    """Refs #10332 AC6."""
    tmp_path = crash_workspace
    jobs, done, exec_jsonl = _jobs_layout(tmp_path)
    (tmp_path / "crash_hooks.py").write_text(_CRASH_HOOKS, encoding="utf-8")

    proc = _start_runner(tmp_path, exec_jsonl)
    try:
        _read_until(proc, "Loaded exec file (0 tasks)")
        _kill_runner(proc, tmp_path)
        proc = None

        count_path = tmp_path / "A.count"
        _append_exec_line(
            exec_jsonl,
            _jsonl_task("A", f"echo run >> {count_path}", str(jobs / "A.md")),
        )

        proc2 = _start_runner(tmp_path, exec_jsonl)
        _read_until(proc2, "HOOK success A")
        _kill_runner(proc2, tmp_path)

        assert _line_count(count_path) == 1
        assert (done / "A").read_text(encoding="utf-8").strip() == "0"
    finally:
        _cleanup_processes(tmp_path, proc)


def test_kill_while_task_runs(crash_workspace: Path) -> None:
    """Refs #10332 AC7."""
    tmp_path = crash_workspace
    jobs, done, exec_jsonl = _jobs_layout(tmp_path)
    (tmp_path / "crash_hooks.py").write_text(_CRASH_HOOKS, encoding="utf-8")
    fifo = tmp_path / "go.fifo"
    os.mkfifo(fifo)
    stamp = tmp_path / "U.once"
    u_count = tmp_path / "U.count"
    d_count = tmp_path / "D.count"
    u_cmd = (
        f"if [ ! -f {stamp} ]; then touch {stamp}; read _ < {fifo} ; fi; "
        f"echo run >> {u_count}"
    )
    lines = [
        _jsonl_task("U", u_cmd, str(jobs / "U.md")),
        {**_jsonl_task("D", f"echo run >> {d_count}", str(jobs / "D.md")), "depends": ["U"]},
    ]
    exec_jsonl.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

    proc = _start_runner(tmp_path, exec_jsonl)
    try:
        _read_until(proc, "HOOK start U")
        _kill_runner(proc, tmp_path)
        proc = None

        proc2 = _start_runner(tmp_path, exec_jsonl)
        _read_until(proc2, "adopt_orphans: adopted live task")
        with fifo.open("w", encoding="utf-8") as f:
            f.write("go\n")
        _read_until(proc2, "HOOK success D")
        _kill_runner(proc2, tmp_path)

        assert _line_count(u_count) == 2
        assert (done / "U").read_text(encoding="utf-8").strip() == "0"
        assert _line_count(d_count) == 1
    finally:
        _cleanup_processes(tmp_path, proc)


def test_kill_before_done_marker(crash_workspace: Path) -> None:
    """Refs #10332 AC8."""
    tmp_path = crash_workspace
    jobs, done, exec_jsonl = _jobs_layout(tmp_path)
    (tmp_path / "crash_hooks.py").write_text(_CRASH_HOOKS, encoding="utf-8")
    u_count = tmp_path / "U.count"
    d_count = tmp_path / "D.count"
    kill_once = tmp_path / "U.killed_runner"
    u_cmd = (
        f"echo run >> {u_count}; "
        f"if [ ! -f {kill_once} ]; then touch {kill_once}; "
        f"kill -9 \"$(cat {tmp_path}/runner.pid)\"; fi; exit 0"
    )
    lines = [
        _jsonl_task("U", u_cmd, str(jobs / "U.md")),
        {**_jsonl_task("D", f"echo run >> {d_count}", str(jobs / "D.md")), "depends": ["U"]},
    ]
    exec_jsonl.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

    proc = _start_runner(tmp_path, exec_jsonl)
    try:
        assert proc.stderr is not None
        while proc.stderr.readline() != "":
            pass
        proc.wait()

        proc2 = _start_runner(tmp_path, exec_jsonl)
        _read_until(proc2, "HOOK success D")
        _kill_runner(proc2, tmp_path)

        assert _line_count(u_count) == 2
        assert (done / "U").read_text(encoding="utf-8").strip() == "0"
        assert _line_count(d_count) == 1
    finally:
        _cleanup_processes(tmp_path, proc)


def test_kill_after_done_marker(crash_workspace: Path) -> None:
    """Refs #10332 AC9."""
    tmp_path = crash_workspace
    jobs, done, exec_jsonl = _jobs_layout(tmp_path)
    (tmp_path / "crash_hooks.py").write_text(_CRASH_HOOKS, encoding="utf-8")
    u_count = tmp_path / "U.count"
    d_count = tmp_path / "D.count"
    lines = [
        _jsonl_task("U", f"echo run >> {u_count}", str(jobs / "U.md")),
        {**_jsonl_task("D", f"echo run >> {d_count}", str(jobs / "D.md")), "depends": ["U"]},
    ]
    exec_jsonl.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

    proc = _start_runner(tmp_path, exec_jsonl, extra_env={"CRASH_BLOCK_SUCCESS": "U"})
    try:
        _read_until(proc, "HOOK success U")
        _kill_runner(proc, tmp_path)
        proc = None

        proc2 = _start_runner(tmp_path, exec_jsonl)
        _read_until(proc2, "HOOK success D")
        _kill_runner(proc2, tmp_path)

        assert _line_count(u_count) == 1
        assert _line_count(d_count) == 1
        assert not (done / "D").exists() or (done / "D").read_text(encoding="utf-8").strip() == "0"
    finally:
        _cleanup_processes(tmp_path, proc)


def test_kill_between_rerun_decision_and_launch(crash_workspace: Path) -> None:
    """Refs #10332 AC10."""
    tmp_path = crash_workspace
    jobs, done, exec_jsonl = _jobs_layout(tmp_path)
    (tmp_path / "crash_hooks.py").write_text(_CRASH_HOOKS, encoding="utf-8")
    t_count = tmp_path / "T.count"
    dead = subprocess.Popen(["sleep", "60"], start_new_session=True)
    dead_pgid = dead.pid
    os.kill(dead_pgid, signal.SIGKILL)
    dead.wait()
    running_t = jobs / "running" / "T.json"
    running_t.write_text(
        json.dumps(
            {
                "pid": dead.pid,
                "pgid": dead_pgid,
                "engine": "",
                "started_at": "2026-12-19T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    t_cmd = f"echo run >> {t_count}; kill -9 \"$(cat {tmp_path}/runner.pid)\""
    lines = [
        _jsonl_task("G", "true", str(jobs / "G.md")),
        {**_jsonl_task("T", t_cmd, str(jobs / "T.md")), "depends": ["G"]},
    ]
    exec_jsonl.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

    proc = _start_runner(tmp_path, exec_jsonl, extra_env={"CRASH_BLOCK_START": "G"})
    try:
        _read_until(proc, "HOOK start G")
        _kill_runner(proc, tmp_path)
        proc = None

        proc2 = _start_runner(tmp_path, exec_jsonl)
        while proc2.stderr is not None:
            line = proc2.stderr.readline()
            if line == "":
                break
        assert proc2.poll() is not None

        proc3 = _start_runner(tmp_path, exec_jsonl)
        _read_until(proc3, "HOOK failure T")
        _kill_runner(proc3, tmp_path)

        assert _line_count(t_count) == 1
        assert (done / "T").read_text(encoding="utf-8").strip() == DONE_ORPHANED_ON_RESTART
    finally:
        _cleanup_processes(tmp_path, proc)
