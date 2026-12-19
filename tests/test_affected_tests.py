"""Tests for the repo CI affected-tests selector (Refs #8311)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
_CI_DIR = Path("." + "issue" + "smith")

_spec = importlib.util.spec_from_file_location(
    "affected_tests", ROOT / _CI_DIR / "affected_tests.py"
)
assert _spec is not None and _spec.loader is not None
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

changed_files = _mod.changed_files
select_tests = _mod.select_tests
main = _mod.main


def _touch(repo: Path, rel: str, text: str = "# test\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-b", "main", cwd=repo)
    _touch(repo, "README.md", "init\n")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-m", "init", cwd=repo)
    _git("remote", "add", "origin", str(repo), cwd=repo)
    _git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=repo)
    return repo


def test_mirror_tests_selected_for_changed_module(tmp_path: Path) -> None:
    """Refs #8311 AC1: mirror picks test_foo and test_foo_* only under tests/."""
    repo = _init_repo(tmp_path)
    _touch(repo, "tests/test_foo.py")
    _touch(repo, "tests/sub/test_foo_bar.py")
    _touch(repo, "tests/test_other.py")
    _touch(repo, "tests/test_foobar.py")

    result = select_tests(repo, ["src/pkg/foo.py"])

    assert result == [
        "tests/sub/test_foo_bar.py",
        "tests/test_foo.py",
    ]


def test_changed_test_file_selected(tmp_path: Path) -> None:
    """Refs #8311 AC2: committed change to a test file is selected."""
    repo = _init_repo(tmp_path)
    _touch(repo, "tests/sub/test_x.py", "v1\n")
    _git("add", "tests/sub/test_x.py", cwd=repo)
    _git("commit", "-m", "base test", cwd=repo)
    _git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=repo)

    _touch(repo, "tests/sub/test_x.py", "v2\n")
    _git("add", "tests/sub/test_x.py", cwd=repo)
    _git("commit", "-m", "change test", cwd=repo)

    changed = changed_files(repo)
    selected = select_tests(repo, changed)

    assert "tests/sub/test_x.py" in selected


def test_no_affected_tests_writes_empty_junit(tmp_path: Path) -> None:
    """Refs #8311 AC3: no tests writes empty junit and skips pytest."""
    _init_repo(tmp_path)
    junit = tmp_path / "out" / "junit.xml"
    argv = ["-q", f"--junitxml={junit}"]

    with mock.patch.object(_mod, "changed_files", return_value=[]):
        with mock.patch("subprocess.run") as run_mock:
            code = main(argv)

    assert code == 0
    run_mock.assert_not_called()
    assert junit.is_file()
    assert 'tests="0"' in junit.read_text(encoding="utf-8")


def test_conventions_selected_for_src_change(tmp_path: Path) -> None:
    """Refs #10492: src change also selects all tests under tests/conventions/."""
    repo = _init_repo(tmp_path)
    _touch(repo, "tests/conventions/test_a.py")
    _touch(repo, "tests/conventions/test_b.py")
    _touch(repo, "tests/test_foo.py")

    result = select_tests(repo, ["src/pkg/foo.py"])

    assert result == [
        "tests/conventions/test_a.py",
        "tests/conventions/test_b.py",
        "tests/test_foo.py",
    ]


def test_conventions_selected_for_test_change(tmp_path: Path) -> None:
    """Refs #10492: direct test change also selects tests under tests/conventions/."""
    repo = _init_repo(tmp_path)
    _touch(repo, "tests/conventions/test_a.py")
    _touch(repo, "tests/test_x.py")

    result = select_tests(repo, ["tests/test_x.py"])

    assert result == [
        "tests/conventions/test_a.py",
        "tests/test_x.py",
    ]


def test_conventions_not_selected_for_docs_only_change(tmp_path: Path) -> None:
    """Refs #10492: docs-only changes do not pull in tests/conventions/."""
    repo = _init_repo(tmp_path)
    _touch(repo, "tests/conventions/test_a.py")

    result = select_tests(repo, ["README.md", "docs/x.md"])

    assert result == []


def test_checks_yaml_test_command_points_to_existing_script() -> None:
    """Refs #8311 AC4: checks.yaml references the affected-tests script."""
    checks_path = ROOT / _CI_DIR / "checks.yaml"
    data = yaml.safe_load(checks_path.read_text(encoding="utf-8"))
    command = data["test"]["command"]
    assert isinstance(command, list)
    script = next(
        (
            arg
            for arg in command
            if str(arg).endswith("." + "issue" + "smith/affected_tests.py")
        ),
        None,
    )
    assert script is not None
    assert (ROOT / _CI_DIR / "affected_tests.py").is_file()
