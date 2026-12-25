"""Repo-wide convention: tracked text files contain no raw CJK characters.

Tests that need CJK input spell it with backslash-u escapes or chr().
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x1100, 0x11FF),  # Hangul Jamo
    (0x2E80, 0x9FFF),  # CJK radicals .. unified ideographs
    (0xAC00, 0xD7AF),  # Hangul syllables
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
    (0xFE30, 0xFE4F),  # CJK compatibility forms
    (0xFF00, 0xFFEF),  # halfwidth and fullwidth forms
    (0x20000, 0x3FFFF),  # supplementary ideographic planes
)


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _CJK_RANGES)


def _raw_cjk_lines(
    root: Path, rel_paths: Iterable[str]
) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for rel in rel_paths:
        path = root / rel
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b"\x00" in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AssertionError(f"{rel}: not valid UTF-8: {exc}") from exc
        for lineno, line in enumerate(text.splitlines(), start=1):
            if any(_is_cjk(ch) for ch in line):
                hits.append((rel, lineno, ascii(line)))
    return hits


def _tracked_files(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return [p for p in result.stdout.decode("utf-8").split("\0") if p]


def test_tracked_files_contain_no_raw_cjk():
    hits = _raw_cjk_lines(_ROOT, _tracked_files(_ROOT))
    assert not hits, "raw CJK found:\n" + "\n".join(
        f"{path}:{lineno}: {escaped}" for path, lineno, escaped in hits
    )


def test_reports_raw_cjk_file_and_line(tmp_path):
    line2 = "x " + chr(0x65E5) + " y"
    (tmp_path / "a.txt").write_text("plain\n" + line2 + "\n", encoding="utf-8")
    assert _raw_cjk_lines(tmp_path, ["a.txt"]) == [("a.txt", 2, ascii(line2))]


def test_escaped_cjk_is_not_reported(tmp_path):
    (tmp_path / "b.py").write_text("\\" + "u65e5\n", encoding="ascii")
    assert _raw_cjk_lines(tmp_path, ["b.py"]) == []


def test_reports_every_hit_across_files(tmp_path):
    ch = chr(0x65E5)
    one = "a" + ch
    two = ch + "b"
    three = "c" + chr(0x3042)
    (tmp_path / "one.txt").write_text(f"{one}\nok\n{two}\n", encoding="utf-8")
    (tmp_path / "two.txt").write_text(f"ok\n{three}\n", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\x00" + ch.encode("utf-8"))
    result = _raw_cjk_lines(tmp_path, ["one.txt", "two.txt", "bin.dat"])
    assert result == [
        ("one.txt", 1, ascii(one)),
        ("one.txt", 3, ascii(two)),
        ("two.txt", 2, ascii(three)),
    ]
