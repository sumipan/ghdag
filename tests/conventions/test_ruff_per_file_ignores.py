"""Every ruff per-file-ignores key must match an existing file or glob."""

import tomllib
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

GLOB_CHARS = frozenset("*?[")


def _per_file_ignores(pyproject_path: Path) -> dict[str, list[str]]:
    data = tomllib.loads(pyproject_path.read_text())
    return data["tool"]["ruff"]["lint"]["per-file-ignores"]


def _stale_ignore_keys(mapping: Mapping[str, object], root: Path) -> list[str]:
    stale: list[str] = []
    for key in mapping:
        if GLOB_CHARS & set(key):
            if next(root.glob(key), None) is None:
                stale.append(key)
        elif not (root / key).is_file():
            stale.append(key)
    return stale


def test_per_file_ignores_keys_are_found():
    mapping = _per_file_ignores(ROOT / "pyproject.toml")
    assert mapping
    assert "tests/**" in mapping


def test_per_file_ignore_keys_match_files():
    assert _stale_ignore_keys(_per_file_ignores(ROOT / "pyproject.toml"), ROOT) == []


def test_missing_file_key_is_reported():
    mapping = dict(_per_file_ignores(ROOT / "pyproject.toml"))
    missing = "tests/does_not_exist_ruff_ignore.py"
    mapping[missing] = ["F401"]
    assert _stale_ignore_keys(mapping, ROOT) == [missing]


def test_wildcard_key_without_match_is_reported(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("")
    mapping = {"pkg/*.py": ["F401"], "none/**/*.py": ["F401"]}
    assert _stale_ignore_keys(mapping, tmp_path) == ["none/**/*.py"]
