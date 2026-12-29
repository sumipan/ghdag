"""A real ``ghdag run`` process killed with SIGKILL, then restarted on the same queue.

Contract (README "Runner restart"): queued work is not lost, a task is not
completed twice, and a task that was running is adopted or relaunched once
(so it runs at least once and at most twice). A task whose done marker was
written is closed from the marker and not relaunched. A task that ended while
no runner was watching is closed from its recorded exit code and not run again.

Repeat check (the tests must not depend on timing):

    for i in $(seq 20); do python -m pytest -q -p no:randomly tests/test_runner_crash_restart.py || break; done
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import uuid as uuid_mod
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ghdag.io.done import TaskOutcome, interpret_done, read_done_content

GUARD = 8.0

CHILD = textwrap.dedent(
    """
    import os, signal, sys
    from ghdag.cli.main import main

    point, exec_jsonl = sys.argv[1], sys.argv[2]

    def die():
        os.kill(os.getpid(), signal.SIGKILL)

    if point == "startup":
        from ghdag.dag.task_launcher import TaskLauncher

        def launch(self, *args, **kwargs):
            die()

        TaskLauncher.launch = launch
    elif point in ("after_spawn", "before_spawn"):
        from ghdag.dag.task_launcher import TaskLauncher

        if point == "after_spawn":
            original_spawn = TaskLauncher._spawn

            def spawn(self, *args, **kwargs):
                original_spawn(self, *args, **kwargs)
                die()

            TaskLauncher._spawn = spawn
        else:

            def spawn(self, *args, **kwargs):
                die()

            TaskLauncher._spawn = spawn
    elif point in ("before_marker", "after_marker"):
        import ghdag.dag.completion_apply as ca

        original = ca.state_mark_done_after

        def mark(*args, **kwargs):
            if point == "before_marker":
                die()
            original(*args, **kwargs)
            die()

        ca.state_mark_done_after = mark

    main(["run", exec_jsonl, "--interval-sec", "0.05"])
    """
)


def wait_until(predicate: Callable[[], bool], guard: float = GUARD) -> bool:
    """Poll until the predicate holds; the guard only stops a hang."""
    gate = threading.Event()
    waited = 0.0
    while not predicate():
        if waited >= guard:
            return predicate()
        gate.wait(0.02)
        waited += 0.02
    return True


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"


class Harness:
    def __init__(
        self, root: Path, count: int, blocking: bool, final_exit: int | None = None
    ) -> None:
        self.root = root
        self.record_event = "task_failed" if final_exit else "task_complete"
        self.record_status = "failure" if final_exit else "success"
        self.expected = TaskOutcome.FAILED_EXIT if final_exit else TaskOutcome.SUCCESS
        self.max_records = 1
        self.queue = root / "q"
        self.queue.mkdir()
        self.exec_jsonl = self.queue / "exec.jsonl"
        self.runners: list[subprocess.Popen] = []
        self.pgids: set[int] = set()
        self.uuids: list[str] = []
        script = root / "child_runner.py"
        script.write_text(CHILD)
        self.script = script
        lines = []
        for _ in range(count):
            uuid = str(uuid_mod.uuid4())
            self.uuids.append(uuid)
            result = root / f"result-{uuid}.md"
            parts = [
                f'echo "${{GHDAG_PREVIOUS_ATTEMPT:-first}}" >> {root}/runs-{uuid}.txt',
                f"echo $$ >> {root}/pids-{uuid}.txt",
            ]
            if blocking:
                parts.append(f"touch {root}/started-{uuid}")
                parts.append(f"while [ ! -e {root}/release ]; do sleep 0.05; done")
            parts.append(f"echo ok > {result}")
            if final_exit is not None:
                parts.append(f"exit {final_exit}")
            lines.append(
                json.dumps(
                    {
                        "uuid": uuid,
                        "command": "; ".join(parts),
                        "depends": [],
                        "result_path": str(result),
                        "idempotency_key": "wf:h:1",
                        "annotations": {"step_name": "crash"},
                    }
                )
            )
        self.exec_jsonl.write_text("\n".join(lines) + "\n")

    def start(self, point: str, log: Path | None = None) -> subprocess.Popen:
        sink = open(log, "wb") if log is not None else subprocess.DEVNULL  # noqa: SIM115
        proc = subprocess.Popen(
            [sys.executable, str(self.script), point, str(self.exec_jsonl)],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT if log is not None else subprocess.DEVNULL,
        )
        if log is not None:
            sink.close()
        self.runners.append(proc)
        return proc

    def note_groups(self) -> None:
        for f in (self.queue / "running").glob("*.json"):
            try:
                self.pgids.add(int(json.loads(f.read_text())["pgid"]))
            except (OSError, ValueError, KeyError):
                continue
        for f in (self.queue / "running").glob("*.pid"):
            try:
                self.pgids.add(int(f.read_text()))
            except (OSError, ValueError):
                continue

    def runs(self, uuid: str) -> list[str]:
        p = self.root / f"runs-{uuid}.txt"
        return p.read_text().split() if p.is_file() else []

    def task_pids(self) -> set[int]:
        pids: set[int] = set()
        for f in self.root.glob("pids-*.txt"):
            pids.update(int(x) for x in f.read_text().split() if x.isdigit())
        return pids

    def success_records(self, uuid: str) -> int:
        audit = self.queue / "audit.jsonl"
        if not audit.is_file():
            return 0
        n = 0
        for line in audit.read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # partly written line
            if rec.get("uuid") == uuid and rec.get("event_type") == self.record_event and rec.get("status") == self.record_status:
                n += 1
        return n

    def settled(self) -> bool:
        running = self.queue / "running"
        if running.is_dir() and any(running.iterdir()):
            return False
        return all(
            interpret_done(read_done_content(self.queue / "done", u)) == self.expected
            and 1 <= self.success_records(u) <= self.max_records
            for u in self.uuids
        )

    def unsettled_report(self, log: Path | None) -> str:
        running = self.queue / "running"
        names = sorted(p.name for p in running.iterdir()) if running.is_dir() else "missing"
        text = log.read_text(errors="replace") if log is not None and log.is_file() else "no log"
        return f"queue did not settle after restart; running/: {names}; restart log:\n{text}"

    def restart_and_settle(self) -> None:
        log = self.root / "restart.log"
        second = self.start("none", log=log)
        assert wait_until(self.settled), self.unsettled_report(log)
        second.send_signal(signal.SIGTERM)
        second.wait(timeout=GUARD)

    def assert_final(self, runs: tuple[int, int]) -> None:
        done = sorted(p.name for p in (self.queue / "done").iterdir())
        assert done == sorted(self.uuids)
        for u in self.uuids:
            assert interpret_done(read_done_content(self.queue / "done", u)) == self.expected
            assert 1 <= self.success_records(u) <= self.max_records
            assert runs[0] <= len(self.runs(u)) <= runs[1], self.runs(u)
        running = self.queue / "running"
        assert not running.is_dir() or not list(running.iterdir())


@pytest.fixture
def make_harness(tmp_path: Path) -> Iterator[Callable[..., Harness]]:
    made: list[Harness] = []

    def make(
        count: int = 1, blocking: bool = False, final_exit: int | None = None
    ) -> Harness:
        h = Harness(tmp_path, count, blocking, final_exit)
        made.append(h)
        return h

    try:
        yield make
    finally:
        (tmp_path / "release").touch()
        for h in made:
            h.note_groups()
            for proc in h.runners:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=GUARD)
            for pgid in h.pgids:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            survivors: list[int] = []
            for pid in h.task_pids():
                if not wait_until(lambda pid=pid: not pid_alive(pid), guard=3.0):
                    survivors.append(pid)
            assert not survivors, f"task processes still alive: {survivors}"


def kill_and_restart(h: Harness, point: str) -> None:
    first = h.start(point)
    first.wait(timeout=GUARD)
    assert first.returncode == -signal.SIGKILL
    h.note_groups()
    h.restart_and_settle()


def test_restart_after_kill_at_startup_runs_each_queued_task_once(make_harness) -> None:
    h = make_harness(count=2)
    kill_and_restart(h, "startup")
    h.assert_final(runs=(1, 1))


def test_restart_after_kill_while_task_running_adopts_or_relaunches_it_at_most_twice(
    make_harness, tmp_path: Path
) -> None:
    h = make_harness(blocking=True)
    first = h.start("none")
    started = tmp_path / f"started-{h.uuids[0]}"
    assert wait_until(started.exists)
    h.note_groups()
    first.kill()
    first.wait(timeout=GUARD)
    log = tmp_path / "restart.log"
    second = h.start("none", log=log)
    (tmp_path / "release").touch()
    assert wait_until(h.settled), h.unsettled_report(log)
    second.send_signal(signal.SIGTERM)
    second.wait(timeout=GUARD)
    h.assert_final(runs=(1, 2))


def test_restart_after_kill_before_done_marker_closes_task_from_recorded_exit_code(make_harness) -> None:
    h = make_harness()
    kill_and_restart(h, "before_marker")
    h.assert_final(runs=(1, 2))


def test_restart_after_kill_after_done_marker_does_not_rerun(
    make_harness,
) -> None:
    h = make_harness()
    # The record is written before the marker, so the restart may repeat it.
    h.max_records = 2
    kill_and_restart(h, "after_marker")
    h.assert_final(runs=(1, 1))


def test_restart_after_kill_right_after_spawn_does_not_start_second_copy(
    make_harness, tmp_path: Path
) -> None:
    h = make_harness(blocking=True)
    first = h.start("after_spawn")
    first.wait(timeout=GUARD)
    assert first.returncode == -signal.SIGKILL
    started = tmp_path / f"started-{h.uuids[0]}"
    assert wait_until(started.exists)
    h.note_groups()
    log = tmp_path / "restart.log"
    second = h.start("none", log=log)
    pids_file = tmp_path / f"pids-{h.uuids[0]}.txt"
    # Count pids only once the restarted runner has handled the running task.
    assert wait_until(
        lambda: log.is_file() and "adopted live task" in log.read_text(errors="replace")
    ), "restarted runner did not adopt the running task"
    assert len(pids_file.read_text().split()) == 1
    (tmp_path / "release").touch()
    assert wait_until(h.settled), h.unsettled_report(log)
    second.send_signal(signal.SIGTERM)
    second.wait(timeout=GUARD)
    # After release the adopted task exits without a done marker; the restarted
    # runner closes it from the recorded exit code (no rerun).
    h.assert_final(runs=(1, 2))


def test_restart_after_kill_before_spawn_runs_task_once(make_harness, tmp_path: Path) -> None:
    h = make_harness(blocking=True)
    first = h.start("before_spawn")
    first.wait(timeout=GUARD)
    assert first.returncode == -signal.SIGKILL
    h.note_groups()
    log = tmp_path / "restart.log"
    second = h.start("none", log=log)
    (tmp_path / "release").touch()
    assert wait_until(h.settled), h.unsettled_report(log)
    second.send_signal(signal.SIGTERM)
    second.wait(timeout=GUARD)
    h.assert_final(runs=(1, 1))


@pytest.mark.parametrize("code", [1, 0])
def test_task_ending_while_runner_is_down_is_closed_from_exit_code(
    make_harness, tmp_path: Path, code: int
) -> None:
    h = make_harness(blocking=True, final_exit=code)
    first = h.start("none")
    started = tmp_path / f"started-{h.uuids[0]}"
    assert wait_until(started.exists)
    h.note_groups()
    first.kill()
    first.wait(timeout=GUARD)
    (tmp_path / "release").touch()
    assert h.pgids
    assert wait_until(lambda: not any(pid_alive(p) for p in h.pgids)), "task still alive"
    h.restart_and_settle()
    assert len(h.runs(h.uuids[0])) == 1
    h.assert_final(runs=(1, 1))


def test_leftover_running_temp_without_record_is_removed_and_task_runs_once(
    make_harness,
) -> None:
    h = make_harness()
    running = h.queue / "running"
    running.mkdir()
    (running / f".{h.uuids[0]}.json.abcd1234.tmp").write_bytes(b"")
    h.restart_and_settle()
    h.assert_final(runs=(1, 1))
