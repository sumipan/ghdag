import os
import subprocess
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[1]
_STEP_RUN = next(
    s["run"]
    for job in yaml.safe_load((_REPO / ".github/workflows/release.yml").read_text())["jobs"].values()
    for s in job["steps"]
    if isinstance(s, dict) and s.get("name") == "Extract CHANGELOG entry"
)
_SAMPLE = (
    "## [Unreleased]\n\n- pending\n\n## [1.1.0]\n\n- bracketed release\n\n"
    "## 1.0.0 - 2026-01-01\n\n- dated release\n\n## 0.9.0 - 2025-12-01\n\n- last section\n"
)


def _extract(tmp_path: Path, version: str) -> tuple[str, str]:
    (tmp_path / "CHANGELOG.md").write_text(_SAMPLE)
    notes = tmp_path / "notes.md"
    r = subprocess.run(
        ["bash", "-c", _STEP_RUN],
        cwd=tmp_path,
        env={**os.environ, "VERSION": version, "NOTES_FILE": str(notes)},
        capture_output=True,
        text=True,
    )
    return notes.read_text() if notes.exists() else "", r.stderr


@pytest.mark.parametrize(
    "version, expected",
    [
        ("1.0.0", "## 1.0.0 - 2026-01-01\n\n- dated release"),
        ("1.1.0", "## [1.1.0]\n\n- bracketed release"),
        ("0.9.0", "## 0.9.0 - 2025-12-01\n\n- last section"),
    ],
)
def test_extract_changelog_section(tmp_path, version, expected):
    notes, err = _extract(tmp_path, version)
    assert notes.strip() == expected and "Unreleased" not in notes and "warning" not in err


def test_extract_missing_version_fallback(tmp_path):
    notes, err = _extract(tmp_path, "2.0.0")
    assert notes == "Release 2.0.0\n" and "warning" in err and "2.0.0" in err
