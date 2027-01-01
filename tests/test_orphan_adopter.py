"""OrphanAdopter.adopt / reap with real child process groups under tmp_path."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ghdag.core.models.dag import DagConfig, Task
from ghdag.core.vocabulary import DONE_ORPHANED_ON_RESTART
from ghdag.dag._process_host import LocalProcessHost
from ghdag.dag.orphans import OrphanAdopter
from ghdag.io.done import load_done_from_dir
from ghdag.io.task_counts import TaskCounts, read_counts, write_counts
from ghdag.quota import QuotaGate

UUID = "11111111-1111-1111-1111-111111111111"


class Env:
    def __init__(self, root: Path) -> None:
        self.q = root / "q"
        self.q.mkdir()
        self.root = root
        self.procs: list[subprocess.Popen] = []
        self.adopted: dict = {}
        self.failures: list = []
        self.cleaned: list[str] = []
        self.exit_closed: list[tuple] = []
        self.host = LocalProcessHost()
        cfg = DagConfig(
            exec_jsonl_path=self.q / "exec.jsonl",
            exec_done_dir=self.q / "done",
            quota_state_path=self.q / "quota-gate.json",
            kill_grace=0.5,
        )
        self.adopter = OrphanAdopter(
            config=cfg,
            process_host=self.host,
            node_hosts={},
            adopted=self.adopted,
            quota_gate_holder=[QuotaGate(self.q / "quota-gate.json")],
            report_failure=lambda *a: self.failures.append(a),
            cleanup_control_files=self.cleaned.append,
            complete_from_exit=lambda *a: self.exit_closed.append(a) or True,
        )

    def task(self, exclusive: bool = False) -> Task:
        return Task(
            uuid=UUID,
            command="true",
            result_path=str(self.root / "result.txt"),
            annotations={"_exclusive": "true"} if exclusive else {},
        )

    def spawn(self, alive: bool = True) -> int:
        p = subprocess.Popen(["sh", "-c", "sleep 30"], start_new_session=True)
        self.procs.append(p)
        if not alive:
            self.kill(p)
        return p.pid

    def kill(self, p: subprocess.Popen) -> None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()

    def kill_pgid(self, pgid: int) -> None:
        for p in self.procs:
            if p.pid == pgid:
                self.kill(p)

    def exit_file(self, text: str, suffix: str = ".exit") -> Path:
        d = self.q / "running"
        d.mkdir(exist_ok=True)
        path = d / f"{UUID}{suffix}"
        path.write_text(text, encoding="utf-8")
        return path

    def running(
        self, pgid: int, interrupted: bool = False, node: str | None = None
    ) -> Path:
        data: dict = {"pgid": pgid, "started_at": datetime.now(timezone.utc).isoformat()}
        if node is not None:
            data["node"] = node
        if interrupted:
            data["interrupted_at"] = datetime.now(timezone.utc).isoformat()
        return self.running_raw(json.dumps(data))

    def running_raw(self, text: str, uuid: str = UUID) -> Path:
        d = self.q / "running"
        d.mkdir(exist_ok=True)
        path = d / f"{uuid}.json"
        path.write_text(text, encoding="utf-8")
        return path

    def adopt(self, task: Task) -> list[str]:
        return self.adopter.adopt({task.uuid: task})

    def counts(self) -> TaskCounts:
        return read_counts(self.q, UUID)

    def done(self) -> set[str]:
        return load_done_from_dir(self.q / "done")

    def done_code(self) -> str:
        return (self.q / "done" / UUID).read_text(encoding="utf-8").strip()

    def result_text(self) -> str:
        return (self.root / "result.txt").read_text(encoding="utf-8")

    def assert_orphaned(self, path: Path) -> None:
        assert self.done_code() == DONE_ORPHANED_ON_RESTART
        assert self.result_text().startswith("ORPHANED_ON_RESTART")
        assert len(self.failures) == 1
        assert self.failures[0][0] == UUID
        assert self.failures[0][2] == -1
        assert self.cleaned == [UUID]
        assert self.counts() == TaskCounts()

    def assert_rerun_queued(self, path: Path, reruns: int = 1) -> None:
        assert self.counts().interrupted_reruns == reruns
        assert self.counts().rerun_pending is True
        assert not path.exists()
        assert self.done() == set()
        assert self.failures == []

    def wait_gone(self, pgid: int) -> None:
        for _ in range(100):
            if not self.host.group_exists(pgid):
                return
            time.sleep(0.02)
        raise AssertionError("process group still alive")


@pytest.fixture
def env(tmp_path: Path):
    e = Env(tmp_path)
    try:
        yield e
    finally:
        for p in e.procs:
            e.kill(p)


def test_adopt_live_group(env: Env) -> None:
    pgid = env.spawn()
    env.running(pgid)
    assert env.adopt(env.task()) == [UUID]
    assert env.adopted[UUID].pgid == pgid
    assert env.done() == set()


def test_adopt_dead_group_first_time_queues_rerun(env: Env) -> None:
    path = env.running(env.spawn(alive=False))
    assert env.adopt(env.task()) == []
    assert UUID not in env.adopted
    env.assert_rerun_queued(path)


def test_adopt_dead_group_after_limit_orphans(env: Env) -> None:
    write_counts(env.q, UUID, TaskCounts(interrupted_reruns=1, rerun_pending=True))
    path = env.running(env.spawn(alive=False))
    env.adopt(env.task())
    env.assert_orphaned(path)


def test_adopt_dead_group_twice_orphans(env: Env) -> None:
    task = env.task()
    path = env.running(env.spawn(alive=False))
    env.adopt(task)
    env.assert_rerun_queued(path)
    env.running(env.spawn(alive=False))
    env.adopt(task)
    env.assert_orphaned(path)


def test_adopt_dead_exclusive_orphans(env: Env) -> None:
    path = env.running(env.spawn(alive=False))
    env.adopt(env.task(exclusive=True))
    env.assert_orphaned(path)
    assert env.counts() == TaskCounts()


def test_adopt_interrupted_live_group_terminated_and_requeued(env: Env) -> None:
    pgid = env.spawn()
    path = env.running(pgid, interrupted=True)
    assert env.adopt(env.task()) == []
    # adopt() itself must have terminated the group; reap without killing
    proc = next(p for p in env.procs if p.pid == pgid)
    assert proc.wait(timeout=5) in (-signal.SIGTERM, -signal.SIGKILL)
    assert not env.host.group_exists(pgid)
    env.assert_rerun_queued(path)


def test_adopt_interrupted_exclusive_live_is_adopted(env: Env) -> None:
    pgid = env.spawn()
    env.running(pgid, interrupted=True)
    assert env.adopt(env.task(exclusive=True)) == [UUID]
    assert env.adopted[UUID].pgid == pgid
    assert env.host.group_exists(pgid)


def test_adopt_interrupted_exclusive_dead_is_closed(env: Env) -> None:
    path = env.running(env.spawn(alive=False), interrupted=True)
    env.adopt(env.task(exclusive=True))
    env.assert_orphaned(path)
    assert "not rerun after interruption" in env.result_text()


def test_adopt_unknown_uuid_skipped(env: Env) -> None:
    other = "22222222-2222-2222-2222-222222222222"
    path = env.running_raw("{}", uuid=other)
    assert env.adopt(env.task()) == []
    assert path.exists()
    assert env.done() == set()


@pytest.mark.parametrize("body", ["not json", json.dumps({"pgid": "abc"})])
def test_adopt_corrupt_running_file_orphans(env: Env, body: str) -> None:
    path = env.running_raw(body)
    assert env.adopt(env.task()) == []
    env.assert_orphaned(path)


def test_adopt_without_running_dir(env: Env) -> None:
    assert env.adopt(env.task()) == []


def test_reap_live_group_stays_adopted(env: Env) -> None:
    env.running(env.spawn())
    env.adopt(env.task())
    env.adopter.reap()
    assert UUID in env.adopted


def test_reap_exclusive_dead_orphans(env: Env) -> None:
    pgid = env.spawn()
    path = env.running(pgid)
    env.adopt(env.task(exclusive=True))
    env.kill_pgid(pgid)
    env.wait_gone(pgid)
    env.adopter.reap()
    assert UUID not in env.adopted
    env.assert_orphaned(path)


def test_reap_non_exclusive_first_time_queues_rerun(env: Env) -> None:
    pgid = env.spawn()
    path = env.running(pgid)
    env.adopt(env.task())
    env.kill_pgid(pgid)
    env.wait_gone(pgid)
    env.adopter.reap()
    assert UUID not in env.adopted
    env.assert_rerun_queued(path)


def test_reap_non_exclusive_after_limit_orphans(env: Env) -> None:
    write_counts(env.q, UUID, TaskCounts(interrupted_reruns=1, rerun_pending=True))
    pgid = env.spawn()
    path = env.running(pgid)
    env.adopt(env.task())
    env.kill_pgid(pgid)
    env.wait_gone(pgid)
    env.adopter.reap()
    assert UUID not in env.adopted
    env.assert_orphaned(path)


# ------------------------------------------------------- pending launch file


def _pending(env: Env) -> Path:
    return env.running_raw(
        json.dumps({"started_at": datetime.now(timezone.utc).isoformat()})
    )


def _pid_file(env: Env, text: str) -> Path:
    path = env.q / "running" / f"{UUID}.pid"
    path.write_text(text, encoding="utf-8")
    return path


def test_pending_with_live_pid_is_adopted(env: Env) -> None:
    pgid = env.spawn()
    _pending(env)
    _pid_file(env, f"{pgid}\n")
    assert env.adopt(env.task()) == [UUID]
    assert env.adopted[UUID].pgid == pgid


def test_pending_with_dead_pid_non_exclusive_queues_rerun(env: Env) -> None:
    pgid = env.spawn(alive=False)
    path = _pending(env)
    pid_path = _pid_file(env, f"{pgid}\n")
    env.adopt(env.task())
    env.assert_rerun_queued(path)
    assert not pid_path.exists()


def test_pending_with_dead_pid_exclusive_is_orphaned(env: Env) -> None:
    pgid = env.spawn(alive=False)
    path = _pending(env)
    _pid_file(env, f"{pgid}\n")
    env.adopt(env.task(exclusive=True))
    env.assert_orphaned(path)


def test_pending_without_pid_file_is_claimed_and_rerun(env: Env) -> None:
    path = _pending(env)
    env.adopt(env.task())
    env.assert_rerun_queued(path)


def test_pending_claim_is_created_with_dash(env: Env) -> None:
    _pending(env)
    assert env.adopter._pending_pgid(UUID) is None
    assert (env.q / "running" / f"{UUID}.pid").read_text() == "-"
    assert env.adopter._pending_pgid(UUID) is None


def test_pending_with_empty_pid_file_gives_up_after_grace(env: Env) -> None:
    _pending(env)
    _pid_file(env, "")
    assert env.adopter._pending_pgid(UUID) is None


def test_pending_without_pid_file_exclusive_is_orphaned(env: Env) -> None:
    path = _pending(env)
    env.adopt(env.task(exclusive=True))
    env.assert_orphaned(path)


@pytest.mark.parametrize("exclusive", [False, True])
def test_adopt_dead_group_with_exit_code_is_closed_from_it(env: Env, exclusive: bool) -> None:
    path = env.running(env.spawn(alive=False))
    env.exit_file("0\n")
    assert env.adopt(env.task(exclusive=exclusive)) == []
    assert [(c[0], c[3]) for c in env.exit_closed] == [(UUID, 0)]
    assert env.counts() == TaskCounts()
    assert env.failures == []
    assert env.done() == set()
    assert path.exists()  # the callback owns the cleanup


@pytest.mark.parametrize("text", ["garbage", "256", "141", "", "-1", "1234"])
def test_adopt_dead_group_with_unusable_exit_code_reruns(env: Env, text: str) -> None:
    path = env.running(env.spawn(alive=False))
    env.exit_file(text)
    env.adopt(env.task())
    assert env.exit_closed == []
    env.assert_rerun_queued(path)


@pytest.mark.parametrize("text", ["garbage", "256", "141", ""])
def test_adopt_dead_exclusive_with_unusable_exit_code_orphans(env: Env, text: str) -> None:
    path = env.running(env.spawn(alive=False))
    env.exit_file(text)
    env.adopt(env.task(exclusive=True))
    assert env.exit_closed == []
    env.assert_orphaned(path)


def test_exit_code_255_is_unusable_on_ssh_node(env: Env) -> None:
    path = env.running(env.spawn(alive=False), node="n1")
    env.exit_file("255\n")
    env.adopt(env.task())
    assert env.exit_closed == []
    env.assert_rerun_queued(path)


def test_exit_code_255_is_used_without_node(env: Env) -> None:
    env.running(env.spawn(alive=False))
    env.exit_file("255\n")
    env.adopt(env.task())
    assert [c[3] for c in env.exit_closed] == [255]


def test_interrupted_task_with_exit_code_is_rerun(env: Env) -> None:
    path = env.running(env.spawn(alive=False), interrupted=True)
    env.exit_file("0\n")
    env.adopt(env.task())
    assert env.exit_closed == []
    env.assert_rerun_queued(path)


def test_pending_with_dead_pid_and_exit_code_is_closed_from_it(env: Env) -> None:
    pid = env.spawn(alive=False)
    env.running_raw(json.dumps({"started_at": datetime.now(timezone.utc).isoformat()}))
    (env.q / "running" / f"{UUID}.pid").write_text(f"{pid}\n")
    env.exit_file("1\n")
    env.adopt(env.task())
    assert [c[3] for c in env.exit_closed] == [1]


def test_reap_closes_adopted_task_from_exit_code(env: Env) -> None:
    pgid = env.spawn()
    env.running(pgid)
    env.adopt(env.task())
    env.kill_pgid(pgid)
    env.wait_gone(pgid)
    env.exit_file("0\n")
    env.adopter.reap()
    assert UUID not in env.adopted
    assert [(c[0], c[3]) for c in env.exit_closed] == [(UUID, 0)]
    assert env.counts() == TaskCounts()


def test_rerun_removes_exit_files(env: Env) -> None:
    path = env.running(env.spawn(alive=False))
    exit_path = env.exit_file("garbage")
    tmp_path = env.exit_file("0\n", ".exit.tmp")
    env.adopt(env.task())
    env.assert_rerun_queued(path)
    assert not exit_path.exists()
    assert not tmp_path.exists()


def _temp(env: Env, name: str) -> Path:
    d = env.q / "running"
    d.mkdir(exist_ok=True)
    path = d / name
    path.write_bytes(b"")
    return path


def test_leftover_temp_without_record_is_removed(env: Env) -> None:
    tmp = _temp(env, f".{UUID}.json.abcd1234.tmp")
    assert env.adopt(env.task()) == []
    assert not tmp.exists()
    assert env.done() == set()
    assert env.failures == []
    assert env.counts() == TaskCounts()


def test_leftover_temp_next_to_dead_record_is_removed_and_rerun_queued(env: Env) -> None:
    tmp = _temp(env, f".{UUID}.json.abcd1234.tmp")
    path = env.running(env.spawn(alive=False))
    env.adopt(env.task())
    assert not tmp.exists()
    env.assert_rerun_queued(path)


def test_non_matching_files_are_kept(env: Env) -> None:
    keep = [
        _temp(env, f"{UUID}.exit.tmp"),
        _temp(env, f".{UUID}.pid.abcd1234.tmp"),
        _temp(env, f".{UUID}.json.tmp"),
        _temp(env, "notes.tmp"),
    ]
    live = env.running(env.spawn(alive=True))
    assert env.adopt(env.task()) == [UUID]
    for p in [*keep, live]:
        assert p.exists()


def test_leftover_removal_failure_is_logged_and_adopt_continues(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    name = f".{UUID}.json.abcd1234.tmp"
    _temp(env, name)
    path = env.running(env.spawn(alive=False))
    real_unlink = Path.unlink

    def fake_unlink(self, *a, **kw):
        if self.name == name:
            raise OSError("denied")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", fake_unlink)
    with caplog.at_level("WARNING", logger="ghdag.dag.orphans"):
        env.adopt(env.task())
    assert "cannot remove leftover temp file" in caplog.text
    env.assert_rerun_queued(path)


def test_invalid_started_at_logs_info_not_warning(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.running_raw(json.dumps({"pgid": env.spawn(alive=True), "started_at": "not-a-date"}))
    with caplog.at_level("INFO", logger="ghdag.dag.orphans"):
        env.adopt(env.task())
    records = [r for r in caplog.records if "invalid started_at" in r.getMessage()]
    assert records and all(r.levelname == "INFO" for r in records)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
