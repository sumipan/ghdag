import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ghdag.workflow import conditional_step
from ghdag.workflow.conditional_step import run_with_template, substitute_vars


def test_substitute_vars_basic():
    template = "Issue number: ${issue_number}"
    result = substitute_vars(template, {"issue_number": "42"})
    assert result == "Issue number: 42"


def test_substitute_vars_multiple():
    template = "${a} and ${b}"
    result = substitute_vars(template, {"a": "hello", "b": "world"})
    assert result == "hello and world"


def test_substitute_vars_double_dollar_unescaped():
    template = "$$VAR and ${key}"
    result = substitute_vars(template, {"key": "value"})
    assert result == "$VAR and value"


def test_substitute_vars_unknown_key_preserved():
    template = "${unknown} ${known}"
    result = substitute_vars(template, {"known": "x"})
    assert result == "${unknown} x"


def test_substitute_vars_empty_variables():
    template = "no vars here"
    assert substitute_vars(template, {}) == "no vars here"


def test_substitute_vars_double_dollar_only():
    template = "cd $$WORK_DIR && ls"
    result = substitute_vars(template, {})
    assert result == "cd $WORK_DIR && ls"


def test_run_with_template_passes_model(tmp_path):
    template_file = tmp_path / "test.md"
    template_file.write_text("order")

    with patch("ghdag.workflow.conditional_step.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        run_with_template(str(template_file), {}, model="claude-opus-4-6")

    cmd = mock_run.call_args[0][0]
    assert "--model" in cmd
    model_idx = cmd.index("--model")
    assert cmd[model_idx + 1] == "claude-opus-4-6"


def test_run_with_template_returns_exit_code(tmp_path):
    template_file = tmp_path / "test.md"
    template_file.write_text("order")

    with patch("ghdag.workflow.conditional_step.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=1)
        code = run_with_template(str(template_file), {})

    assert code == 1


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


def test_main_accepts_registered_stdin_engine(tmp_path, monkeypatch):
    """Issue Refs #8986 AC4."""
    from ghdag.core.engine_spec import ENGINE_SPECS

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
        default_model="sample-engine-fast",
        allowed_models=("sample-engine-fast",),
    )
)
""".lstrip(),
        encoding="utf-8",
    )
    template = tmp_path / "order.md"
    template.write_text("order", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    _write_engine_modules_config(tmp_path, "register_sample_engine")
    monkeypatch.delitem(sys.modules, "register_sample_engine", raising=False)
    _reset_engine_module_loader()
    argv = [
        "conditional_step",
        "--engine",
        "sample-engine",
        "--model",
        "sample-engine-fast",
        str(template),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        with patch.object(conditional_step, "run_with_template", return_value=0) as mock_run:
            with pytest.raises(SystemExit) as exc:
                conditional_step.main()
        assert exc.value.code == 0
        mock_run.assert_called_once_with(
            str(template),
            {},
            model="sample-engine-fast",
            engine="sample-engine",
        )
    finally:
        ENGINE_SPECS.pop("sample-engine", None)
        sys.modules.pop("register_sample_engine", None)
        _reset_engine_module_loader()


def test_main_rejects_argv_engine(tmp_path, monkeypatch):
    """Issue Refs #8986 AC5."""
    from ghdag.core.engine_spec import ENGINE_SPECS

    module_path = tmp_path / "register_argv_engine.py"
    module_path.write_text(
        """
from ghdag.llm import EngineSpec, InputMode, PromptFlag, register_engine

register_engine(
    EngineSpec(
        name="sample-shell",
        cli="sample-bash",
        input_mode=InputMode.ARGV,
        prompt_flag=PromptFlag.NONE,
        prompt_flag_token=None,
        model_flag=None,
        default_model=None,
        allowed_models=("sample-bash",),
    )
)
""".lstrip(),
        encoding="utf-8",
    )
    template = tmp_path / "order.md"
    template.write_text("order", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    _write_engine_modules_config(tmp_path, "register_argv_engine")
    monkeypatch.delitem(sys.modules, "register_argv_engine", raising=False)
    _reset_engine_module_loader()
    monkeypatch.setattr(
        sys,
        "argv",
        ["conditional_step", "--engine", "sample-shell", str(template)],
    )
    try:
        with pytest.raises(SystemExit) as exc:
            conditional_step.main()
        assert exc.value.code == 2
    finally:
        ENGINE_SPECS.pop("sample-shell", None)
        sys.modules.pop("register_argv_engine", None)
        _reset_engine_module_loader()
