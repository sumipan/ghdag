"""Main-thread behaviour of DagEngine.run: ordering, shutdown, gate, cancel, limits.

Repeat check (the tests must not depend on timing):

    for i in $(seq 20); do python -m pytest -q -p no:randomly tests/test_dag_engine_run_loop.py || break; done
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid as uuid_mod
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ghdag.core.vocabulary import DONE_CANCELLED, DONE_DEP_FAILED
from ghdag.dag import DagConfig, DagEngine, request_cancel
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.hooks import DefaultHooks
from ghdag.io.audit import AuditWriteError


@pytest.fixture(autouse=True)
def _restore_signal_handlers() -> Iterator[None]:
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.fixture(autouse=True)
def _no_leaked_threads_or_children(tmp_path: Path) -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    leaked = []
    for t in threading.enumerate():
        if t in before:
            continue
        t.join(timeout=1)
        if t.is_alive():
            leaked.append(t.name)
    assert not leaked, f"threads still alive after test: {leaked}"
    running = [pid for f in tmp_path.glob("*.pid") if (pid := pid_of(f)) is not None and alive(pid)]
    assert not running, f"child processes still alive after test: {running}"


def stop() -> None:
    """Call the handler the running engine installed (no real signal is sent)."""
    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # type: ignore[operator]


class Hooks(DefaultHooks):
    """Records calls with monotonic stamps and runs per-event callbacks."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, float]] = []
        self.dep_failed: list[tuple[str, str]] = []
        self.shutdowns: list[int] = []
        self.callbacks: dict[tuple[str, str], Callable[[], None]] = {}

    def _rec(self, name: str, uuid: str) -> None:
        self.events.append((name, uuid, time.monotonic()))
        cb = self.callbacks.get((name, uuid))
        if cb is not None:
            cb()

    def stamp(self, name: str, uuid: str) -> float:
        return next(t for n, u, t in self.events if n == name and u == uuid)

    def has(self, name: str, uuid: str) -> bool:
        return any(n == name and u == uuid for n, u, _ in self.events)

    def on_task_start(self, uuid, task):
        self._rec("start", uuid)

    def on_task_success(self, uuid, task, metrics):
        self._rec("success", uuid)

    def on_task_failure(self, uuid, task, returncode, stderr_text, metrics):
        self._rec("failure", uuid)

    def on_task_cancelled(self, uuid, task):
        self._rec("cancelled", uuid)

    def on_task_dep_failed(self, uuid, task, failed_dep):
        self.dep_failed.append((uuid, failed_dep))
        self._rec("dep_failed", uuid)

    def on_shutdown(self, signum):
        self.shutdowns.append(signum)


def record(
    tmp_path: Path, name: str, command: str, depends: list[str] | None = None, **ann: str
) -> dict:
    uuid = str(uuid_mod.uuid4())
    result = tmp_path / f"result-{uuid}.md"
    return {
        "uuid": uuid,
        "command": command.replace("RESULT", str(result)),
        "depends": depends or [],
        "result_path": str(result),
        "idempotency_key": "wf:h:1",
        "annotations": {"step_name": name, **ann},
    }


def quick(tmp_path: Path, name: str, depends: list[str] | None = None, nap: float = 0.1, **ann: str) -> dict:
    return record(tmp_path, name, f"sleep {nap}; echo ok > RESULT", depends, **ann)


def write_exec(tmp_path: Path, *records: dict) -> Path:
    path = tmp_path / "exec.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def append_exec(path: Path, rec: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    st = path.stat()
    # Guarantee a distinct mtime even on coarse filesystem clocks.
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 50_000_000))


def marker(tmp_path: Path, uuid: str) -> str | None:
    p = tmp_path / "done" / uuid
    return p.read_text(encoding="utf-8") if p.exists() else None


def run_engine(tmp_path: Path, hooks: Hooks, timeout: float = 15.0, **cfg) -> DagEngine:
    config = DagConfig(
        exec_jsonl_path=tmp_path / "exec.jsonl",
        poll_interval=0.02,
        launch_stagger=0.0,
        **cfg,
    )
    engine = DagEngine(config, hooks)
    timed_out = threading.Event()

    def fire() -> None:
        timed_out.set()
        stop()
        stop()

    timer = threading.Timer(timeout, fire)
    timer.start()
    try:
        engine.run()
    finally:
        timer.cancel()
    assert not timed_out.is_set(), "engine did not stop in time"
    return engine


def _proc_state(pid: int) -> str | None:
    """State letter from ``/proc/<pid>/stat``, or None when it cannot be read."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return None


def _ps_state(pid: int) -> str:
    """State from ``ps``; an empty string when the process does not exist."""
    result = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child that nobody reaped is a zombie: gone for our purposes.
    state = _proc_state(pid)
    if state is None:
        state = _ps_state(pid)
    return bool(state) and not state.startswith("Z")


@pytest.mark.skipif(shutil.which("ps") is None, reason="ps not available")
def test_alive_fallback_reports_unreaped_killed_child_as_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(f"{__name__}._proc_state", lambda pid: None)
    proc = subprocess.Popen(["sleep", "30"])
    try:
        proc.send_signal(signal.SIGKILL)
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
        assert alive(proc.pid) is False
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(shutil.which("ps") is None, reason="ps not available")
def test_alive_fallback_reports_running_child_as_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(f"{__name__}._proc_state", lambda pid: None)
    proc = subprocess.Popen(["sleep", "30"])
    try:
        assert alive(proc.pid) is True
    finally:
        proc.kill()
        proc.wait()


def pid_of(path: Path) -> int | None:
    """Pid written to ``path``, or None while the file is missing or still empty."""
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_dependents_start_after_dependencies_succeed(tmp_path: Path) -> None:
    a = quick(tmp_path, "a")
    b = quick(tmp_path, "b", [a["uuid"]])
    c = quick(tmp_path, "c", [a["uuid"]])
    d = quick(tmp_path, "d", [c["uuid"]])
    write_exec(tmp_path, a, b, c, d)
    hooks = Hooks()
    hooks.callbacks[("success", d["uuid"])] = stop
    run_engine(tmp_path, hooks)
    for task in (a, b, c, d):
        assert marker(tmp_path, task["uuid"]) == "0"
    for task in (b, c, d):
        for dep in task["depends"]:
            assert hooks.stamp("success", dep) <= hooks.stamp("start", task["uuid"])


def test_dependent_of_failed_task_is_dep_failed_without_start(tmp_path: Path) -> None:
    f = record(tmp_path, "f", "exit 1")
    g = quick(tmp_path, "g", [f["uuid"]])
    write_exec(tmp_path, f, g)
    hooks = Hooks()
    hooks.callbacks[("dep_failed", g["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert marker(tmp_path, g["uuid"]) == DONE_DEP_FAILED
    assert hooks.dep_failed == [(g["uuid"], f["uuid"])]
    assert not hooks.has("start", g["uuid"])


def test_shutdown_terminates_running_tasks_and_stops_launching(tmp_path: Path) -> None:
    tasks = [
        record(tmp_path, n, f"echo $$ > {tmp_path}/{n}.pid; exec sleep 30") for n in ("p", "q")
    ]
    path = write_exec(tmp_path, *tasks)
    late = quick(tmp_path, "late")
    hooks = Hooks()
    both_started = threading.Event()

    def on_start() -> None:
        started = {u for n, u, _ in hooks.events if n == "start"}
        if len(started) >= 2:
            both_started.set()

    for t in tasks:
        hooks.callbacks[("start", t["uuid"])] = on_start

    def pids_written() -> bool:
        return all(pid_of(tmp_path / f"{n}.pid") is not None for n in "pq")

    def watch() -> None:
        # Bounded only by run_engine's safety timer, which stops the engine.
        both_started.wait()
        while not pids_written():
            time.sleep(0.01)
        stop()
        append_exec(path, late)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        run_engine(tmp_path, hooks)
    finally:
        both_started.set()
        watcher.join(timeout=5)
    assert not watcher.is_alive()
    for n in "pq":
        pid = pid_of(tmp_path / f"{n}.pid")
        assert pid is not None and not alive(pid)
    assert not hooks.has("start", late["uuid"])
    assert hooks.shutdowns == [signal.SIGTERM]


def test_shutdown_returns_while_only_exclusive_task_runs(tmp_path: Path) -> None:
    x = quick(tmp_path, "x", nap=0.5, _exclusive="true")
    write_exec(tmp_path, x)
    hooks = Hooks()
    hooks.callbacks[("start", x["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert marker(tmp_path, x["uuid"]) is None
    assert hooks.shutdowns == [signal.SIGTERM]
    # The detached exclusive process finishes on its own.
    assert wait_for(lambda: Path(x["result_path"]).exists())


def test_second_signal_forces_shutdown(tmp_path: Path) -> None:
    t = record(tmp_path, "t", f"echo $$ > {tmp_path}/t.pid; exec sleep 30")
    write_exec(tmp_path, t)
    hooks = Hooks()

    def twice() -> None:
        assert wait_for(lambda: pid_of(tmp_path / "t.pid") is not None)
        stop()
        stop()

    def on_start() -> None:
        # The start hook runs before the process spawns, so signal from a thread.
        threading.Thread(target=twice, daemon=True).start()

    hooks.callbacks[("start", t["uuid"])] = on_start
    run_engine(tmp_path, hooks, task_timeout=60)
    assert hooks.shutdowns == [signal.SIGTERM]
    # Forced shutdown leaves the child for the next runner to adopt; clean it up.
    pid = pid_of(tmp_path / "t.pid")
    assert pid is not None
    if alive(pid):
        os.kill(pid, signal.SIGKILL)
        assert wait_for(lambda: not alive(pid))


def test_exclusive_task_waits_for_running_and_blocks_later_tasks(tmp_path: Path) -> None:
    a = quick(tmp_path, "a", nap=0.4)
    x = quick(tmp_path, "x", nap=0.3, _exclusive="true")
    b = quick(tmp_path, "b")
    path = write_exec(tmp_path, a)
    hooks = Hooks()

    def add_rest() -> None:
        append_exec(path, x)
        append_exec(path, b)

    hooks.callbacks[("start", a["uuid"])] = add_rest
    hooks.callbacks[("success", b["uuid"])] = stop
    state_file = tmp_path / "exclusive.json"
    seen: set[str] = set()
    sampling = threading.Event()

    def sample() -> None:
        while not sampling.is_set():
            try:
                seen.add(json.loads(state_file.read_text())["state"])
            except (OSError, ValueError):
                pass
            time.sleep(0.005)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        run_engine(tmp_path, hooks)
    finally:
        sampling.set()
        sampler.join(timeout=2)
    assert hooks.stamp("success", a["uuid"]) <= hooks.stamp("start", x["uuid"])
    assert hooks.stamp("success", x["uuid"]) <= hooks.stamp("start", b["uuid"])
    assert {"waiting", "running"} <= seen
    assert not state_file.exists()


def test_cancel_marker_cancels_running_task(tmp_path: Path) -> None:
    t = record(tmp_path, "t", "sleep 30")
    write_exec(tmp_path, t)
    hooks = Hooks()
    hooks.callbacks[("start", t["uuid"])] = lambda: request_cancel(tmp_path, t["uuid"])
    hooks.callbacks[("cancelled", t["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert marker(tmp_path, t["uuid"]) == DONE_CANCELLED


def test_cancel_marker_cancels_exclusive_task_waiting_at_gate(tmp_path: Path) -> None:
    a = record(tmp_path, "a", "sleep 30")
    x = quick(tmp_path, "x", _exclusive="true")
    path = write_exec(tmp_path, a)
    hooks = Hooks()
    hooks.callbacks[("start", a["uuid"])] = lambda: append_exec(path, x)
    hooks.callbacks[("cancelled", x["uuid"])] = lambda: request_cancel(tmp_path, a["uuid"])
    hooks.callbacks[("cancelled", a["uuid"])] = stop
    state_file = tmp_path / "exclusive.json"

    def cancel_when_waiting() -> None:
        def waiting() -> bool:
            try:
                return json.loads(state_file.read_text()) == {"uuid": x["uuid"], "state": "waiting"}
            except (OSError, ValueError):
                return False

        if wait_for(waiting):
            request_cancel(tmp_path, x["uuid"])

    watcher = threading.Thread(target=cancel_when_waiting, daemon=True)
    watcher.start()
    run_engine(tmp_path, hooks)
    watcher.join(timeout=5)
    assert marker(tmp_path, x["uuid"]) == DONE_CANCELLED
    assert hooks.has("cancelled", x["uuid"])
    assert not hooks.has("start", x["uuid"])


def test_exec_file_created_and_extended_while_running(tmp_path: Path) -> None:
    first = quick(tmp_path, "first")
    second = quick(tmp_path, "second")
    path = tmp_path / "exec.jsonl"
    hooks = Hooks()
    hooks.callbacks[("start", first["uuid"])] = lambda: append_exec(path, second)
    hooks.callbacks[("success", second["uuid"])] = stop
    writer = threading.Timer(0.3, lambda: write_exec(tmp_path, first))
    writer.start()
    try:
        run_engine(tmp_path, hooks)
    finally:
        writer.cancel()
    assert marker(tmp_path, first["uuid"]) == "0"
    assert marker(tmp_path, second["uuid"]) == "0"


def test_line_appended_during_completion_is_reloaded_before_launch(tmp_path: Path) -> None:
    first = quick(tmp_path, "first")
    second = quick(tmp_path, "second", [first["uuid"]])
    path = write_exec(tmp_path, first)
    hooks = Hooks()
    hooks.callbacks[("success", first["uuid"])] = lambda: append_exec(path, second)
    hooks.callbacks[("success", second["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert hooks.stamp("success", first["uuid"]) <= hooks.stamp("start", second["uuid"])
    assert marker(tmp_path, second["uuid"]) == "0"


def intervals(hooks: Hooks, tasks: list[dict]) -> list[tuple[float, float]]:
    return sorted((hooks.stamp("start", t["uuid"]), hooks.stamp("success", t["uuid"])) for t in tasks)


def test_max_concurrency_one_serialises_tasks(tmp_path: Path) -> None:
    tasks = [quick(tmp_path, n, nap=0.2) for n in "abc"]
    write_exec(tmp_path, *tasks)
    hooks = Hooks()
    hooks.callbacks[("success", tasks[-1]["uuid"])] = stop
    run_engine(tmp_path, hooks, max_concurrency=1)
    spans = intervals(hooks, tasks)
    assert len(spans) == 3
    for (_, end), (start, _) in zip(spans, spans[1:]):
        assert end <= start


def test_serialize_mutating_separates_mutating_tasks_only(tmp_path: Path) -> None:
    m1 = quick(tmp_path, "m1", nap=0.4, _mutates="true")
    m2 = quick(tmp_path, "m2", nap=0.4, _mutates="true")
    n = quick(tmp_path, "n", nap=0.4)
    write_exec(tmp_path, m1, m2, n)
    hooks = Hooks()
    done = {m["uuid"] for m in (m1, m2, n)}

    def stop_when_all() -> None:
        if done <= {u for name, u, _ in hooks.events if name == "success"}:
            stop()

    for t in (m1, m2, n):
        hooks.callbacks[("success", t["uuid"])] = stop_when_all
    run_engine(tmp_path, hooks, serialize_mutating=True)
    (_, first_end), (second_start, _) = intervals(hooks, [m1, m2])
    assert first_end <= second_start
    assert hooks.stamp("start", n["uuid"]) < hooks.stamp("success", m1["uuid"])


_OVERLOADED_JSON = json.dumps(
    {"type": "result", "is_error": True, "result": "API overloaded, try later"}
)


def _engine_error_task(tmp_path: Path, *, fail_always: bool, depends=None) -> dict:
    flag = tmp_path / "first-attempt-done"
    fail = f"printf '%s\\n' '{_OVERLOADED_JSON}'; exit 1"
    if fail_always:
        command = fail
    else:
        command = f"if [ -e {flag} ]; then echo ok > RESULT; else touch {flag}; {fail}; fi"
    rec = record(tmp_path, "flaky", command, depends)
    rec["engine"] = "claude"
    return rec


def _starts(hooks: Hooks, uuid: str) -> int:
    return sum(1 for n, u, _ in hooks.events if n == "start" and u == uuid)


def test_retryable_engine_error_is_relaunched_and_dependent_waits(tmp_path: Path) -> None:
    a = _engine_error_task(tmp_path, fail_always=False)
    b = quick(tmp_path, "b", [a["uuid"]])
    write_exec(tmp_path, a, b)
    hooks = Hooks()
    hooks.callbacks[("success", b["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert _starts(hooks, a["uuid"]) == 2
    assert marker(tmp_path, a["uuid"]) == "0"
    assert not hooks.has("failure", a["uuid"])
    assert hooks.stamp("success", a["uuid"]) <= hooks.stamp("start", b["uuid"])
    assert _starts(hooks, b["uuid"]) == 1


def test_engine_error_twice_ends_with_final_marker(tmp_path: Path) -> None:
    a = _engine_error_task(tmp_path, fail_always=True)
    write_exec(tmp_path, a)
    hooks = Hooks()
    hooks.callbacks[("failure", a["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert _starts(hooks, a["uuid"]) == 2
    assert marker(tmp_path, a["uuid"]) == "ENGINE_ERROR_FINAL"


def test_retry_count_left_by_earlier_runner_is_honoured(tmp_path: Path) -> None:
    a = _engine_error_task(tmp_path, fail_always=True)
    write_exec(tmp_path, a)
    counts = tmp_path / "task-counts"
    counts.mkdir()
    (counts / f"{a['uuid']}.json").write_text(
        json.dumps({"version": 1, "repair_turns": 0, "interrupted_reruns": 0,
                    "rerun_pending": False, "engine_retries": 1}),
        encoding="utf-8",
    )
    hooks = Hooks()
    hooks.callbacks[("failure", a["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert _starts(hooks, a["uuid"]) == 1
    assert marker(tmp_path, a["uuid"]) == "ENGINE_ERROR_FINAL"


def test_dep_failed_record_failure_writes_no_marker(tmp_path: Path) -> None:
    f = record(tmp_path, "f", "exit 1")
    g = quick(tmp_path, "g", [f["uuid"]])
    write_exec(tmp_path, f, g)
    audit = tmp_path / "audit.jsonl"

    class Audited(Hooks):
        def on_task_dep_failed(self, uuid, task, failed_dep):
            super().on_task_dep_failed(uuid, task, failed_dep)
            AuditHooks(audit).on_task_dep_failed(uuid, task, failed_dep)

    hooks = Audited()

    def unwritable() -> None:
        audit.unlink(missing_ok=True)
        audit.mkdir()

    hooks.callbacks[("dep_failed", g["uuid"])] = unwritable
    with pytest.raises(AuditWriteError):
        run_engine(tmp_path, hooks)
    assert marker(tmp_path, g["uuid"]) is None


def _running_json(tmp_path: Path, uuid: str) -> dict | None:
    p = tmp_path / "running" / f"{uuid}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def test_breaker_trip_waits_for_running_task_and_starts_nothing_new(tmp_path: Path) -> None:
    long_task = record(tmp_path, "long", "sleep 1; echo ok > RESULT")
    f1 = record(tmp_path, "f1", "sleep 0.1; exit 1")
    f2 = record(tmp_path, "f2", "sleep 0.1; exit 1")
    q = record(tmp_path, "q", "echo ok > RESULT", depends=[long_task["uuid"]])
    write_exec(tmp_path, long_task, f1, f2, q)
    hooks = Hooks()
    seen: list[dict] = []

    def snap() -> None:
        seen.append(_running_json(tmp_path, long_task["uuid"]) or {})

    hooks.callbacks[("failure", f2["uuid"])] = snap
    run_engine(
        tmp_path, hooks, max_consecutive_failures=2, max_concurrency=3, task_timeout=None
    )
    assert not hooks.has("start", q["uuid"])
    assert marker(tmp_path, long_task["uuid"]) == "0"
    assert hooks.has("success", long_task["uuid"])
    assert hooks.shutdowns == []
    assert all("interrupted_at" not in s for s in seen)
    assert (tmp_path / f"result-{long_task['uuid']}.md").read_text().strip() == "ok"


def test_first_signal_during_breaker_wait_terminates_task(tmp_path: Path) -> None:
    long_task = record(tmp_path, "long", f"echo $$ > {tmp_path}/long.pid; exec sleep 30")
    f1 = record(tmp_path, "f1", "sleep 0.1; exit 1")
    f2 = record(tmp_path, "f2", "sleep 0.1; exit 1")
    write_exec(tmp_path, long_task, f1, f2)
    hooks = Hooks()
    seen: list[dict] = []

    def after_trip() -> None:
        def go() -> None:
            while pid_of(tmp_path / "long.pid") is None:
                time.sleep(0.01)
            time.sleep(0.2)
            seen.append(_running_json(tmp_path, long_task["uuid"]) or {})
            stop()

        threading.Thread(target=go, daemon=True).start()

    hooks.callbacks[("failure", f2["uuid"])] = after_trip
    run_engine(
        tmp_path, hooks, max_consecutive_failures=2, max_concurrency=3, task_timeout=None
    )
    pid = pid_of(tmp_path / "long.pid")
    assert pid is not None and not alive(pid)
    assert hooks.shutdowns == [signal.SIGTERM]
    assert marker(tmp_path, long_task["uuid"]) is None
    assert "interrupted_at" in (_running_json(tmp_path, long_task["uuid"]) or {})


def test_skipped_line_audit_head_has_no_token_fragment(tmp_path: Path) -> None:
    token = "ghp_" + "A" * 36
    bad = "{bad " + "x" * 185 + token
    assert bad.index(token) == 190
    rec = quick(tmp_path, "a")
    path = write_exec(tmp_path, rec)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(bad + "\n")
    hooks = Hooks()
    hooks.callbacks[("success", rec["uuid"])] = stop
    engine = run_engine(tmp_path, hooks)
    audit = Path(DagConfig(exec_jsonl_path=tmp_path / "exec.jsonl").audit_path)
    recs = [json.loads(x) for x in audit.read_text().splitlines() if x]
    skipped = [r for r in recs if r.get("event_type") == "exec_line_skipped"]
    assert skipped
    assert all("A" * 5 not in r["head"] for r in skipped)


def _parent_with_reply(tmp_path: Path, reply: str) -> dict:
    body = tmp_path / "reply-body.md"
    body.write_text(f"work done\n\n```ghdag\n{reply}```\n", encoding="utf-8")
    return record(tmp_path, "parent", f"cp {body} RESULT")


@pytest.mark.parametrize("kind", ["command", "prompt"])
def test_fanout_rejects_unsafe_child_id_without_writing_outside_queue(
    tmp_path: Path, kind: str
) -> None:
    queue = tmp_path / "q1" / "q2" / "q3"
    queue.mkdir(parents=True)
    child = {"id": "x/../../../evil/pwn", kind: "echo hi"}
    parent = _parent_with_reply(
        queue, f"status: ok\nchildren: {json.dumps([child])}\n"
    )
    write_exec(queue, parent)
    hooks = Hooks()
    hooks.callbacks[("success", parent["uuid"])] = stop
    hooks.callbacks[("failure", parent["uuid"])] = stop
    run_engine(queue, hooks)
    assert "FANOUT_PARSE_FAILED" in (marker(queue, parent["uuid"]) or "")
    lines = (queue / "exec.jsonl").read_text(encoding="utf-8").splitlines()
    assert len([x for x in lines if x.strip()]) == 1
    assert list(tmp_path.rglob("*evil*")) == []
    assert list(tmp_path.rglob("pwn*")) == []


def test_fanout_command_child_waits_for_sibling_depends(tmp_path: Path) -> None:
    flag = tmp_path / "a.finished"
    children = [
        {"id": "a", "command": f"sleep 0.3; touch {flag}"},
        {"id": "b", "command": f"test -f {flag}", "depends": ["a"]},
    ]
    parent = _parent_with_reply(
        tmp_path, f"status: ok\nchildren: {json.dumps(children)}\n"
    )
    write_exec(tmp_path, parent)
    a_uuid = f"{parent['uuid']}--fo--a"
    b_uuid = f"{parent['uuid']}--fo--b"
    hooks = Hooks()
    hooks.callbacks[("success", parent["uuid"])] = stop
    hooks.callbacks[("failure", parent["uuid"])] = stop
    run_engine(tmp_path, hooks)
    assert marker(tmp_path, a_uuid) == "0"
    assert marker(tmp_path, b_uuid) == "0"
    assert hooks.stamp("start", b_uuid) >= hooks.stamp("success", a_uuid)
