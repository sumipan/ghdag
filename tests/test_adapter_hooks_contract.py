"""Protocol/base parity and the completeness checks for adapters and hooks."""

from __future__ import annotations

import inspect
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from ghdag.cli.commands.run import _HookChain, _RunRecorder
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import ConfigError
from ghdag.core.ports.contract import protocol_methods, require_methods
from ghdag.core.ports.dag_hooks import DagHooks
from ghdag.core.ports.output import EngineOutputAdapter
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.engine import DagConfig, DagEngine
from ghdag.dag.hooks import HOOKS_INCOMPLETE_HINT, DefaultHooks
from ghdag.llm.adapters import resolve_output_adapter_class
from ghdag.llm.adapters.base import EngineOutputAdapterBase
from ghdag.llm.adapters.claude_json import ClaudeJsonAdapter
from ghdag.llm.adapters.codex import CodexAdapter
from ghdag.llm.adapters.codex_jsonl import CodexJsonlAdapter
from ghdag.llm.adapters.cursor_stream import CursorStreamAdapter


def _public(cls: type) -> set[str]:
    return {n for n, v in inspect.getmembers(cls, inspect.isfunction) if not n.startswith("_")}


def test_adapter_protocol_matches_base():
    names = protocol_methods(EngineOutputAdapter)
    assert len(names) == 12 and "extract_final_text" in names
    assert set(names) == _public(EngineOutputAdapterBase)


def test_hooks_protocol_matches_default_hooks():
    names = protocol_methods(DagHooks)
    assert len(names) == 13 and {"on_task_records", "set_engine"} <= set(names)
    assert set(names) == _public(DefaultHooks)


class _Incomplete:
    def on_task_start(self, uuid, task):
        pass

    def on_task_record(self, uuid, task, node, records):
        pass


def _config(tmp_path: Path) -> DagConfig:
    return DagConfig(exec_jsonl_path=tmp_path / "exec.jsonl")


def test_dag_engine_refuses_incomplete_hooks(tmp_path):
    with pytest.raises(ConfigError) as ei:
        DagEngine(_config(tmp_path), _Incomplete())
    err = ei.value
    assert err.code == "HOOKS_INCOMPLETE" and err.exit_code == 3
    assert "_Incomplete" in err.message and "set_engine" in err.message
    assert "did you mean on_task_record for on_task_records?" in err.message
    assert "AuditHooks" in err.hint and "DefaultHooks" in err.hint


def test_hook_chain_refuses_incomplete_member():
    with pytest.raises(ConfigError) as ei:
        _HookChain([_Incomplete(), DefaultHooks()])
    assert ei.value.code == "HOOKS_INCOMPLETE"


def test_complete_objects_pass(tmp_path):
    class OnlyStart(DefaultHooks):
        def on_task_start(self, uuid, task):
            pass

    for cls in (ClaudeJsonAdapter, CodexAdapter, CodexJsonlAdapter, CursorStreamAdapter):
        require_methods(cls, EngineOutputAdapter, kind="k", code="X", hint="h")
    for spec in ENGINE_SPECS.values():
        if spec.output_adapter is not None:
            require_methods(
                resolve_output_adapter_class(spec.output_adapter),
                EngineOutputAdapter, kind="k", code="X", hint="h",
            )
    recorder = _RunRecorder(tmp_path / "a.jsonl", tmp_path / "m.jsonl", tz_name=None)
    for hooks in (
        DefaultHooks(),
        AuditHooks(audit_path=tmp_path / "audit.jsonl"),
        recorder,
        OnlyStart(),
    ):
        require_methods(hooks, DagHooks, kind="k", code="X", hint=HOOKS_INCOMPLETE_HINT)


def test_non_callable_attribute_counts_as_missing():
    class A(EngineOutputAdapterBase):
        usage_probe_argv = None

    with pytest.raises(ConfigError, match="usage_probe_argv"):
        require_methods(A, EngineOutputAdapter, kind="k", code="X", hint="h")


def _run_fresh(tmp_path: Path, files: dict[str, str], code: str):
    for name, body in files.items():
        (tmp_path / name).write_text(textwrap.dedent(body))
    (tmp_path / ".ghdag").mkdir(exist_ok=True)
    (tmp_path / ".ghdag" / "config.yml").write_text("engine_modules:\n  - zz_engine_mod\n")
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "PYTHONPATH": str(tmp_path) + ":" + ":".join(sys.path)},
    )


_ENGINE_MOD = """
    import dataclasses
    from ghdag.core.engine_spec import ENGINE_SPECS
    from ghdag.llm.registry import register_engine
    base = next(iter(ENGINE_SPECS.values()))
    register_engine(dataclasses.replace(
        base, name="zz-fresh", default_model="m", output_adapter="zz_adapter_mod:A"))
"""


def test_engine_modules_incomplete_adapter_is_spec_invalid(tmp_path):
    proc = _run_fresh(
        tmp_path,
        {"zz_engine_mod.py": _ENGINE_MOD, "zz_adapter_mod.py": "class A:\n    pass\n"},
        "from ghdag.core.exceptions import ConfigError\n"
        "try:\n    import ghdag.llm\nexcept ConfigError as e:\n    print(e.code, e.message)\n",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("ENGINE_SPEC_INVALID ")
    assert "zz_adapter_mod.A" in proc.stdout and "usage_probe_argv" in proc.stdout


def test_engine_modules_adapter_may_import_from_ghdag_llm(tmp_path):
    proc = _run_fresh(
        tmp_path,
        {
            "zz_engine_mod.py": _ENGINE_MOD,
            "zz_adapter_mod.py": (
                "from ghdag.llm import EngineOutputAdapterBase\n"
                "class A(EngineOutputAdapterBase):\n    pass\n"
            ),
        },
        "import ghdag.llm as l; assert 'zz-fresh' in l.ENGINE_SPECS",
    )
    assert proc.returncode == 0, proc.stderr
