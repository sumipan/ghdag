import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def collect_error_codes(src_root: Path) -> set[str]:
    codes: set[str] = set()
    for path in src_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if (
                        kw.arg == "code"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        codes.add(kw.value.value)
            elif isinstance(node, ast.ClassDef):
                for stmt in node.body:
                    value = None
                    if (
                        isinstance(stmt, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "code" for t in stmt.targets)
                    ) or (
                        isinstance(stmt, ast.AnnAssign)
                        and isinstance(stmt.target, ast.Name)
                        and stmt.target.id == "code"
                    ):
                        value = stmt.value
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        codes.add(value.value)
    return codes


def missing_codes(codes: set[str], readme: str) -> list[str]:
    return sorted(c for c in codes if f"`{c}`" not in readme)


def test_all_error_codes_documented():
    codes = collect_error_codes(ROOT / "src" / "ghdag")
    missing = missing_codes(codes, (ROOT / "README.md").read_text(encoding="utf-8"))
    assert missing == [], f"error codes missing from README: {missing}"


def test_missing_code_is_reported():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    codes = collect_error_codes(ROOT / "src" / "ghdag")
    stripped = readme.replace("`WORKFLOW_NOT_A_FILE`", "WORKFLOW_NOT_A_FILE")
    assert missing_codes(codes, stripped) == ["WORKFLOW_NOT_A_FILE"]


def test_collector_finds_known_codes():
    codes = collect_error_codes(ROOT / "src" / "ghdag")
    assert codes
    assert "FORGE_UNKNOWN" in codes
