"""Tests for ghdag.io.atomic."""

from __future__ import annotations

import ast
import fcntl
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import ghdag.io
import pytest
from ghdag.io.atomic import (
    append_jsonl,
    atomic_temp_target,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    read_jsonl,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"


def test_atomic_write_bytes_text_json_roundtrip(tmp_path: Path) -> None:
    data = b"hello\xff"
    target = tmp_path / "bin.dat"
    atomic_write_bytes(target, data)
    assert target.read_bytes() == data

    text = "café"
    text_path = tmp_path / "text.txt"
    atomic_write_text(text_path, text)
    assert text_path.read_text(encoding="utf-8") == text

    payload = {"a": 1, "nested": ["x", "y"]}
    json_path = tmp_path / "data.json"
    atomic_write_json(json_path, payload)
    assert json_path.read_text(encoding="utf-8") == json.dumps(payload)
    assert json.loads(json_path.read_text(encoding="utf-8")) == payload


def test_atomic_write_leaves_no_temp_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "out.bin"
    with pytest.raises(TypeError):
        atomic_write_bytes(target, "not bytes")  # type: ignore[arg-type]
    assert not target.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_concurrent_atomic_writers_leave_complete_file(tmp_path: Path) -> None:
    target = tmp_path / "shared.json"
    payload_a = {"writer": "a", "blob": "A" * 10_000}
    payload_b = {"writer": "b", "blob": "B" * 10_000}
    child = r"""
import json, sys
from ghdag.io.atomic import atomic_write_json
path, payload_path, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
payload = json.loads(open(payload_path, encoding="utf-8").read())
for _ in range(n):
    atomic_write_json(path, payload)
"""
    procs: list[subprocess.Popen[bytes]] = []
    env = {**os.environ, "PYTHONPATH": str(_SRC)}
    for payload, name in ((payload_a, "a"), (payload_b, "b")):
        payload_file = tmp_path / f"payload_{name}.json"
        payload_file.write_text(json.dumps(payload), encoding="utf-8")
        procs.append(
            subprocess.Popen(
                [sys.executable, "-c", child, str(target), str(payload_file), "50"],
                cwd=str(_REPO_ROOT),
                env=env,
            )
        )
    for proc in procs:
        assert proc.wait(timeout=120) == 0
    loaded = json.loads(target.read_text(encoding="utf-8"))
    assert loaded in (payload_a, payload_b)
    assert list(tmp_path.glob("*.tmp")) == []


def test_lock_released_after_holder_killed(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    holder = r"""
import sys, time
from ghdag.io.atomic import file_lock
with file_lock(sys.argv[1]):
    print("locked", flush=True)
    time.sleep(3600)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", holder, str(lock_path)],
        stdout=subprocess.PIPE,
        text=True,
        cwd=str(_REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(_SRC)},
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line.strip() == "locked"
        fd = os.open(str(lock_path), os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
        with file_lock(lock_path):
            pass
        assert lock_path.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_shared_locks_coexist(tmp_path: Path) -> None:
    lock_path = tmp_path / "shared.lock"
    with file_lock(lock_path, exclusive=False):
        with file_lock(lock_path, exclusive=False):
            pass


def test_append_and_read_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    append_jsonl(path, {"n": 1})
    append_jsonl(path, {"n": 2})
    records, skipped = read_jsonl(path)
    assert skipped == 0
    assert records == [{"n": 1}, {"n": 2}]


def test_read_jsonl_skips_broken_line_and_warns(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "broken.jsonl"
    path.write_text(
        '{"ok": true}\n{broken\n[1]\n\n',
        encoding="utf-8",
    )
    with caplog.at_level("WARNING", logger="ghdag.io.atomic"):
        records, skipped = read_jsonl(path)
    assert records == [{"ok": True}]
    assert skipped == 2
    warnings = [
        r
        for r in caplog.records
        if r.levelname == "WARNING" and r.name == "ghdag.io.atomic"
    ]
    assert len(warnings) == 1
    assert "2" in warnings[0].getMessage()
    assert "repair or remove those lines" in warnings[0].getMessage()


def test_read_jsonl_missing_file(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    missing = tmp_path / "nope.jsonl"
    with caplog.at_level("WARNING", logger="ghdag.io.atomic"):
        records, skipped = read_jsonl(missing)
    assert records == []
    assert skipped == 0
    assert not [r for r in caplog.records if r.name == "ghdag.io.atomic"]


def test_io_exports() -> None:
    helpers = [
        "atomic_write_bytes",
        "atomic_write_text",
        "atomic_write_json",
        "file_lock",
        "append_jsonl",
        "read_jsonl",
    ]
    for name in helpers:
        assert name in ghdag.io.__all__
    assert "atomic" not in ghdag.io.__all__
    assert getattr(ghdag.io, "atomic") is ghdag.io.atomic
    for name in helpers:
        assert getattr(ghdag.io, name) is getattr(ghdag.io.atomic, name)


def _function_body_calls_name(tree: ast.Module, func_name: str, call_name: str) -> bool:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    if isinstance(child.func, ast.Name) and child.func.id == call_name:
                        return True
                    if isinstance(child.func, ast.Attribute) and child.func.attr == call_name:
                        return True
    return False


def _function_body_has_forbidden_calls(tree: ast.Module, func_name: str) -> list[str]:
    forbidden: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name != func_name:
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            if isinstance(child.func, ast.Attribute) and child.func.attr in (
                "replace",
                "mkstemp",
            ):
                if isinstance(child.func.value, ast.Name) and child.func.value.id in (
                    "os",
                    "tempfile",
                    "Path",
                ):
                    forbidden.append(child.func.attr)
            if isinstance(child.func, ast.Name) and child.func.id == "mkstemp":
                forbidden.append("mkstemp")
    return forbidden


def test_private_helpers_use_public_api() -> None:
    cases = [
        (
            _SRC / "ghdag/llm/session.py",
            "SessionStore._atomic_write",
            "_atomic_write",
            "atomic_write_text",
        ),
        (
            _SRC / "ghdag/dag/_node_state.py",
            "_atomic_write_json",
            "_atomic_write_json",
            "atomic_write_json",
        ),
        (
            _SRC / "ghdag/dag/completion_facts.py",
            "_atomic_write_bytes",
            "_atomic_write_bytes",
            "atomic_write_bytes",
        ),
    ]
    for path, _label, func_name, expected_call in cases:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if func_name == "_atomic_write":
            found = False
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name == "SessionStore":
                    for item in node.body:
                        if isinstance(item, ast.FunctionDef) and item.name == func_name:
                            found = _function_body_calls_name(
                                ast.Module(body=[item], type_ignores=[]),
                                func_name,
                                expected_call,
                            )
            assert found, f"{path}: SessionStore.{func_name} must call {expected_call}"
            session_tree = tree
            forbidden: list[str] = []
            for node in session_tree.body:
                if isinstance(node, ast.ClassDef) and node.name == "SessionStore":
                    for item in node.body:
                        if isinstance(item, ast.FunctionDef) and item.name == func_name:
                            forbidden = _function_body_has_forbidden_calls(
                                ast.Module(body=[item], type_ignores=[]),
                                func_name,
                            )
            assert forbidden == []
        else:
            assert _function_body_calls_name(tree, func_name, expected_call), (
                f"{path}: {func_name} must call {expected_call}"
            )
            assert _function_body_has_forbidden_calls(tree, func_name) == []

class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.calls_after_deadline = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    clock = _FakeClock()
    monkeypatch.setattr("ghdag.io.atomic.time", clock)
    return clock


def _hold(path: Path, mode: int) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, mode)
    return fd


def test_file_lock_timeout_positive_raises(tmp_path: Path, fake_clock: _FakeClock) -> None:
    from ghdag.core.exceptions import FileLockTimeoutError

    lock = tmp_path / "l.lock"
    fd = _hold(lock, fcntl.LOCK_EX)
    try:
        with pytest.raises(FileLockTimeoutError) as ei:
            with file_lock(lock, timeout=0.2):
                pytest.fail("must not enter")
    finally:
        os.close(fd)
    assert isinstance(ei.value, TimeoutError)
    assert ei.value.code == "FILE_LOCK_TIMEOUT"
    assert str(lock) in str(ei.value)
    assert fake_clock.sleeps
    assert fake_clock.now == pytest.approx(0.2)


def test_file_lock_timeout_zero_never_sleeps(tmp_path: Path, fake_clock: _FakeClock) -> None:
    from ghdag.core.exceptions import FileLockTimeoutError

    lock = tmp_path / "l.lock"
    fd = _hold(lock, fcntl.LOCK_EX)
    try:
        with pytest.raises(FileLockTimeoutError):
            with file_lock(lock, timeout=0):
                pytest.fail("must not enter")
    finally:
        os.close(fd)
    assert fake_clock.sleeps == []


def test_file_lock_shared_timeout_zero(tmp_path: Path, fake_clock: _FakeClock) -> None:
    from ghdag.core.exceptions import FileLockTimeoutError

    lock = tmp_path / "l.lock"
    fd = _hold(lock, fcntl.LOCK_EX)
    try:
        with pytest.raises(FileLockTimeoutError):
            with file_lock(lock, exclusive=False, timeout=0):
                pytest.fail("must not enter")
    finally:
        os.close(fd)
    fd = _hold(lock, fcntl.LOCK_SH)
    try:
        entered = False
        with file_lock(lock, exclusive=False, timeout=0):
            entered = True
        assert entered
    finally:
        os.close(fd)


def test_file_lock_timeout_free_lock(tmp_path: Path, fake_clock: _FakeClock) -> None:
    lock = tmp_path / "l.lock"
    entered = False
    with file_lock(lock, timeout=1):
        entered = True
    assert entered
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc/self/fd")
def test_file_lock_timeout_leaks_no_fd(tmp_path: Path, fake_clock: _FakeClock) -> None:
    from ghdag.core.exceptions import FileLockTimeoutError

    lock = tmp_path / "l.lock"
    fd = _hold(lock, fcntl.LOCK_EX)
    try:
        before = len(os.listdir("/proc/self/fd"))
        with pytest.raises(FileLockTimeoutError):
            with file_lock(lock, timeout=0.1):
                pass
        after = len(os.listdir("/proc/self/fd"))
    finally:
        os.close(fd)
    assert before == after


def test_file_lock_negative_timeout(tmp_path: Path) -> None:
    lock = tmp_path / "l.lock"
    with pytest.raises(ValueError) as ei:
        with file_lock(lock, timeout=-1):
            pass
    assert ei.value.code == "FILE_LOCK_TIMEOUT_NEGATIVE"
    assert not lock.exists()


def test_atomic_temp_target_round_trip_with_real_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid as uuid_mod

    import ghdag.io.atomic as atomic_mod

    name = f"{uuid_mod.uuid4()}.json"
    recorded: list[str] = []

    def fake_replace(src, dst):
        recorded.append(os.fspath(src))
        raise OSError("boom")

    monkeypatch.setattr(atomic_mod.os, "replace", fake_replace)
    with pytest.raises(OSError):
        atomic_write_text(tmp_path / name, "{}")
    assert atomic_temp_target(Path(recorded[0]).name) == name


@pytest.mark.parametrize(
    "name",
    ["11111111-1111-1111-1111-111111111111.json", "abc.exit.tmp", "notes.tmp", ""],
)
def test_atomic_temp_target_returns_none_for_other_names(name: str) -> None:
    assert atomic_temp_target(name) is None


def test_atomic_temp_target_without_json_target() -> None:
    assert atomic_temp_target(".abc.json.tmp") == "abc"


def test_atomic_temp_target_is_module_level_only() -> None:
    import ghdag.io.atomic as atomic_mod

    assert "atomic_temp_target" in atomic_mod.__all__
    assert "atomic_temp_target" not in ghdag.io.__all__
