"""The affected-tests stage must launch pytest like CI and collect everything."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".issuesmith" / "affected_tests.py"

TEST_ALPHA = "def test_alpha():\n    assert True\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=tester",
            "-c",
            "user.email=tester@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _commit_all(repo: Path, msg: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    (r / "tests").mkdir(parents=True)
    _git(r, "init", "-q")
    (r / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
    )
    (r / "README.md").write_text("readme\n", encoding="utf-8")
    (r / "tests" / "test_alpha.py").write_text(TEST_ALPHA, encoding="utf-8")
    (r / "tests" / "test_beta.py").write_text(
        "def test_beta():\n    assert True\n", encoding="utf-8"
    )
    _commit_all(r, "init")
    _git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    return r


def _run(repo: Path) -> tuple[subprocess.CompletedProcess[bytes], Path]:
    junit = repo.parent / "junit.xml"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "-q", f"--junitxml={junit}"],
        cwd=repo,
        capture_output=True,
        timeout=240,
    )
    return proc, junit


BROKEN = "from tests.test_alpha import test_alpha\n"


def test_import_via_tests_package_fails(repo: Path) -> None:
    (repo / "tests" / "test_gamma.py").write_text(BROKEN, encoding="utf-8")
    proc, _ = _run(repo)
    assert proc.returncode != 0


def test_unselected_broken_file_on_origin_main(repo: Path) -> None:
    (repo / "tests" / "test_gamma.py").write_text(BROKEN, encoding="utf-8")
    _commit_all(repo, "add gamma")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    marker = repo.parent / "marker.txt"
    (repo / "tests" / "test_beta.py").write_text(
        "from pathlib import Path\n\n\n"
        "def test_beta():\n"
        f"    Path({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    proc, junit = _run(repo)
    assert proc.returncode != 0
    assert not marker.exists()
    assert junit.exists()
    text = junit.read_text(encoding="utf-8")
    assert "test_gamma" in text
    assert "<error" in text


def test_clean_repository_non_empty_selection(repo: Path) -> None:
    (repo / "tests" / "test_beta.py").write_text(
        "def test_beta():\n    assert 1 == 1\n", encoding="utf-8"
    )
    proc, junit = _run(repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert junit.exists()


def test_clean_repository_empty_selection(repo: Path) -> None:
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    proc, junit = _run(repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert junit.exists()
