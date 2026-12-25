# Testing policy

Tests protect **contracts**: given inputs, expected outputs, and side effects at process boundaries. They must not pin function names, private helpers, call order, source text, or documentation wording.

## Principles

1. **Pin behavior, not implementation.** Assert on observable results and side effects, not on how the code is written.
2. **One fact, one place.** Do not copy values from source, config, or YAML into tests. Docs are guides, not ground truth—do not assert exact doc phrases.
3. **Names describe behavior; history lives in docstrings.** Put issue references in docstrings, not in file or test names.
4. **Fake only at boundaries.** Mock or stub LLM CLIs, subprocesses, HTTP, clocks, and filesystem I/O—not internal helpers in the same package.
5. **Repo-wide invariants belong in one conventions test.** Put cross-cutting rules in `tests/conventions/` instead of repeating scans per domain.
6. **Tests are liabilities.** When behavior is removed, delete its tests in the same PR. Do not keep permanent “removed” or migration checks—review once, then drop.
7. **Keep volume bounded.** Prefer one test per contract. Keep new test files under 800 lines and total test size proportional to source.
8. **Do not tolerate flaky tests.** A test that changes outcome on the same commit without a code change is defective—delete or rewrite it deterministically.
9. **Do not use elapsed time for pass/fail.** Inject fake clocks; synchronize concurrency with events or barriers, not sleeps in tests.

## Rules

| ID | Rule |
|----|------|
| T1 | Do not pin implementation strings (`inspect.getsource`, reading `.py` for substrings, `ast.parse` on source, `__code__.co_consts`). |
| T2 | Do not pin documentation wording by reading `README.md`, `docs/`, or templates and asserting specific phrases exist. Template checks may validate render output or bash syntax instead. |
| T3 | Do not permanently test deletion or absence (`test_*_removed`, `"x" not in source`, `not hasattr`, import errors for removed modules). |
| T4 | Do not name files or tests after issue numbers, acceptance-criterion IDs, or phase names. |
| T5 | Do not pin internal call sequences with `patch` and `assert_called*` on same-package helpers; assert outcomes instead. |
| T6 | Do not ratchet structural counts (step counts, template lists) unless the public `__all__` export list is the contract under test. |
| T7 | Do not bake host-repo vocabulary (Slack, `jobs/`, workflow label names from downstream consumers) into tests as fixed strings. |
| T8 | Keep every test file under 1,000 lines; new files should stay under 800 lines. |
| T9 | Do not add characterization tests that lock pre-change behavior; for existing features, rely on the P1 tests baseline gate instead of AC-level “no regression” tests. |
| T12 | Treat `--cov-fail-under=70` as frozen at 70; do not add tests whose only purpose is to satisfy coverage. |
| T13 | Do not wait on real time (`sleep`, positive timeouts on `join`/`wait`/`result` used as the pass condition, or wall-clock deltas) in tests. |
| T17 | Do not fix flaky tests by extending waits, adding retries, or looser timeouts; delete or rewrite with fakes. |

## Flaky tests

A flaky test passes and fails on the same commit. Default action is deletion. Do not lengthen waits, add retries, or replace `sleep` with equivalent delays. Rewrites must use injected clocks and faked processes so outcomes are deterministic.

## Time and concurrency

1. Pass or fail must not depend on machine speed. A wait is only a safety net: wait on an explicit signal (event, barrier, or a file the fake task creates once it has started) with a generous upper bound, then assert on the state, never on the elapsed time.
2. A polling predicate treats "not there yet" as false and does not raise (for example on reading a file that does not exist yet).
3. Do not replace `time.sleep`, `time.time` or `time.monotonic` for the whole process. That includes `"pkg.module.time.sleep"`, which resolves to the shared `time` module. Inject the clock or sleep function, or patch a name bound in the module under test.
4. A test must not leave threads or child processes running. Stop and join what it started in a finalizer, and assert that it stopped.
5. Test retry, backoff and interval logic with a fake clock and a recorded list of requested delays, not by waiting.
6. Run a new test for concurrent or timed behaviour repeatedly before submitting it: `for i in $(seq 20); do pytest -q <file> || break; done`.
7. If a behaviour cannot be tested without real time, do not test it at this level; say so in the test module docstring.

`tests/conventions/test_no_real_time_waits.py` enforces point 3 and the direct-`sleep` part of T13, and the known-violations list next to it may only shrink.

## Removing tests

For each candidate file flagged by policy review:

1. State in one line **which contract** the test protects. If you cannot, delete it.
2. Check whether another behavior test already protects that contract. If yes, delete the duplicate.
3. If the contract no longer matters (removal check, migration check, wording check), delete the test.
4. If the contract still matters, rewrite to a single behavior test that does not violate T1–T6 and is not longer than the old test. If rewrite would grow the file, delete instead.
