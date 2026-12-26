#!/usr/bin/env python3
"""Run pytest only on tests that mirror changed files on the branch."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path, PurePosixPath

TIMEOUT_SEC = 300

EMPTY_JUNIT = (
    '<testsuites tests="0"><testsuite name="affected" tests="0" '
    'failures="0" errors="0" skipped="0"/></testsuites>'
)


def _run_git(repo: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def changed_files(repo: Path) -> list[str]:
    """Paths changed vs origin/main plus untracked files."""
    base = _run_git(repo, ["merge-base", "origin/main", "HEAD"]).strip()
    diff_out = _run_git(
        repo,
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "-z",
            "--name-only",
            "--diff-filter=d",
            base,
        ],
    )
    diff_names = [p for p in diff_out.split("\0") if p]
    untracked_out = _run_git(
        repo,
        ["ls-files", "-z", "--others", "--exclude-standard"],
    )
    untracked = [p for p in untracked_out.split("\0") if p]
    return sorted(set(diff_names) | set(untracked))


def _module_name(posix_path: str) -> str | None:
    if not posix_path.startswith("src/") or not posix_path.endswith(".py"):
        return None
    path = PurePosixPath(posix_path)
    if path.name == "__init__.py":
        return path.parent.name
    return path.stem


def _tests_under(repo: Path, directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    selected: list[str] = []
    for test_file in sorted(directory.rglob("test_*.py")):
        if test_file.is_file():
            selected.append(test_file.relative_to(repo).as_posix())
    return selected


def _matching_tests_for_module(repo: Path, mod: str) -> list[str]:
    tests_dir = repo / "tests"
    if not tests_dir.is_dir():
        return []
    found: list[str] = []
    exact = f"test_{mod}.py"
    prefix = f"test_{mod}_"
    for test_file in sorted(tests_dir.rglob("test_*.py")):
        if not test_file.is_file():
            continue
        name = test_file.name
        if name == exact or name.startswith(prefix):
            found.append(test_file.relative_to(repo).as_posix())
    return found


def select_tests(repo: Path, changed: list[str]) -> list[str]:
    """Pick existing test_*.py paths for the given changed relative paths."""
    selected: set[str] = set()
    for raw in changed:
        posix = raw.replace("\\", "/")
        if posix.startswith("tests/"):
            path = PurePosixPath(posix)
            name = path.name
            if name.startswith("test_") and name.endswith(".py"):
                candidate = repo / posix
                if candidate.is_file():
                    selected.add(posix)
            elif name == "conftest.py":
                base_dir = repo / path.parent
                selected.update(_tests_under(repo, base_dir))
            continue

        mod = _module_name(posix)
        if mod is not None:
            selected.update(_matching_tests_for_module(repo, mod))

    if any(posix.startswith(("src/", "tests/")) for posix in (c.replace("\\", "/") for c in changed)):
        selected.update(_tests_under(repo, repo / "tests" / "conventions"))

    return sorted(selected)


def write_empty_junit(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EMPTY_JUNIT, encoding="utf-8")


def _junit_path_from_argv(argv: list[str]) -> Path | None:
    for arg in argv:
        if arg.startswith("--junitxml="):
            return Path(arg.split("=", 1)[1])
    return None


def _pytest_launcher() -> list[str]:
    """The pytest console script next to sys.executable (symlinks kept)."""
    bindir = Path(sys.executable).parent
    exe = bindir / "pytest.exe"
    if sys.platform == "win32" and exe.is_file():
        return [str(exe)]
    return [str(bindir / "pytest")]


def _run_pytest(repo: Path, extra: list[str]) -> int:
    try:
        proc = subprocess.run(
            [*_pytest_launcher(), *extra], cwd=repo, timeout=TIMEOUT_SEC
        )
    except subprocess.TimeoutExpired:
        print("affected tests exceeded 300s", file=sys.stderr)
        return 124
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    repo = Path.cwd()

    try:
        changed = changed_files(repo)
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or exc.stdout or str(exc)).strip()
        print(err, file=sys.stderr)
        return 2

    selected = select_tests(repo, changed)

    collect_code = _run_pytest(repo, [*args, "--collect-only"])
    if collect_code != 0:
        return collect_code

    if not selected:
        junit = _junit_path_from_argv(args)
        if junit is not None:
            write_empty_junit(junit)
        return 0

    return _run_pytest(repo, [*args, *selected])


if __name__ == "__main__":
    raise SystemExit(main())
