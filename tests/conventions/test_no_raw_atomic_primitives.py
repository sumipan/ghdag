import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC_GHDAG = _ROOT / "src" / "ghdag"
_ATOMIC_MODULE = _SRC_GHDAG / "io" / "atomic.py"

_EXCEPTIONS: dict[str, str] = {
    "src/ghdag/dag/engine.py": "non-blocking lifetime runner lock",
    "src/ghdag/dag/redo_manager.py": "rename of an existing result file to its archive name",
    "src/ghdag/dag/recover.py": "rename of an existing result file to its archive name",
    "src/ghdag/files/append.py": "in-place markdown append under an exclusive lock",
    "src/ghdag/io/done.py": "done marker rewrite under an exclusive lock",
    "src/ghdag/io/exec_jsonl.py": "exec.jsonl updates and tail reads under flock",
    "src/ghdag/pipeline/task_queue.py": "generation counter replace and order writes under flock",
    "src/ghdag/quota.py": "quota state replace and lock-file flock",
}


def _primitive_call_name(node: ast.Call) -> str | None:
    func = node.func
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name):
        return None
    module = func.value.id
    attr = func.attr
    if module == "os" and attr == "replace":
        return "os.replace"
    if module == "fcntl" and attr == "flock":
        return "fcntl.flock"
    return None


def _primitive_calls_in_file(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _primitive_call_name(node)
            if name is not None:
                found.add(name)
    return found


def _src_path(rel: str) -> Path:
    return _ROOT / rel


def test_src_ghdag_uses_atomic_helpers_not_raw_primitives() -> None:
    violations: list[str] = []
    for path in sorted(_SRC_GHDAG.rglob("*.py")):
        if path == _ATOMIC_MODULE:
            continue
        rel = path.relative_to(_ROOT).as_posix()
        calls = _primitive_calls_in_file(path)
        if not calls:
            continue
        if rel in _EXCEPTIONS:
            continue
        violations.append(f"{rel}: {', '.join(sorted(calls))}")
    assert not violations, (
        "use ghdag.io.atomic helpers instead of raw os.replace / fcntl.flock:\n"
        + "\n".join(violations)
    )


def test_raw_primitive_exception_entries_match_real_calls() -> None:
    stale: list[str] = []
    for rel, reason in sorted(_EXCEPTIONS.items()):
        path = _src_path(rel)
        assert path.is_file(), f"missing exception target {rel!r} ({reason})"
        if not _primitive_calls_in_file(path):
            stale.append(f"{rel}: {reason}")
    assert not stale, (
        "exception table entries with no os.replace or fcntl.flock in file:\n"
        + "\n".join(stale)
    )
