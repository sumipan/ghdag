"""Contract: the README Quick Start script runs as written.

The bash block after the ``ghdag-localforge-quick-start`` marker is executed in a
temporary directory with no GitHub access. It must exit 0, leave
``quickstart.out`` behind and close its single task with the done value ``0``.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_MARKER = "<!-- ghdag-localforge-quick-start -->"
_SAFETY_TIMEOUT_SEC = 120


def _quick_start_script() -> str:
    lines = (_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    try:
        start = lines.index(_MARKER)
    except ValueError:
        pytest.fail(f"README.md has no line {_MARKER!r}")
    if start + 1 >= len(lines) or lines[start + 1].strip() != "```bash":
        pytest.fail("the marker is not directly followed by a ```bash fence")
    body: list[str] = []
    for line in lines[start + 2 :]:
        if line.strip() == "```":
            return "\n".join(body) + "\n"
        body.append(line)
    pytest.fail("the Quick Start ```bash block is not closed")


def test_readme_quick_start_runs_as_written(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    if shutil.which("git") is None or shutil.which("bash") is None:
        pytest.skip("git and bash are required")
    script = _quick_start_script()

    shim = tmp_path_factory.mktemp("bin")
    python_shim = shim / "python"
    python_shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    python_shim.chmod(0o755)
    env = dict(os.environ)
    env["GHDAG_QUICKSTART_WORKDIR"] = str(tmp_path)
    env["PYTHONPATH"] = str(_ROOT / "src")
    env["PATH"] = f"{shim}{os.pathsep}{env.get('PATH', '')}"

    proc = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=_SAFETY_TIMEOUT_SEC,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert (tmp_path / "quickstart.out").exists()
    done = [p for p in (tmp_path / "jobs" / "done").iterdir() if p.is_file()]
    assert len(done) == 1
    assert done[0].read_text(encoding="utf-8").strip() == "0"
