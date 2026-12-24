"""The README ``Public API`` section must not advertise deep import paths."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

README = Path(__file__).resolve().parents[2] / "README.md"

_TOKEN = re.compile(r"ghdag(?:\.\w+){2,}")
_SPAN = re.compile(r"`([^`]+)`")


def public_api_section(readme: str) -> str:
    lines = readme.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == "## Public API")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## "):
            end = i
            break
    return "\n".join(lines[start:end])


def _all_of(package: str) -> set[str] | None:
    try:
        mod = importlib.import_module(package)
    except ImportError:
        return None
    return set(getattr(mod, "__all__", []) or [])


def find_deep_path_violations(section: str) -> list[str]:
    out: list[str] = []
    for span in _SPAN.findall(section):
        for tok in _TOKEN.findall(span):
            parts = tok.split(".")
            names = _all_of(f"ghdag.{parts[1]}")
            if names is None or parts[2] not in names:
                out.append(tok)
    return out


def find_all_table_violations(section: str) -> list[str]:
    out: list[str] = []
    in_table = False
    for line in section.splitlines():
        if line.startswith("### "):
            in_table = line.startswith("### Package `__all__`")
            continue
        if not in_table or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        m = re.fullmatch(r"`(ghdag(?:\.\w+)*)`", cells[0])
        if not m:
            continue
        names = _all_of(m.group(1))
        for name in _SPAN.findall(cells[1]):
            if names is None or name not in names:
                out.append(f"{m.group(1)}: {name}")
    return out


def test_no_deep_paths_in_public_api() -> None:
    section = public_api_section(README.read_text(encoding="utf-8"))
    assert find_deep_path_violations(section) == []


def test_all_table_names_are_exported() -> None:
    section = public_api_section(README.read_text(encoding="utf-8"))
    assert find_all_table_violations(section) == []


def test_deep_path_sample_is_flagged() -> None:
    sample = "## Public API\n\nSee `ghdag.io.done.done_failure_class`.\n\n## Next\n"
    assert find_deep_path_violations(public_api_section(sample))


def test_all_table_sample_is_flagged() -> None:
    sample = (
        "### Package `__all__`\n\n| Package | Public symbols |\n|---|---|\n"
        "| `ghdag.workflow` | `typecheck_dag` |\n"
    )
    assert len(find_all_table_violations(sample)) == 1
