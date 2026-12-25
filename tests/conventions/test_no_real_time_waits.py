"""Repo-wide convention: tests do not wait on real time.

Flagged: direct ``time.sleep`` calls (including ``from time import sleep``)
and process-wide patches of ``time.sleep``/``time.time``/``time.monotonic``,
which include dotted targets such as ``"pkg.mod.time.sleep"`` because
``mod.time`` is the shared ``time`` module. Patching a name bound in the
module under test, or injecting the function, is allowed.

Only calls are scanned; string literals (for example child-process scripts)
are not. Files in ``known_real_time_tests.txt`` are tolerated; the list may
only shrink.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_KNOWN = Path(__file__).with_name("known_real_time_tests.txt")

_CLOCK_NAMES = frozenset({"sleep", "time", "monotonic"})
_PATCH_FUNCS = frozenset({"setattr", "patch", "object"})
_DOTTED_CLOCK = re.compile(r"(^|\.)time\.(sleep|time|monotonic)$")


def _func_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _is_str(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_time_expr(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == "time") or (
        isinstance(node, ast.Attribute) and node.attr == "time"
    )


def _is_process_wide_patch(call: ast.Call) -> bool:
    if _func_name(call.func) not in _PATCH_FUNCS or not call.args:
        return False
    first = call.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return bool(_DOTTED_CLOCK.search(first.value))
    if _is_time_expr(first) and len(call.args) > 1:
        second = call.args[1]
        return isinstance(second, ast.Constant) and isinstance(second.value, str) and second.value in _CLOCK_NAMES
    return False


def _violations(root: Path, rel_paths: Iterable[str]) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for rel in rel_paths:
        path = root / rel
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        sleep_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "time":
                for alias in node.names:
                    if alias.name == "sleep":
                        sleep_names.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "sleep"
                and isinstance(func.value, ast.Name)
                and func.value.id == "time"
            ) or (isinstance(func, ast.Name) and func.id in sleep_names):
                hits.append((rel, node.lineno, "sleep-call"))
            elif _is_process_wide_patch(node):
                hits.append((rel, node.lineno, "process-wide-patch"))
    return sorted(hits)


def _test_files(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix() for p in (root / "tests").rglob("*.py") if "__pycache__" not in p.parts
    )


def _known(root: Path = _ROOT) -> dict[str, str]:
    entries: dict[str, str] = {}
    path = root / "tests" / "conventions" / _KNOWN.name
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, reason = line.partition("#")
        if not sep or not reason.strip() or not name.strip():
            raise AssertionError(f"{_KNOWN.name}:{n}: entry needs a reason, written `path  # reason`")
        entries[name.strip()] = reason.strip()
    return entries


def test_test_tree_has_no_real_time_waits() -> None:
    known = _known()
    bad = [h for h in _violations(_ROOT, _test_files(_ROOT)) if h[0] not in known]
    assert not bad, "tests wait on real time:\n" + "\n".join(f"{p}:{n}: {kind}" for p, n, kind in bad)


def test_known_list_entries_still_violate() -> None:
    stale = [rel for rel in _known() if not (_ROOT / rel).is_file() or not _violations(_ROOT, [rel])]
    assert not stale, "remove stale lines from known_real_time_tests.txt: " + ", ".join(stale)


def _scan(tmp_path: Path, source: str) -> list[tuple[str, int, str]]:
    (tmp_path / "t.py").write_text(source, encoding="utf-8")
    return _violations(tmp_path, ["t.py"])


def test_reports_direct_sleep_call(tmp_path: Path) -> None:
    assert _scan(tmp_path, "import time\ntime.sleep(0.1)\n") == [("t.py", 2, "sleep-call")]


def test_reports_from_import_sleep_call(tmp_path: Path) -> None:
    src = "from time import sleep as nap\nnap(0.1)\n"
    assert _scan(tmp_path, src) == [("t.py", 2, "sleep-call")]
    assert _scan(tmp_path, "from time import sleep\nsleep(0.1)\n") == [("t.py", 2, "sleep-call")]


def test_reports_process_wide_string_patch(tmp_path: Path) -> None:
    src = (
        'monkeypatch.setattr("time.sleep", rec.append)\n'
        'mock.patch("time.monotonic")\n'
        'monkeypatch.setattr("ghdag.x.time.sleep", f)\n'
    )
    assert _scan(tmp_path, src) == [
        ("t.py", 1, "process-wide-patch"),
        ("t.py", 2, "process-wide-patch"),
        ("t.py", 3, "process-wide-patch"),
    ]


def test_reports_setattr_on_time_module(tmp_path: Path) -> None:
    src = 'monkeypatch.setattr(time, "sleep", f)\npatch.object(time, "time")\n'
    assert _scan(tmp_path, src) == [
        ("t.py", 1, "process-wide-patch"),
        ("t.py", 2, "process-wide-patch"),
    ]


def test_accepts_module_local_patch(tmp_path: Path) -> None:
    src = (
        'monkeypatch.setattr("ghdag.some_module.sleep", f)\n'
        'monkeypatch.setattr(some_module, "sleep", f)\n'
        'SCRIPT = "import time; time.sleep(3600)"\n'
    )
    assert _scan(tmp_path, src) == []
