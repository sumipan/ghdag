"""Convention test: src/ghdag and tests/ must not contain downstream vocabulary."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_VOCAB = re.compile(r"issuesmith|mltgnt|nexus|diary|persona", re.IGNORECASE)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src" / "ghdag"
_TESTS = _REPO_ROOT / "tests"
_SELF = Path(__file__).resolve()


def downstream_vocabulary(source: str) -> list[int]:
    """Return 1-indexed line numbers containing downstream vocabulary."""
    lines: list[int] = []
    for i, line in enumerate(source.splitlines(), 1):
        if _VOCAB.search(line):
            lines.append(i)
    return lines


def _source_files() -> list[Path]:
    src = _SRC.rglob("*.py")
    tests = (
        p
        for p in _TESTS.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.resolve() != _SELF
    )
    return sorted([*src, *tests])


@pytest.mark.parametrize(
    "path",
    _source_files(),
    ids=lambda p: str(p.relative_to(_REPO_ROOT)),
)
def test_no_downstream_vocabulary(path: Path) -> None:
    violations = downstream_vocabulary(path.read_text(encoding="utf-8"))
    assert violations == [], (
        f"{path.relative_to(_REPO_ROOT)}: downstream vocabulary on lines {violations}"
    )


@pytest.mark.parametrize(
    "source",
    [
        "# see sumipan/nexus#3572",
        "# see nexus Issue #1234",
    ],
)
def test_downstream_vocabulary_detects_host_issue_reference(source: str) -> None:
    assert downstream_vocabulary(source) == [1]


def test_downstream_vocabulary_detects_issuesmith_label() -> None:
    source = 'label = "issuesmith:draft-ready"'
    assert downstream_vocabulary(source) == [1]


def test_downstream_vocabulary_detects_standalone_nexus() -> None:
    source = "# connects to nexus pipeline"
    assert downstream_vocabulary(source) == [1]
