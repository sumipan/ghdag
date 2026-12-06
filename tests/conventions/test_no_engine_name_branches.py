"""Convention: no ENGINE_SPECS name literals in branching outside engine_spec and adapters."""

from __future__ import annotations

import ast
from pathlib import Path

from ghdag.core.engine_spec import ENGINE_SPECS

_BRANCH_ENGINE_NAMES = frozenset(ENGINE_SPECS) - {"shell"}

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "ghdag"


def _iter_scanned_py_files() -> list[Path]:
    paths: list[Path] = []
    for path in sorted(_SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(_SRC_ROOT)
        if rel == Path("core") / "engine_spec.py":
            continue
        if rel.parts[:2] == ("llm", "adapters") and rel.name != "__init__.py":
            continue
        paths.append(path)
    return paths


def _name_literals_in_compare(node: ast.Compare) -> list[str]:
    names: list[str] = []
    for side in (node.left, *node.comparators):
        if isinstance(side, ast.Constant) and isinstance(side.value, str):
            if side.value in _BRANCH_ENGINE_NAMES:
                names.append(side.value)
        elif isinstance(side, (ast.Set, ast.Tuple, ast.List)):
            for elt in side.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    if elt.value in _BRANCH_ENGINE_NAMES:
                        names.append(elt.value)
    return names


def _violations_in_file(path: Path) -> list[tuple[int, str]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        for name in _name_literals_in_compare(node):
            hits.append((node.lineno, name))
    return hits


def test_no_engine_name_branches_outside_spec_and_adapters() -> None:
    """Refs sumipan/ghdag#8744 AC1."""
    violations: list[str] = []
    for path in _iter_scanned_py_files():
        rel = path.relative_to(_SRC_ROOT)
        for lineno, name in _violations_in_file(path):
            violations.append(f"{rel}:{lineno}: compares against engine name {name!r}")
    assert violations == []
