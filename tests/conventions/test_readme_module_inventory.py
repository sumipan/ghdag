import re
from pathlib import Path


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