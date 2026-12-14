"""Tests for ghdag.cli — AC1 - AC11.

Test approach:
- Parse validation via main(argv=[...])
- Mock DagEngine / WorkflowDispatcher; assert correct args
- Error cases assert SystemExit code
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


def _write_folder_workflow(parent: Path, folder_name: str, yaml_content: str) -> Path:
    wf_dir = parent / folder_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "workflow.yml").write_text(yaml_content, encoding="utf-8")
    return wf_dir


# ---------------------------------------------------------------------------
# AC2: version
# ---------------------------------------------------------------------------


class TestVersion:
    def test_version_outputs_version_string(self, capsys):
        from ghdag import __version__
        from ghdag.cli import main

        main(["version"])
        captured = capsys.readouterr()
        assert captured.out.strip() == __version__

    def test_version_json_outputs_object(self, capsys):
        from ghdag import __version__
        from ghdag.cli import main

        main(["version", "--json"])
        captured = capsys.readouterr()
        assert json.loads(captured.out.strip()) == {"version": __version__}


class TestStatusJson:
    def test_running_only_json_empty_array(self, tmp_path, capsys):
        from ghdag.cli import main

        running_dir = tmp_path / "running"
        running_dir.mkdir()
        main(
            [
                "status",
                "--running",
                "--running-dir",
                str(running_dir),
                "--json",
            ]
        )
        captured = capsys.readouterr()
        assert json.loads(captured.out) == []

    def test_issue_and_running_json_single_object(self, tmp_path, capsys):
        from ghdag.cli import main
        from ghdag.status import IssueStatus, RunningTask, StepStatus

        mock_status = IssueStatus(
            generation=2,
            running=False,
            steps=[
                StepStatus(
                    uuid="uuid-a",
                    step_name="step-a",
                    depends=[],
                    status="success",
                    started_at=None,
                    elapsed_sec=None,
                    result_path=None,
                )
            ],
            orphan_uuids=["orphan-1"],
        )

        mock_task = RunningTask(
            uuid="run-1",
            engine="cursor",
            pid=99,
            started_at="2020-01-01T00:00:00Z",
            elapsed_sec=1.5,
        )

        with (
            patch("ghdag.status.issue_status", return_value=mock_status),
            patch("ghdag.status.running_tasks", return_value=[mock_task]),
        ):
            main(
                [
                    "status",
                    "--issue",
                    "1",
                    "--handler",
                    "h",
                    "--workflow",
                    "w",
                    "--running",
                    "--json",
                    "--exec-jsonl",
                    str(tmp_path / "jobs/exec.jsonl"),
                    "--state-dir",
                    str(tmp_path / "state"),
                    "--done-dir",
                    str(tmp_path / "done"),
                    "--running-dir",
                    str(tmp_path / "running"),
                ]
            )
        captured = capsys.readouterr()
        body = json.loads(captured.out)
        assert "steps" in body
        assert "running_tasks" in body
        assert len(body["running_tasks"]) == 1

    def test_status_json_without_target_exits_with_usage_error(self, capsys):
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc:
            main(["status", "--json"])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        payload = json.loads(captured.out.strip())
        assert payload["error"]["code"] == "STATUS_TARGET_REQUIRED"
        assert payload["error"]["hint"]


class TestCliUsageErrors:
    """Refs #8425 AC1, AC2, AC11."""

    def test_missing_required_arg_reports_cli_usage(self, capsys):
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc:
            main(["quota", "report", "claude", "--status", "paused"])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert captured.err.startswith("error[CLI_USAGE]: ")
        assert any(line.startswith("  hint: ") for line in captured.err.splitlines())

    def test_missing_required_arg_json_reports_cli_usage(self, capsys):
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc:
            main(
                [
                    "quota",
                    "report",
                    "claude",
                    "--status",
                    "paused",
                    "--json",
                ]
            )
        assert exc.value.code == 2
        captured = capsys.readouterr()
        payload = json.loads(captured.out.strip())
        assert payload["error"]["code"] == "CLI_USAGE"
        assert payload["error"]["hint"]

    def test_help_and_version_unchanged(self, capsys):
        from ghdag import __version__
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc:
            main(["--help"])
        assert exc.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.startswith("usage: ")
        assert captured.err == ""

        with pytest.raises(SystemExit) as exc:
            main(["quota", "report", "--help"])
        assert exc.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.startswith("usage: ")
        assert captured.err == ""

        main(["version"])
        captured = capsys.readouterr()
        assert captured.out.strip() == __version__


def _reset_engine_module_loader() -> None:
    import ghdag.llm.registry as registry

    registry._LOAD_COMPLETE = False
    registry._LOADING = False
    registry._LOADED_MODULES.clear()


def _write_engine_modules_config(root: Path, *modules: str) -> None:
    project_dir = root / ".ghdag"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "config.yml").write_text(
        "engine_modules: [" + ", ".join(modules) + "]\n", encoding="utf-8"
    )


class TestEngineModuleLoader:
    """Refs sumipan/ghdag#8882 AC4."""

    def test_engine_modules_load_before_cli_dispatch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        module_path = tmp_path / "register_sample_engine.py"
        module_path.write_text(
            """
from ghdag.llm import EngineSpec, InputMode, PromptFlag, register_engine

register_engine(
    EngineSpec(
        name="sample-engine",
        cli="sample-cli",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model="sample-model",
        allowed_models=("sample-model",),
    )
)
""".lstrip(),
            encoding="utf-8",
        )
        workflow_dir = tmp_path / "workflows"
        workflow_dir.mkdir()
        wf_dir = _write_folder_workflow(
            workflow_dir,
            "test",
            """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        engine: sample-engine
        model: sample-model
""",
        )
        (wf_dir / "step1.md").write_text("# step\n", encoding="utf-8")

        monkeypatch.chdir(tmp_path)
        _write_engine_modules_config(tmp_path, "register_sample_engine")
        _reset_engine_module_loader()
        from ghdag.cli import main
        from ghdag.core.engine_spec import ENGINE_SPECS

        try:
            main(["validate", str(workflow_dir)])
        finally:
            ENGINE_SPECS.pop("sample-engine", None)
            _reset_engine_module_loader()

    def test_engine_module_import_failure_reports_code(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        _write_engine_modules_config(tmp_path, "missing_engine_module")
        _reset_engine_module_loader()
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc:
            main(["validate", str(tmp_path), "--json"])
        assert exc.value.code == 3
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["error"]["code"] == "ENGINE_MODULE_IMPORT_FAILED"
        assert payload["error"]["hint"]


def test_moved_env_var_stops_cli_with_destination(tmp_path: Path) -> None:
    """AC-1: ``GHDAG_LLM_MODELS`` makes ``ghdag llm --list-models`` fail with ``ENV_MOVED``.

    Refs #9968.
    """
    import subprocess

    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    env["GHDAG_LLM_MODELS"] = str(tmp_path / "models.yml")

    proc = subprocess.run(
        [sys.executable, "-m", "ghdag", "llm", "--list-models", "--engine", "claude"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
    )

    assert proc.returncode != 0
    assert "error[ENV_MOVED]" in proc.stderr
    assert "GHDAG_LLM_MODELS" in proc.stderr
    assert ".ghdag/models.yml" in proc.stderr


class TestPythonM:
    def test_python_m_help_exits_0(self):
        import subprocess

        worktree_root = Path(__file__).resolve().parents[2]
        env = {**os.environ, "PYTHONPATH": str(worktree_root / "src")}
        result = subprocess.run(
            [sys.executable, "-m", "ghdag", "--help"],
            capture_output=True,
            text=True,
            cwd=str(worktree_root),
            env=env,
        )
        assert result.returncode == 0


# ---------------------------------------------------------------------------
# AC8: log level
# ---------------------------------------------------------------------------


class TestLogLevel:
    def _run_with_dummy_exec(self, argv: list[str], tmp_path) -> None:
        exec_md = tmp_path / "exec.jsonl"
        exec_md.write_text("")
        with patch("ghdag.dag.engine.DagEngine"), \
             patch("ghdag.dag.models.DagConfig"):
            from ghdag.cli import main
            main(argv + ["run", str(exec_md)])

    def test_verbose_sets_debug(self, tmp_path):
        self._run_with_dummy_exec(["--verbose"], tmp_path)
        assert logging.getLogger().level == logging.DEBUG

    def test_quiet_sets_warning(self, tmp_path):
        self._run_with_dummy_exec(["--quiet"], tmp_path)
        assert logging.getLogger().level == logging.WARNING

    def test_default_sets_info(self, tmp_path):
        self._run_with_dummy_exec([], tmp_path)
        assert logging.getLogger().level == logging.INFO
