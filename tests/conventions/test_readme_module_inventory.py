import re
from pathlib import Path

_PYTHON_M_RE = re.compile(r"python -m (ghdag(?:\.\w+)*)")


def _python_m_module_path(root: Path, module: str) -> bool:
    src = root / "src" / "ghdag"
    if module == "ghdag":
        return (src / "__main__.py").is_file()
    rel = module.removeprefix("ghdag.").replace(".", "/")
    return (src / f"{rel}.py").is_file() or (src / rel / "__main__.py").is_file()


def test_documented_python_m_entry_points_exist_on_disk():
    root = Path(__file__).resolve().parents[2]
    names = set()
    for doc in (root / "README.md", root / "llms.txt"):
        names.update(_PYTHON_M_RE.findall(doc.read_text()))
    missing = sorted(m for m in names if not _python_m_module_path(root, m))
    assert not missing, f"documented python -m modules missing under src/ghdag: {missing}"


def test_readme_module_inventory_matches_src_tree():
    root = Path(__file__).resolve().parents[2]
    readme = (root / "README.md").read_text()
    start = readme.index("### Module inventory")
    end = readme.index("\n## ", start)
    section = readme[start:end]
    listed = re.findall(r"^\| `([^\`]+\.py)` \|", section, re.MULTILINE)
    src = root / "src" / "ghdag"
    on_disk = sorted(p.relative_to(src).as_posix() for p in src.rglob("*.py"))
    assert sorted(listed) == on_disk