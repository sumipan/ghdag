"""Every name listed in a module's ``__all__`` must be readable from that module."""

import ast
import importlib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC_GHDAG = _ROOT / "src" / "ghdag"


def _module_name(path: Path, root: Path) -> str:
    parts = list(path.relative_to(root.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _defines_all(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            return True
    return False


def discover_modules(root: Path) -> list[str]:
    names = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _defines_all(tree):
            names.append(_module_name(path, root))
    return names


def missing_names(module_names: list[str], skipped: list[str] | None = None) -> list[str]:
    missing: list[str] = []
    for name in module_names:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if (exc.name or "").split(".")[0] == "ghdag":
                raise
            if skipped is not None:
                skipped.append(f"{name} (needs {exc.name})")
            continue
        for attr in getattr(module, "__all__", []):
            try:
                getattr(module, attr)
            except AttributeError:
                missing.append(f"{name}.{attr}")
    return missing


def test_all_names_resolve():
    modules = discover_modules(_SRC_GHDAG)
    assert modules
    assert missing_names(modules, []) == []


def test_missing_name_is_reported(tmp_path, monkeypatch):
    pkg = tmp_path / "bogus_all_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "__all__ = ['real', 'ghost']\nreal = 1\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    assert missing_names(["bogus_all_pkg"]) == ["bogus_all_pkg.ghost"]
