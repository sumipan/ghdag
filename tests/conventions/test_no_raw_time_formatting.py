import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SCANNED_DIRS = [_ROOT / "src" / "ghdag"]
_OWNER = "src/ghdag/core/timefmt.py"
_ATTRS = {"strftime", "isoformat"}

# repo-relative path -> reason
_EXCEPTIONS: dict[str, str] = {}


def raw_time_format_calls(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _ATTRS:
            found.append((node.lineno, node.func.attr))
    return [f"line {line}: {attr}" for line, attr in sorted(found)]


def _files() -> list[Path]:
    return sorted(p for d in _SCANNED_DIRS for p in d.rglob("*.py"))


def _calls(path: Path) -> list[str]:
    return raw_time_format_calls(path.read_text(encoding="utf-8"), str(path))


def test_package_uses_timefmt_not_raw_formatting() -> None:
    violations: list[str] = []
    for path in _files():
        rel = path.relative_to(_ROOT).as_posix()
        if rel == _OWNER or rel in _EXCEPTIONS:
            continue
        violations.extend(f"{rel}: {c}" for c in _calls(path))
    assert not violations, "use ghdag.core.timefmt instead of strftime / isoformat:\n" + "\n".join(violations)


def test_time_format_exception_entries_match_real_calls() -> None:
    for rel, reason in _EXCEPTIONS.items():
        path = _ROOT / rel
        assert path.exists(), f"stale exception (missing file): {rel}"
        assert _calls(path), f"stale exception (no raw call): {rel} ({reason})"


def test_detector_reports_new_calls_only() -> None:
    src = 'x.strftime("%Y")\ny.isoformat()\ndatetime.fromisoformat(s)\n'
    assert raw_time_format_calls(src, "snippet.py") == [
        "line 1: strftime",
        "line 2: isoformat",
    ]
