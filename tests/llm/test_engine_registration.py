"""Engine registration — Refs sumipan/ghdag#8882."""

from __future__ import annotations

import dataclasses
import json
import logging
import shlex
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ghdag.core.command import build_llm_cmd, inject_resume, render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.core.exceptions import ConfigError
from ghdag.core.models.metrics import FailureClass, QuotaWindow, TokenUsage
from ghdag.llm import DANGEROUS_FULL_ACCESS, TEXT_ONLY, EngineErrorKind, Permission, call, classify_common_failure
from ghdag.llm.ndjson_prompt import wrap_prompt
from ghdag.llm.quota_probe import probe_quota_windows
from ghdag.llm.registry import register_engine
from ghdag.metrics import FailureClass as MetricsFailureClass
from ghdag.workflow.loader import ValidationError, load_workflows

_SAMPLE_ENGINE = "sample-engine"
_SAMPLE_MODEL = "sample-model"
_SAMPLE_NDJSON = "sample-ndjson"
_SAMPLE_PROBE = "sample-probe"
_ADAPTER_MODULE = "ghdag._test_sample_engine_adapter_8882"
_PERM_MODULE = "ghdag._test_sample_ndjson_perm_8983"
_FULL_ADAPTER_MODULE = "ghdag._test_sample_full_adapter_8983"
_PROBE_ADAPTER_MODULE = "ghdag._test_sample_probe_adapter_8983"
_PLAIN_STDIN = "sample-plain"
_PLAIN_MODEL = "sample-model"


def _sample_spec(*, adapter_ref: str) -> EngineSpec:
    return EngineSpec(
        name=_SAMPLE_ENGINE,
        cli="sample-cli",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model=_SAMPLE_MODEL,
        allowed_models=(_SAMPLE_MODEL,),
        output_adapter=adapter_ref,
    )


def _install_sample_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    class SampleAdapter:
        def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
            return b"registered-body"

        def extract_token_usage(self, stdout: bytes, stderr: bytes):
            return None

        def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple:
            return ()

        def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
            return "sample-session"

        def extract_error(self, stdout: bytes, stderr: bytes):
            return None

        def classify_failure(
            self,
            returncode: int,
            stdout: bytes,
            stderr: bytes,
        ) -> FailureClass | None:
            return FailureClass.ENGINE_ERROR

    module = types.ModuleType(_ADAPTER_MODULE)
    module.SampleAdapter = SampleAdapter
    monkeypatch.setitem(sys.modules, _ADAPTER_MODULE, module)


def _install_ndjson_permission_builder(monkeypatch: pytest.MonkeyPatch) -> None:

    def build_flags(
        permission: Permission, dangerously_skip_permissions: bool
    ) -> list[str]:
        bypass = (
            dangerously_skip_permissions
            or permission.permission_mode == "bypassPermissions"
        )
        flags: list[str] = []
        if permission.sandbox == "readonly":
            if bypass:
                raise ValueError(
                    "sandbox='readonly' conflicts with bypass permissions"
                )
            flags.append("--mode=plan")
        elif bypass:
            flags.append("--dangerously-skip-permissions")
        else:
            flags.append("--mode=accept-edits")
        flags += ["--input-format", "stream-json", "--output-format", "stream-json"]
        return flags

    module = types.ModuleType(_PERM_MODULE)
    module.build_flags = build_flags
    monkeypatch.setitem(sys.modules, _PERM_MODULE, module)


def _ndjson_spec(
    *,
    adapter_ref: str,
    name: str = _SAMPLE_NDJSON,
    prelaunch_quota_probe: bool = False,
    resume_binds_workspace: bool = False,
) -> EngineSpec:
    return EngineSpec(
        name=name,
        cli="sample-ndjson-cli",
        input_mode=InputMode.STDIN_NDJSON,
        prompt_flag=PromptFlag.NONE,
        prompt_flag_token=None,
        model_flag="--model",
        default_model=_SAMPLE_MODEL,
        allowed_models=(_SAMPLE_MODEL,),
        extra_args=("--input-format", "stream-json", "--output-format", "stream-json"),
        verified=False,
        resume_style="flag",
        resume_binds_workspace=resume_binds_workspace,
        prelaunch_quota_probe=prelaunch_quota_probe,
        output_adapter=adapter_ref,
        permission_flag_builder=f"{_PERM_MODULE}:build_flags",
        bypass_permission_mode=True,
        quota_probe_model=_SAMPLE_MODEL if prelaunch_quota_probe else None,
    )


def _install_public_surface_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Adapter implemented with only ``ghdag.llm`` and ``ghdag.metrics`` imports."""

    adapter_source = f'''
from ghdag.llm import EngineError, EngineErrorKind, EngineOutputAdapter, classify_common_failure
from ghdag.metrics import FailureClass, QuotaWindow, TokenUsage

class PublicSurfaceAdapter:
    def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
        return b"adapter-body"

    def extract_token_usage(self, stdout: bytes, stderr: bytes) -> TokenUsage | None:
        return TokenUsage(42, 7)

    def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple[QuotaWindow, ...]:
        return (QuotaWindow(60, 50.0, __import__("datetime").datetime(2099, 1, 1)),)

    def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
        return "adapter-session"

    def extract_error(self, stdout: bytes, stderr: bytes) -> EngineError | None:
        if stderr:
            return EngineError(EngineErrorKind.UNKNOWN, stderr.decode(), False)
        return None

    def classify_failure(
        self,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
    ) -> FailureClass | None:
        _ = EngineErrorKind.UNKNOWN
        return classify_common_failure(
            "{_SAMPLE_ENGINE}", stdout, stderr, returncode=returncode
        ) or FailureClass.ENGINE_ERROR

adapter: EngineOutputAdapter = PublicSurfaceAdapter()
'''
    module = types.ModuleType(_FULL_ADAPTER_MODULE)
    exec(adapter_source, module.__dict__)  # noqa: S102
    monkeypatch.setitem(sys.modules, _FULL_ADAPTER_MODULE, module)


def _install_probe_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timezone

    class ProbeAdapter:
        def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
            return stdout

        def extract_token_usage(self, stdout: bytes, stderr: bytes):
            return None

        def extract_quota_windows(self, stdout: bytes, stderr: bytes) -> tuple:
            return ()

        def extract_session_id(self, stdout: bytes, stderr: bytes) -> str | None:
            return None

        def extract_error(self, stdout: bytes, stderr: bytes):
            return None

        def classify_failure(self, returncode: int, stdout: bytes, stderr: bytes):
            return None

        def usage_probe_argv(self) -> list[str]:
            payload = json.dumps({"windows": [{"used_percent": 99.0}]})
            return ["sh", "-c", f"echo '{payload}'"]

        def quota_windows_from_usage(
            self, stdout: str, model: str
        ) -> tuple[QuotaWindow, ...]:
            used = float(json.loads(stdout)["windows"][0]["used_percent"])
            return (QuotaWindow(10080, used, datetime(2099, 1, 1, tzinfo=timezone.utc)),)

    module = types.ModuleType(_PROBE_ADAPTER_MODULE)
    module.ProbeAdapter = ProbeAdapter
    monkeypatch.setitem(sys.modules, _PROBE_ADAPTER_MODULE, module)


def _unregister_engine(name: str) -> None:
    ENGINE_SPECS.pop(name, None)
    from ghdag.llm import engines as engines_mod

    engines_mod.ENGINE_DEFAULTS.pop(name, None)
    engines_mod._ENGINE_MODELS = None


def _plain_stdin_spec() -> EngineSpec:
    return EngineSpec(
        name=_PLAIN_STDIN,
        cli="sample-plain-cli",
        input_mode=InputMode.STDIN,
        prompt_flag=PromptFlag.FLAG_ONLY,
        prompt_flag_token="-p",
        model_flag="--model",
        default_model=_PLAIN_MODEL,
        danger_flag=None,
        extra_args=("--approval-mode", "yolo"),
        verified=False,
        unsupported_permission_attrs=frozenset(
            {
                "disallowed_tools",
                "allowed_tools",
                "permission_mode",
                "stream",
                "sandbox",
                "resume",
                "web_search",
            }
        ),
        allowed_models=(_PLAIN_MODEL,),
    )


@pytest.fixture
def plain_stdin_engine(monkeypatch: pytest.MonkeyPatch):
    """Register a STDIN engine with gemini-like CLI shape (verified=False)."""
    register_engine(_plain_stdin_spec())
    yield
    _unregister_engine(_PLAIN_STDIN)


@pytest.fixture
def sample_engine(monkeypatch: pytest.MonkeyPatch):
    """Register sample-engine and remove it after the test."""
    _install_sample_adapter(monkeypatch)
    adapter_ref = f"{_ADAPTER_MODULE}:SampleAdapter"
    register_engine(_sample_spec(adapter_ref=adapter_ref))
    yield
    _unregister_engine(_SAMPLE_ENGINE)


@pytest.fixture
def sample_ndjson_engine(monkeypatch: pytest.MonkeyPatch):
    _install_sample_adapter(monkeypatch)
    _install_ndjson_permission_builder(monkeypatch)
    adapter_ref = f"{_ADAPTER_MODULE}:SampleAdapter"
    register_engine(_ndjson_spec(adapter_ref=adapter_ref))
    yield ENGINE_SPECS[_SAMPLE_NDJSON]
    _unregister_engine(_SAMPLE_NDJSON)


def _write_folder_workflow(parent: Path, folder_name: str, yaml_content: str) -> Path:
    wf_dir = parent / folder_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "workflow.yml").write_text(yaml_content, encoding="utf-8")
    return wf_dir


def _workflow_dir(tmp_path: Path, *, engine: str) -> Path:
    yaml_content = f"""\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        engine: {engine}
        model: {_SAMPLE_MODEL}
"""
    wf_dir = _write_folder_workflow(tmp_path, "test", yaml_content)
    (wf_dir / "step1.md").write_text("# step\n", encoding="utf-8")
    return tmp_path


def test_registered_engine_loads_workflow_and_unknown_still_fails(
    tmp_path: Path,
    sample_engine: None,
) -> None:
    """Refs sumipan/ghdag#8882 AC1."""
    workflows = load_workflows(_workflow_dir(tmp_path, engine=_SAMPLE_ENGINE))
    assert workflows[0].handlers["h"].steps[0].engine == _SAMPLE_ENGINE

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(_workflow_dir(bad_dir, engine="not-registered-engine"))
    assert exc_info.value.code == "STEP_ENGINE_UNKNOWN"
    assert "available engines:" in (exc_info.value.hint or "")


def test_registered_engine_builds_command_and_parses_call_result(
    sample_engine: None,
) -> None:
    """Refs sumipan/ghdag#8882 AC2."""
    cmd = build_llm_cmd(_SAMPLE_ENGINE, _SAMPLE_MODEL, "order.md")
    assert cmd == ["sample-cli", "--model", _SAMPLE_MODEL, "-p"]

    with patch("ghdag.llm.engines.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            stdout="ignored",
            stderr="",
            returncode=0,
        )
        success = call(
            "prompt",
            route=[(_SAMPLE_ENGINE, _SAMPLE_MODEL)],
        )
        mock_run.return_value = MagicMock(
            stdout="ignored",
            stderr="",
            returncode=1,
        )
        failed = call(
            "prompt",
            route=[(_SAMPLE_ENGINE, _SAMPLE_MODEL)],
        )

    assert success.body == "registered-body"
    assert success.session_id == "sample-session"
    assert failed.failure_class == FailureClass.ENGINE_ERROR


def test_duplicate_engine_reports_code_and_hint(
    monkeypatch: pytest.MonkeyPatch,
    sample_engine: None,
) -> None:
    """Refs sumipan/ghdag#8882 AC3."""
    _install_sample_adapter(monkeypatch)
    adapter_ref = f"{_ADAPTER_MODULE}:SampleAdapter"
    with pytest.raises(ConfigError) as exc_info:
        register_engine(_sample_spec(adapter_ref=adapter_ref))
    assert exc_info.value.code == "ENGINE_ALREADY_REGISTERED"
    assert exc_info.value.hint

    with pytest.raises(ConfigError) as builtin_exc:
        register_engine(
            EngineSpec(
                name="claude",
                cli="other-cli",
                input_mode=InputMode.STDIN,
                prompt_flag=PromptFlag.FLAG_ONLY,
                prompt_flag_token="-p",
                model_flag="--model",
                default_model="m",
            )
        )
    assert builtin_exc.value.code == "ENGINE_ALREADY_REGISTERED"
    assert builtin_exc.value.hint


def test_public_adapter_contract_round_trips_registered_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registered adapter can rely on public package exports only."""
    _install_public_surface_adapter(monkeypatch)
    _install_ndjson_permission_builder(monkeypatch)
    adapter_ref = f"{_FULL_ADAPTER_MODULE}:PublicSurfaceAdapter"
    name = "sample-public"
    register_engine(_ndjson_spec(adapter_ref=adapter_ref, name=name))
    try:
        with patch("ghdag.llm.engines.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
            success = call("prompt", route=[(name, _SAMPLE_MODEL)])
            mock_run.return_value = MagicMock(stdout="", stderr="err", returncode=1)
            failed = call("prompt", route=[(name, _SAMPLE_MODEL)])
        assert success.body == "adapter-body"
        assert success.session_id == "adapter-session"
        assert success.usage == TokenUsage(42, 7)
        assert failed.failure_class is MetricsFailureClass.ENGINE_ERROR
        assert failed.error is not None
        assert failed.error.kind is EngineErrorKind.UNKNOWN
        _ = classify_common_failure(name, b"", b"err", returncode=1)
    finally:
        _unregister_engine(name)


def test_registered_ndjson_engine_wraps_stdin_and_injects_resume(
    sample_ndjson_engine: EngineSpec,
) -> None:
    """A registered NDJSON engine retains wrapping and resume behavior."""
    spec = sample_ndjson_engine
    cmd = render_exec_command(spec, order_path="o.md", model="m")
    assert cmd.startswith(
        f"{shlex.quote(sys.executable)} -m ghdag.llm.ndjson_prompt < o.md | "
    )
    assert "sample-ndjson-cli --model 'm'" in cmd
    assert "--input-format stream-json" in cmd
    assert "--output-format stream-json" in cmd
    from ghdag.llm.engines import _engine_stdin

    assert _engine_stdin(spec, "P", "S") == wrap_prompt("P\n\nS")

    resume_cmd = render_exec_command(
        spec, order_path="o.md", model="m", resume_session_id="abc"
    )
    left, _, right = resume_cmd.partition(" | ")
    assert "--resume" not in left
    assert "--resume 'abc'" in right

    base = render_exec_command(spec, order_path="o.md", model="m")
    once = inject_resume(spec, base, "S1")
    assert once.count("--resume") == 1
    assert inject_resume(spec, once, "S2") == once


def test_probe_engine_uses_adapter_usage_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registered probe engine resolves its adapter usage hooks."""
    _install_probe_adapter(monkeypatch)
    _install_ndjson_permission_builder(monkeypatch)
    adapter_ref = f"{_PROBE_ADAPTER_MODULE}:ProbeAdapter"
    register_engine(
        _ndjson_spec(
            adapter_ref=adapter_ref,
            name=_SAMPLE_PROBE,
            prelaunch_quota_probe=True,
        )
    )
    try:
        result = probe_quota_windows(_SAMPLE_PROBE)
        assert result.windows[0].used_percent == 99.0
    finally:
        _unregister_engine(_SAMPLE_PROBE)


def test_project_config_engine_modules_load_without_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9584 AC10."""
    import sys

    import yaml

    from ghdag.llm import registry

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHDAG_ENGINE_MODULES", raising=False)
    module_name = "register_project_engine"
    (tmp_path / f"{module_name}.py").write_text(
        "\n".join(
            [
                "from ghdag.core.engine_spec import EngineSpec, InputMode, PromptFlag",
                "from ghdag.llm.registry import register_engine",
                "register_engine(EngineSpec(",
                '    name="project-only-engine",',
                '    cli="proj-cli",',
                "    input_mode=InputMode.STDIN,",
                "    prompt_flag=PromptFlag.FLAG_ONLY,",
                '    prompt_flag_token="-p",',
                '    model_flag="--model",',
                '    default_model="m",',
                "))",
            ]
        ),
        encoding="utf-8",
    )
    project_dir = tmp_path / ".ghdag"
    project_dir.mkdir()
    (project_dir / "config.yml").write_text(
        yaml.safe_dump({"engine_modules": [module_name]}),
        encoding="utf-8",
    )
    registry._LOAD_COMPLETE = False
    registry._LOADED_MODULES.clear()
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    try:
        from ghdag.llm.registry import load_engine_modules

        load_engine_modules()
        assert "project-only-engine" in ENGINE_SPECS
    finally:
        _unregister_engine("project-only-engine")
        registry._LOAD_COMPLETE = False
        registry._LOADED_MODULES.clear()
        sys.modules.pop(module_name, None)


def test_workflow_agy_engine_is_unknown(tmp_path: Path) -> None:
    """A removed built-in engine is rejected by workflow validation."""
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(_workflow_dir(tmp_path, engine="agy"))
    assert exc_info.value.code == "STEP_ENGINE_UNKNOWN"


def test_registered_plain_engine_renders_exec_command(
    plain_stdin_engine: None,
) -> None:
    """Refs #9420 AC3 — registered plain STDIN engine renders exec command."""
    spec = ENGINE_SPECS[_PLAIN_STDIN]
    cmd = render_exec_command(
        spec,
        order_path="queue/order.md",
        model=_PLAIN_MODEL,
    )
    assert (
        cmd
        == "sample-plain-cli -p --model 'sample-model' --approval-mode yolo < queue/order.md"
    )


class TestRegisteredPlainStdinCapabilities:
    """Permission checks for a registered plain STDIN engine (formerly built-in gemini)."""

    @pytest.mark.parametrize(
        ("permission", "match"),
        [
            (TEXT_ONLY, "disallowed_tools"),
            (DANGEROUS_FULL_ACCESS, "permission_mode"),
            (Permission(stream=True), "stream"),
        ],
    )
    @patch("ghdag.llm.engines.subprocess.run")
    def test_unsupported_permission_raises(
        self,
        mock_run: MagicMock,
        plain_stdin_engine: None,
        permission: Permission,
        match: str,
    ) -> None:
        with pytest.raises(NotImplementedError, match=match):
            call("hello", permission=permission, route=[(_PLAIN_STDIN, None)])
        mock_run.assert_not_called()


class TestRegisteredPlainStdinUnverifiedWarning:
    @patch("ghdag.llm.engines.subprocess.run")
    def test_call_emits_single_unverified_warning(
        self,
        mock_run: MagicMock,
        plain_stdin_engine: None,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from ghdag.core import engine_spec as engine_spec_mod

        _install_sample_adapter(monkeypatch)
        adapter_ref = f"{_ADAPTER_MODULE}:SampleAdapter"
        spec = dataclasses.replace(
            _plain_stdin_spec(),
            output_adapter=adapter_ref,
        )
        _unregister_engine(_PLAIN_STDIN)
        register_engine(spec)
        try:
            monkeypatch.setattr(engine_spec_mod, "_WARNED_ENGINES", set())
            mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
            with caplog.at_level(logging.WARNING, logger="ghdag.core.engine_spec"):
                call("hello", permission=Permission(), route=[(_PLAIN_STDIN, None)])
                call("hello", permission=Permission(), route=[(_PLAIN_STDIN, None)])
            warnings = [
                r
                for r in caplog.records
                if r.levelno == logging.WARNING and _PLAIN_STDIN in r.message
            ]
            assert len(warnings) == 1
        finally:
            _unregister_engine(_PLAIN_STDIN)
