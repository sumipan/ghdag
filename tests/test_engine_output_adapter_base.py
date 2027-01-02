"""EngineOutputAdapterBase, overrides_adapter_default, and inherited-default equivalence."""

from __future__ import annotations

import dataclasses
import subprocess

import pytest

import ghdag.llm as llm
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.ports.output import EngineOutputAdapter
from ghdag.dag.task_launcher import _command_supports_streaming, _engine_emits_stream_events
from ghdag.llm import EngineOutputAdapterBase
from ghdag.llm import engines, quota_probe
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.base import overrides_adapter_default
from ghdag.llm.adapters.claude_json import ClaudeJsonAdapter
from ghdag.llm.adapters.codex import CodexAdapter
from ghdag.llm.adapters.codex_jsonl import CodexJsonlAdapter
from ghdag.llm.adapters.cursor_stream import CursorStreamAdapter

METHODS = (
    "extract_result_text",
    "extract_token_usage",
    "extract_quota_windows",
    "extract_session_id",
    "extract_error",
    "classify_failure",
    "command_streams",
    "extract_result_event_count",
    "reconstruct_stream_text",
    "usage_probe_argv",
    "quota_windows_from_usage",
    "extract_final_text",
)
PROBE_SPEC = next(s for s in ENGINE_SPECS.values() if s.quota_probe_model is not None)
_TWELVE = '''
class {name}:
    def extract_result_text(self, stdout, stderr):
        return stdout
    def extract_token_usage(self, stdout, stderr):
        return None
    def extract_quota_windows(self, stdout, stderr):
        return {windows}
    def extract_session_id(self, stdout, stderr):
        return None
    def extract_error(self, stdout, stderr):
        return None
    def classify_failure(self, returncode, stdout, stderr):
        return None
    def command_streams(self, command):
        return False
    def extract_result_event_count(self, stdout, stderr):
        return None
    def reconstruct_stream_text(self, stdout):
        return None
    def usage_probe_argv(self):
        return None
    def quota_windows_from_usage(self, stdout, model):
        return ()
    def extract_final_text(self, stdout, stderr):
        return None
'''


def test_base_is_public_and_complete():
    assert "EngineOutputAdapterBase" in llm.__all__
    for name in METHODS:
        doc = getattr(EngineOutputAdapterBase, name).__doc__
        assert doc and doc.strip(), name
    assert isinstance(EngineOutputAdapterBase(), EngineOutputAdapter)


def test_overrides_adapter_default():
    class Overrides(EngineOutputAdapterBase):
        def command_streams(self, command):
            return True

    class Complete:
        def command_streams(self, command):
            return False

    assert overrides_adapter_default(EngineOutputAdapterBase(), "command_streams") is False
    assert overrides_adapter_default(Overrides(), "command_streams") is True
    assert overrides_adapter_default(Overrides(), "usage_probe_argv") is False
    assert overrides_adapter_default(Complete(), "command_streams") is True
    assert overrides_adapter_default(Complete(), "usage_probe_argv") is True


@pytest.mark.parametrize(
    "cls", [ClaudeJsonAdapter, CodexAdapter, CodexJsonlAdapter, CursorStreamAdapter]
)
def test_builtin_adapters_inherit_base(cls):
    assert issubclass(cls, EngineOutputAdapterBase)


def _register(tmp_path, monkeypatch, name, source, cls):
    (tmp_path / f"{name}_mod.py").write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    spec = dataclasses.replace(
        PROBE_SPEC, name=name, output_adapter=f"{name}_mod:{cls}"
    )
    monkeypatch.setitem(ENGINE_SPECS, name, spec)
    monkeypatch.setattr(quota_probe, "validate_engine_model", lambda engine, model: model)
    return name


def _inherit_src():
    return (
        "from ghdag.llm import EngineOutputAdapterBase\n"
        "class A(EngineOutputAdapterBase):\n"
        "    def extract_quota_windows(self, stdout, stderr):\n"
        "        return ()\n"
    )


def _plain_src():
    return _TWELVE.format(name="A", windows="()")


@pytest.mark.parametrize("source", [_inherit_src, _plain_src], ids=["inherits", "plain"])
def test_inherited_default_equals_missing_method(tmp_path, monkeypatch, source):
    name = _register(tmp_path, monkeypatch, "zz-" + source.__name__.strip("_"), source(), "A")
    # A complete adapter that does not inherit the base implements
    # command_streams itself, so it counts as streaming-capable.
    assert _engine_emits_stream_events(name) is (source is _plain_src)
    assert _command_supports_streaming(name, "cmd") is False

    captured = {}

    def fake_run(argv, **kw):
        captured["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="out", stderr="")

    monkeypatch.setattr(quota_probe.subprocess, "run", fake_run)
    result = quota_probe.probe_quota_windows(name)
    expected = quota_probe.build_llm_cmd(
        name,
        result.model,
        quota_probe.PROBE_PROMPT,
        permission=quota_probe.Permission(
            stream=True, disallowed_tools=quota_probe.TEXT_ONLY.disallowed_tools
        ),
        isolation=True,
    ) + ["--tools", "", "--no-session-persistence", "--strict-mcp-config"]
    assert captured["argv"] == expected
    assert result.windows == get_output_adapter(name).extract_quota_windows(b"out", b"")

    stream = '{"type":"result","result":"final text"}\n'
    run = engines._SubprocessRun(stdout=stream, stderr="", returncode=0, latency_ms=1.0)
    permission = quota_probe.Permission(stream=True)
    monkeypatch.setitem(ENGINE_SPECS, name, dataclasses.replace(ENGINE_SPECS[name], stream_format="stream-json"))
    engines._normalize_subprocess_output(run, engine=name, permission=permission)
    assert run.stdout == engines.extract_stream_result(stream)

    run2 = engines._SubprocessRun(stdout=stream, stderr="", returncode=0, latency_ms=1.0)
    done = engines._complete_result(run2, engine=name, model="m", permission=permission)
    assert done.result_event_count is None


def test_override_of_command_streams_is_seen(tmp_path, monkeypatch):
    src = (
        "from ghdag.llm import EngineOutputAdapterBase\n"
        "class A(EngineOutputAdapterBase):\n"
        "    def command_streams(self, command):\n"
        "        return True\n"
    )
    name = _register(tmp_path, monkeypatch, "zz-streams", src, "A")
    assert _engine_emits_stream_events(name) is True
    assert _command_supports_streaming(name, "cmd") is True
