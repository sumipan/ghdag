"""``probe_quota_windows`` result paths and ``exhausted_resume_at``.

Only the engine CLI is faked: a ``sh`` script alone on ``PATH``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.metrics import QuotaWindow
from ghdag.llm.quota_probe import exhausted_resume_at, probe_quota_windows

FIXTURES = Path(__file__).parent / "fixtures" / "cli_output"
STDOUT_MARK = "--- stdout ---"
STDERR_MARK = "--- stderr ---"
PROBE_SPEC = next(
    s for s in ENGINE_SPECS.values()
    if s.quota_probe_model is not None and (FIXTURES / s.name / "success.txt").is_file()
)
T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def bin_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", str(path))
    return path


def write_fake_cli(bin_dir, body):
    path = bin_dir / PROBE_SPEC.cli
    path.write_text("#!/bin/sh\n/bin/cat > /dev/null\n" + body + "\n")
    path.chmod(0o755)


def fixture_stdout():
    text = (FIXTURES / PROBE_SPEC.name / "success.txt").read_text()
    return text.split(STDOUT_MARK + "\n", 1)[1].split("\n" + STDERR_MARK, 1)[0] + "\n"


def test_probe_keeps_windows_when_exit_code_is_nonzero(bin_dir, tmp_path):
    out = tmp_path / "out.txt"
    out.write_text(fixture_stdout())
    write_fake_cli(bin_dir, f"/bin/cat '{out}'\nexit 3")
    result = probe_quota_windows(PROBE_SPEC.name)
    assert result.returncode == 3
    assert result.windows


def test_probe_reports_missing_executable(bin_dir):
    result = probe_quota_windows(PROBE_SPEC.name)
    assert result.returncode == 127
    assert result.windows == ()


def test_probe_reports_timeout(bin_dir):
    write_fake_cli(bin_dir, "exec /bin/sleep 30")
    result = probe_quota_windows(PROBE_SPEC.name, timeout=1)
    assert result.returncode == 124
    assert result.windows == ()


def test_exhausted_resume_at_uses_latest_used_up_window():
    windows = [
        QuotaWindow(300, 100.0, T0 + timedelta(hours=5)),
        QuotaWindow(600, 120.0, T0 + timedelta(hours=9)),
        QuotaWindow(900, 99.0, T0 + timedelta(hours=20)),
    ]
    assert exhausted_resume_at(windows) == T0 + timedelta(hours=9)


def test_exhausted_resume_at_is_none_without_used_up_window():
    assert exhausted_resume_at([QuotaWindow(300, 99.9, T0)]) is None
    assert exhausted_resume_at([]) is None
