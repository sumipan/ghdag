"""call(route=[("claude", None)]) guards cursor's stuck shell-state ``cat`` readers (Refs #5141)."""

from __future__ import annotations

import signal
import subprocess
from unittest.mock import patch

import pytest

import ghdag.llm.engines as engines
from ghdag.core.models.metrics import FailureClass
from ghdag.core.stall_guard import STALL_GUARD_STALL_SEC
from ghdag.llm.engines import call

ROOT_PID = 100
CAT_PID = 300

_STALLED_PS = (
    f"  {ROOT_PID}    1 0:00.10 agent agent -p\n"
    f"  200  {ROOT_PID} 0:00.00 zsh zsh -c snap=$(command cat <&3); echo\n"
    f"  {CAT_PID}  200 0:00.00 cat cat\n"
)
_BUSY_PS = (
    f"  {ROOT_PID}    1 0:00.10 agent agent -p\n"
    f"  200  {ROOT_PID} 0:00.00 zsh zsh -c snap=$(command cat <&3); echo\n"
    f"  {CAT_PID}  200 0:00.05 cat cat\n"
)


class FakeProc:
    """Popen stand-in whose communicate raises TimeoutExpired for N calls, then returns."""

    def __init__(
        self,
        cmd: list[str],
        *,
        timeouts_before_done: int,
        returncode: int = 0,
        result: tuple[str, str] = ("out", "err"),
        mono: dict[str, float],
    ) -> None:
        self.cmd = cmd
        self.pid = ROOT_PID
        self.returncode: int | None = None
        self._final_returncode = returncode
        self._remaining = timeouts_before_done
        self._result = result
        self._mono = mono
        self.calls: list[dict] = []
        self.kill_invocations = 0

    def kill(self) -> None:
        self.kill_invocations += 1
        self._on_kill()

    def _on_kill(self) -> None:
        self._remaining = 0
        self._final_returncode = -9

    def communicate(self, input=None, timeout=None):  # noqa: A002 — mirrors Popen
        self.calls.append({"input": input, "timeout": timeout})
        if self._remaining is None or self._remaining > 0:
            if self._remaining is not None:
                self._remaining -= 1
            if timeout is not None:
                self._mono["t"] += float(timeout)
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        self.returncode = self._final_returncode
        return self._result


@pytest.fixture
def guard_env(monkeypatch: pytest.MonkeyPatch) -> tuple[list[tuple[int, int]], dict[str, float]]:
    kills: list[tuple[int, int]] = []
    mono = {"t": 0.0}
    monkeypatch.setattr(engines, "_stall_kill", lambda pid, sig: kills.append((pid, sig)))
    monkeypatch.setattr(engines, "_stall_ps", lambda: _STALLED_PS)
    monkeypatch.setattr(engines.time, "monotonic", lambda: mono["t"])
    return kills, mono


def _patch_popen(proc_factory):
    holder: dict = {}

    def fake_popen(cmd, **kwargs):
        holder["kwargs"] = kwargs
        holder["proc"] = proc_factory(cmd)
        return holder["proc"]

    return patch("ghdag.llm.engines.subprocess.Popen", side_effect=fake_popen), holder


def test_guard_fires_and_kills_cat_once(
    guard_env: tuple[list[tuple[int, int]], dict[str, float]],
) -> None:
    kills, mono = guard_env
    popen, holder = _patch_popen(
        lambda cmd: FakeProc(
            cmd, timeouts_before_done=10, returncode=3, mono=mono
        )
    )
    ps_runs: list = []

    def forbid_ps(*args, **kwargs):
        ps_runs.append((args, kwargs))
        raise AssertionError("stall guard must not shell out to ps")

    with popen, patch("ghdag.llm.engines.subprocess.run", side_effect=forbid_ps):
        r = call("p", timeout=600, route=[("cursor", None)])

    assert ps_runs == []
    assert kills == [(CAT_PID, signal.SIGTERM)]
    assert r.returncode == 3
    assert r.stdout == "out"
    last = r.stderr.rstrip("\n").splitlines()[-1]
    assert last == f"[stall-guard] killed cat pid={CAT_PID} after {STALL_GUARD_STALL_SEC:.0f}s"
    assert r.stderr.startswith("err\n")


def test_timeout_kills_process_and_maps_to_124(
    guard_env: tuple[list[tuple[int, int]], dict[str, float]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _kills, mono = guard_env
    monkeypatch.setattr(engines, "_stall_ps", lambda: _BUSY_PS)
    popen, holder = _patch_popen(
        lambda cmd: FakeProc(
            cmd, timeouts_before_done=None, result=("partial", "e"), mono=mono
        )
    )
    with popen:
        r = call("p", timeout=1, route=[("cursor", None)])

    proc = holder["proc"]
    assert proc.kill_invocations == 1
    assert r.returncode == 124
    assert r.failure_class == FailureClass.TIMEOUT
    assert r.stdout == "partial"
    assert any(line.startswith("TIMEOUT: ") for line in r.stderr.splitlines())
    sliced = [c["timeout"] for c in proc.calls if c["timeout"] is not None]
    assert sum(sliced) <= 1.0 + 1e-6


@pytest.mark.parametrize(
    ("exc_type", "errno_", "returncode", "reason"),
    [
        (FileNotFoundError, 2, 127, "command not found"),
        (PermissionError, 13, 126, "permission denied"),
    ],
)
def test_launch_failure_maps_like_before(
    guard_env: tuple[list[tuple[int, int]], dict[str, float]],
    exc_type: type[OSError],
    errno_: int,
    returncode: int,
    reason: str,
) -> None:
    kills, _mono = guard_env

    def boom(cmd, **kwargs):
        raise exc_type(errno_, "x", cmd[0])

    with patch("ghdag.llm.engines.subprocess.Popen", side_effect=boom) as mock_popen:
        r = call("p", timeout=600, route=[("cursor", None)])

    exe = mock_popen.call_args.args[0][0]
    assert r.returncode == returncode
    assert r.stderr == f"{exe}: {reason}\n"
    assert kills == []
