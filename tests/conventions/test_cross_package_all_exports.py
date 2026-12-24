"""Names imported across top-level packages must be listed in the owner's __all__."""

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC_GHDAG = _ROOT / "src" / "ghdag"


def _module_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _read_all(tree: ast.Module) -> list[str] | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            try:
                return list(ast.literal_eval(node.value))
            except (ValueError, SyntaxError):
                return None
    return None


def _top(module: str) -> str:
    return ".".join(module.split(".")[:2])


def find_violations(root: Path) -> list[str]:
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*.py")):
        files[_module_name(path, root)] = path
    trees = {
        mod: ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for mod, path in files.items()
    }
    exports = {m: a for m, t in trees.items() if (a := _read_all(t)) is not None}

    violations: list[str] = []
    for mod, tree in trees.items():
        path = files[mod]
        is_pkg = path.name == "__init__.py"
        pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level:
                base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
            else:
                target = node.module or ""
            if target not in exports:
                continue
            if _top(target) == _top(mod):
                continue
            for alias in node.names:
                name = alias.name
                if name in ("*", "__version__") or name in exports[target]:
                    continue
                if f"{target}.{name}" in files:
                    continue
                violations.append(
                    f"{target}.{name} <- {mod} ({path.relative_to(root.parent)}:{node.lineno})"
                )
    return sorted(violations)


def test_cross_package_imports_are_exported() -> None:
    violations = find_violations(_SRC_GHDAG)
    assert not violations, "Names missing from owner __all__:\n" + "\n".join(violations)


def test_checker_reports_cross_package_violation(tmp_path: Path) -> None:
    root = tmp_path / "ghdag"
    (root / "other").mkdir(parents=True)
    (root / "__init__.py").write_text("")
    (root / "owner.py").write_text('__all__ = ["a"]\na = 1\nb = 2\n')
    (root / "other" / "__init__.py").write_text("")
    (root / "other" / "user.py").write_text(
        "from ghdag.owner import a, b\n"
    )
    violations = find_violations(root)
    assert len(violations) == 1
    assert violations[0].startswith("ghdag.owner.b <- ghdag.other.user")
