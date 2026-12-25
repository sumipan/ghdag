"""The line lint command must run every check command that CI runs."""

import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "test.yml"
CHECKS = ROOT / ".issuesmith" / "checks.yaml"

CHECK_TOOLS = frozenset({"ruff", "mypy", "lint-imports"})


def _ci_check_commands(workflow_path: Path) -> list[str]:
    data = yaml.safe_load(workflow_path.read_text())
    found: list[str] = []
    for job in (data.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            run = step.get("run")
            if not isinstance(run, str):
                continue
            run = run.strip()
            if not run or "\n" in run:
                continue
            if run.split()[0] in CHECK_TOOLS and run not in found:
                found.append(run)
    return found


def _lint_commands(checks_path: Path) -> list[str]:
    data = yaml.safe_load(checks_path.read_text())
    command = data["lint"]["command"]
    if isinstance(command, list):
        if len(command) >= 3 and command[0] == "sh" and command[1] == "-c":
            text = str(command[2])
        else:
            text = " ".join(str(c) for c in command)
    else:
        text = str(command)
    return [part.strip() for part in text.split("&&") if part.strip()]


def _missing_ci_checks(workflow_path: Path, checks_path: Path) -> list[str]:
    lint = _lint_commands(checks_path)
    return [c for c in _ci_check_commands(workflow_path) if c not in lint]


def test_ci_check_commands_are_found():
    commands = _ci_check_commands(WORKFLOW)
    assert commands, "no CI check commands found"
    for expected in ("ruff check src/", "mypy", "lint-imports"):
        assert expected in commands, f"{expected!r} not found in {commands}"


def test_line_lint_runs_every_ci_check():
    missing = _missing_ci_checks(WORKFLOW, CHECKS)
    assert missing == [], f"line lint command in {CHECKS} is missing CI checks: {missing}"


def test_missing_ci_check_is_reported(tmp_path):
    workflow = tmp_path / "test.yml"
    checks = tmp_path / "checks.yaml"
    shutil.copy(WORKFLOW, workflow)
    shutil.copy(CHECKS, checks)

    data = yaml.safe_load(checks.read_text())
    original = data["lint"]["command"][2]
    changed = original.replace(" && mypy", "")
    assert changed != original
    data["lint"]["command"][2] = changed
    checks.write_text(yaml.safe_dump(data))

    assert _missing_ci_checks(workflow, checks) == ["mypy"]
