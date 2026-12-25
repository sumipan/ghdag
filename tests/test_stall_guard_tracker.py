"""Unit tests for ghdag.core.stall_guard with injected ``ps`` and ``kill``."""

from __future__ import annotations

import signal

import pytest

from ghdag.core.stall_guard import (
    StallEvent,
    StallTracker,
    parse_ps_output,
    scan_process_tree,
)

SHELL_ARGS = "/bin/bash -c snap=$(command cat <&3) && eval something"


def make_ps(rows):
    return "\n".join(
        f"{pid} {ppid} {time} {comm} {args}".rstrip() for pid, ppid, time, comm, args in rows
    ) + "\n"


def tree_rows(target_time="00:00:00", target_comm="cat", target_args="cat"):
    return [
        (100, 1, "00:00:01", "node", "node agent"),
        (200, 100, "00:00:00", "bash", SHELL_ARGS),
        (300, 200, target_time, target_comm, target_args),
    ]


class Harness:
    def __init__(self, rows, *, stall_sec=10, interval_sec=1, kill_exc=None):
        self.text = make_ps(rows)
        self.ps_calls = 0
        self.kills = []
        self.kill_exc = kill_exc

        def ps():
            self.ps_calls += 1
            return self.text

        def kill(pid, sig):
            if self.kill_exc is not None:
                raise self.kill_exc
            self.kills.append((pid, sig))

        self.tracker = StallTracker(
            100, stall_sec=stall_sec, interval_sec=interval_sec, ps=ps, kill=kill
        )


def test_parse_ps_output_skips_bad_rows_and_normalizes_fields():
    text = "\n".join(
        [
            "300 200 00:00:00 /bin/cat cat -n file",
            "",
            "short row here",
            "abc 200 00:00:00 cat cat",
            "x y 00:00:00 cat cat",
            "301 200 0:01.50 grep",
            "302 200 - sh sh -c x",
        ]
    )
    procs = {p.pid: p for p in parse_ps_output(text)}
    assert set(procs) == {300, 301, 302}
    cat = procs[300]
    assert (cat.ppid, cat.cpu_time, cat.cpu_time_zero) == (200, "00:00:00", True)
    assert cat.comm == "cat"
    assert cat.args == "cat -n file"
    grep = procs[301]
    assert grep.cpu_time == "0:01.50"
    assert grep.cpu_time_zero is False
    assert grep.args == "grep"
    assert procs[302].cpu_time_zero is True


def test_scan_process_tree_returns_only_descendants():
    text = make_ps(
        [
            (100, 1, "0:00", "node", "node"),
            (200, 100, "0:00", "bash", "bash"),
            (300, 200, "0:00", "cat", "cat"),
            (400, 1, "0:00", "cat", "cat"),
        ]
    )
    assert {p.pid for p in scan_process_tree(100, text)} == {200, 300}


def test_stalled_cat_is_killed_once():
    h = Harness(tree_rows())
    assert h.tracker.check(0) == []
    assert h.kills == []
    events = h.tracker.check(10)
    assert h.kills == [(300, signal.SIGTERM)]
    assert events == [StallEvent(pid=300, stalled_sec=10, parent_args_head=SHELL_ARGS[:80])]
    assert h.tracker.check(20) == []
    assert h.kills == [(300, signal.SIGTERM)]


def test_cat_with_cpu_time_is_not_killed():
    h = Harness(tree_rows(target_time="00:00:02"))
    h.tracker.check(0)
    h.tracker.check(50)
    assert h.kills == []


@pytest.mark.parametrize(
    ("args", "is_target"),
    [
        ("grep -r foo .", True),
        ("grep -R foo .", True),
        ("grep --recursive foo .", True),
        ("grep -rn foo .", True),
        ("grep foo file", False),
    ],
)
def test_only_recursive_grep_is_target(args, is_target):
    h = Harness(tree_rows(target_time="0:00.01", target_comm="grep", target_args=args))
    h.tracker.check(0)
    h.tracker.check(10)
    assert bool(h.kills) is is_target


def test_grep_cpu_progress_resets_timer():
    h = Harness(tree_rows(target_time="0:00.01", target_comm="grep", target_args="grep -r foo ."))
    h.tracker.check(0)
    h.text = make_ps(
        tree_rows(target_time="0:00.50", target_comm="grep", target_args="grep -r foo .")
    )
    h.tracker.check(8)
    assert h.kills == []
    h.tracker.check(12)
    assert h.kills == []
    h.tracker.check(18)
    assert h.kills == [(300, signal.SIGTERM)]


def test_interval_throttles_ps_calls():
    h = Harness(tree_rows(), interval_sec=30)
    h.tracker.check(0)
    h.tracker.check(5)
    assert h.ps_calls == 1


def test_ps_failure_is_swallowed():
    def ps():
        raise RuntimeError("no ps")

    tracker = StallTracker(100, stall_sec=10, interval_sec=1, ps=ps, kill=lambda p, s: None)
    assert tracker.check(0) == []


def test_kill_race_with_exit_retries_later():
    h = Harness(tree_rows(), kill_exc=ProcessLookupError())
    h.tracker.check(0)
    assert h.tracker.check(10) == []
    assert h.tracker.events == []
    h.kill_exc = None
    events = h.tracker.check(20)
    assert h.kills == [(300, signal.SIGTERM)]
    assert [e.pid for e in events] == [300]
