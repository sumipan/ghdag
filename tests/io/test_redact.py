"""Tests for ghdag.io.redact."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ghdag.dag.task_launcher import _stdout_line_reader_redacting
from ghdag.io.redact import init_redact_patterns, redact_text

_SRC = str(Path(__file__).resolve().parents[2] / "src")


def test_redact_from_project_redact_file_on_task_launcher_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9623 AC1."""
    monkeypatch.delenv("GHDAG_REDACT_PATTERNS", raising=False)
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir(parents=True)
    (project_dir / "redact.yml").write_text(
        "CUSTOM_SECRET\tsecret-[0-9]+\n",
        encoding="utf-8",
    )
    code = f"""
import os
os.chdir({str(tmp_path)!r})
os.environ.pop("GHDAG_REDACT_PATTERNS", None)
import ghdag.dag.task_launcher  # noqa: F401
from ghdag.io.redact import redact_text
out = redact_text("value=secret-123")
assert out.text == "value=[REDACTED:CUSTOM_SECRET]", out.text
print("OK")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = _SRC
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "OK" in result.stdout


def test_custom_patterns_file(tmp_path: Path):
    path = tmp_path / "patterns.txt"
    path.write_text("# comment\nCUSTOM_SECRET\tsekret-[0-9]+\n", encoding="utf-8")
    init_redact_patterns(path)
    result = redact_text("value=sekret-999")
    assert result.text == "value=[REDACTED:CUSTOM_SECRET]"
    assert result.count == 1


def test_events_reader_redacts_and_appends_count(tmp_path: Path):
    init_redact_patterns(None)
    pat = "github_pat_" + ("z" * 80)
    line = json.dumps({"url": f"https://x-access-token:{pat}@github.com"}) + "\n"
    proc = subprocess.Popen(
        ["bash", "-c", f"printf %s '{line}'"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    buf = io.BytesIO()
    events_path = tmp_path / "events.jsonl"
    thread = threading.Thread(
        target=_stdout_line_reader_redacting,
        args=(proc, buf, events_path),
        daemon=True,
    )
    thread.start()
    proc.wait()
    thread.join()
    text = events_path.read_text(encoding="utf-8")
    assert pat not in text
    assert "[REDACTED:github_pat]" in text
    summary = json.loads(text.strip().splitlines()[-1])
    assert summary["redacted_count"] >= 1
