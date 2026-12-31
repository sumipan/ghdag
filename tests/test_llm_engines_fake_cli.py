"""``ghdag.llm.call`` against fake ``sh`` engine CLIs that are alone on ``PATH``.

Only the CLI boundary is faked: each engine binary is a small script under
``tmp_path`` and nothing in the ``ghdag`` package is patched.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ghdag.core.exceptions import ConfigError
from ghdag.core.models.metrics import FailureClass
from ghdag.llm import (
    ENGINE_SPECS,
    TEXT_ONLY,
    EngineCapabilityError,
    call,
    reconstruct_assistant_turns,
)
from ghdag.llm import engines, registry
from ghdag.llm.adapters.failure_classification import classify_common_failure
from ghdag.llm.engines import TIMEOUT_RETURNCODE
from ghdag.quota import QuotaGate

FIXTURES = Path(__file__).parent / "fixtures" / "cli_output"
STDOUT_MARK = "--- stdout ---"
STDERR_MARK = "--- stderr ---"


def _fixture_engines() -> list:
    return [s for s in ENGINE_SPECS.values() if (FIXTURES / s.name / "success.txt").is_file()]


STREAM = next(s for s in _fixture_engines() if not s.stall_guard)
STALL = next(s for s in _fixture_engines() if s.stall_guard)
NO_RESUME = next(
    s for s in ENGINE_SPECS.values()
    if "resume" in (s.unsupported_permission_attrs - s.ignored_permission_attrs)
)
ENGINES = [STREAM, STALL]


@pytest.fixture
def env(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    return tmp_path


def write_fake_cli(bin_dir: Path, name: str, script_body: str, executable: bool = True) -> Path:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n/bin/cat > /dev/null\n" + script_body + "\n")
    path.chmod(0o755 if executable else 0o644)
    return path


def fixture_stdout(spec) -> str:
    text = (FIXTURES / spec.name / "success.txt").read_text()
    out = text.split(STDOUT_MARK + "\n", 1)[1]
    return out.split("\n" + STDERR_MARK, 1)[0] + "\n"


def install_success(tmp: Path, spec, marker: str | None = None, stdout: str | None = None) -> Path:
    out = tmp / f"{spec.name}.out"
    out.write_text(fixture_stdout(spec) if stdout is None else stdout)
    body = f"/bin/cat '{out}'\n"
    if marker:
        body = f"printf ran > '{tmp / marker}'\n" + body
    return write_fake_cli(tmp / "bin", spec.cli, body)


def install_failing(tmp: Path, spec, stderr: str, marker: str | None = None) -> Path:
    body = f"printf '%s\\n' \"{stderr}\" >&2\nexit 1\n"
    if marker:
        body = f"printf ran > '{tmp / marker}'\n" + body
    return write_fake_cli(tmp / "bin", spec.cli, body)


def result_line(stdout: str) -> dict:
    lines = [json.loads(ln) for ln in stdout.splitlines() if ln.startswith("{")]
    return [d for d in lines if d.get("type") == "result"][-1]


def _strikes(gate, engine):
    return gate.read_state().get("auth_strikes", {}).get(engine, 0)


def route_of(*specs):
    return [(s.name, None) for s in specs]


def gate_of(tmp: Path) -> QuotaGate:
    return QuotaGate(tmp / "quota.json")


@pytest.mark.parametrize("spec", ENGINES, ids=lambda s: "stall" if s.stall_guard else "stream")
def test_success_returns_result_text_session_and_cwd(env, spec):
    out = env / f"{spec.name}.out"
    out.write_text(fixture_stdout(spec))
    write_fake_cli(env / "bin", spec.cli, f"pwd > '{env / 'pwd.txt'}'\n/bin/cat '{out}'")
    work = env / "work"

    result = call("hi", route=route_of(spec), cwd=work, timeout=0.9)

    assert result.ok
    final = result_line(fixture_stdout(spec))
    if spec.stall_guard:
        expected = reconstruct_assistant_turns(fixture_stdout(spec).encode("utf-8"))
    else:
        expected = final["result"]
    assert result.body == expected
    assert result.body != fixture_stdout(spec)
    assert result.session_id == final["session_id"]
    assert result.engine_used == spec.name
    assert (env / "pwd.txt").read_text().strip() == str(work)


def test_binary_not_on_path_is_exit_127(env):
    result = call("hi", route=route_of(STREAM), timeout=0.9)

    assert result.returncode == 127
    assert result.failure_class is FailureClass.ENGINE_ENVIRONMENT_ERROR
    assert "command not found" in result.stderr


def test_non_executable_binary_is_exit_126(env):
    write_fake_cli(env / "bin", STREAM.cli, "exit 0", executable=False)

    result = call("hi", route=route_of(STREAM), timeout=0.9)

    assert result.returncode == 126
    assert "permission denied" in result.stderr
    assert result.failure_class is FailureClass.ENGINE_ENVIRONMENT_ERROR


def test_missing_cwd_raises_instead_of_launch_failure(env):
    write_fake_cli(env / "bin", STREAM.cli, "exit 0")

    with pytest.raises(FileNotFoundError):
        call("hi", route=route_of(STREAM), cwd=env / "nope", timeout=0.9)


@pytest.mark.parametrize("spec", ENGINES, ids=lambda s: "stall" if s.stall_guard else "stream")
def test_timeout_keeps_partial_output(env, spec):
    write_fake_cli(env / "bin", spec.cli, "printf 'partial-marker\\n'\nexec /bin/sleep 5")

    result = call("hi", route=route_of(spec), timeout=0.5)

    assert result.timed_out
    assert result.returncode == TIMEOUT_RETURNCODE
    assert "partial-marker" in result.stdout
    assert any(ln.startswith("TIMEOUT:") for ln in result.stderr.splitlines())


def test_environment_error_falls_back_to_next_route_entry(env):
    install_success(env, STALL)

    result = call("hi", route=route_of(STREAM, STALL), timeout=0.9)

    assert result.ok
    assert result.engine_used == STALL.name
    assert result.attempts == 2


MODEL_GONE = {
    "claude": "There's an issue with the selected model (x). It may not exist or you may not have access to it.",
    "cursor": "Cannot use this model: x. Available models: auto",
    "codex": '{\\"code\\":\\"model_not_found\\"}',
}


def _gone(spec) -> str:
    return MODEL_GONE[spec.name]


def _skipped_lines(stderr: str) -> list[str]:
    return [ln for ln in stderr.splitlines() if ln.startswith("ROUTE_ENTRY_SKIPPED:")]


def test_model_not_available_falls_back_with_warning(env, caplog):
    install_failing(env, STREAM, _gone(STREAM))
    install_success(env, STALL)

    with caplog.at_level("WARNING", logger="ghdag.llm.engines"):
        result = call("hi", route=route_of(STREAM, STALL), timeout=0.9)

    assert result.ok
    assert result.engine_used == STALL.name
    assert result.attempts == 2
    lines = _skipped_lines(result.stderr)
    assert len(lines) == 1
    assert f"engine={STREAM.name}" in lines[0]
    assert f"model={STREAM.default_model}" in lines[0]
    records = [r for r in caplog.records if r.name == "ghdag.llm.engines" and r.levelname == "WARNING"]
    assert len(records) == 1
    msg = records[0].getMessage()
    assert STREAM.name in msg and STREAM.default_model in msg
    assert "update the route or the model setting" in msg


def test_model_not_available_does_not_pause_or_strike(env):
    gate = gate_of(env)
    install_failing(env, STREAM, _gone(STREAM))
    install_success(env, STALL)
    before = _strikes(gate, STREAM.name)

    result = call("hi", route=route_of(STREAM, STALL), timeout=0.9, quota_gate=gate)

    assert result.ok
    state = gate.snapshot().engines.get(STREAM.name)
    assert state is None or state.status != "paused"
    assert _strikes(gate, STREAM.name) == before


def test_non_model_rejected_ends_the_walk(env, tmp_path, monkeypatch):
    (tmp_path / "zz_reject_adapter.py").write_text(
        "from ghdag.core.models.metrics import FailureClass\n"
        "from ghdag.llm.adapters import _PassthroughAdapter\n\n"
        "class RejectAdapter(_PassthroughAdapter):\n"
        "    def classify_failure(self, returncode, stdout, stderr):\n"
        "        return FailureClass.REJECTED if returncode != 0 else None\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    custom = dataclasses.replace(
        STREAM,
        name="zz-reject",
        cli="zz-reject-cli",
        default_model="zz-m",
        output_adapter="zz_reject_adapter:RejectAdapter",
    )
    monkeypatch.setattr(engines, "ENGINE_DEFAULTS", dict(engines.ENGINE_DEFAULTS))
    monkeypatch.setattr(engines, "_ENGINE_MODELS", engines._ENGINE_MODELS)
    monkeypatch.setattr(registry, "_LOAD_COMPLETE", False)
    monkeypatch.setattr(registry, "_LOADING", False)
    monkeypatch.setattr(registry, "_LOADED_MODULES", set(registry._LOADED_MODULES))
    monkeypatch.delitem(ENGINE_SPECS, custom.name, raising=False)
    registry.register_engine(custom)
    monkeypatch.delitem(ENGINE_SPECS, custom.name)
    monkeypatch.setitem(ENGINE_SPECS, custom.name, custom)
    install_failing(env, custom, "boom")
    install_success(env, STALL, marker="second.ran")

    result = call("hi", route=[(custom.name, None), (STALL.name, None)], timeout=0.9)

    assert result.failure_class is FailureClass.REJECTED
    assert result.engine_used == custom.name
    assert result.attempts == 1
    assert not (env / "second.ran").exists()
    assert "ROUTE_ENTRY_SKIPPED:" not in result.stderr


def test_every_entry_refused_returns_last_rejected(env):
    install_failing(env, STREAM, _gone(STREAM))
    install_failing(env, STALL, _gone(STALL))

    result = call("hi", route=route_of(STREAM, STALL), timeout=0.9)

    assert not result.ok
    assert result.failure_class is FailureClass.REJECTED
    assert result.engine_used == STALL.name
    assert result.attempts == 2
    lines = _skipped_lines(result.stderr)
    assert len(lines) == 2
    assert f"engine={STREAM.name} model={STREAM.default_model}" in lines[0]
    assert f"engine={STALL.name} model={STALL.default_model}" in lines[1]
    assert MODEL_GONE[STALL.name] in "\n".join(result.stderr.splitlines()[2:])


def test_skipped_line_is_not_classified_as_a_failure():
    line = engines._refused_entry_line("claude", "m")
    assert classify_common_failure("claude", b"", line.encode(), returncode=1) is None


def test_unclassified_failure_does_not_fall_back(env):
    install_failing(env, STREAM, "boom")
    install_success(env, STALL, marker="second.ran")

    result = call("hi", route=route_of(STREAM, STALL), timeout=0.9)

    assert not result.ok
    assert result.engine_used == STREAM.name
    assert result.attempts == 1
    assert not (env / "second.ran").exists()


def test_quota_failure_pauses_engine_and_later_calls_skip_it(env):
    gate = gate_of(env)
    install_failing(env, STREAM, "You've hit your session limit", marker="first.ran")
    install_success(env, STALL)

    first = call("hi", route=route_of(STREAM), timeout=0.9, quota_gate=gate)

    assert first.failure_class is FailureClass.QUOTA_EXHAUSTED
    assert first.quota_reported
    assert gate.snapshot().engines[STREAM.name].status == "paused"

    (env / "first.ran").unlink()
    second = call("hi", route=route_of(STREAM, STALL), timeout=0.9, quota_gate=gate)

    assert second.ok
    assert second.engine_used == STALL.name
    assert not (env / "first.ran").exists()


def test_auth_failure_pauses_only_on_second_strike(env):
    gate = gate_of(env)
    install_failing(env, STREAM, "authentication_error")

    first = call("hi", route=route_of(STREAM), timeout=0.9, quota_gate=gate)

    assert first.failure_class is FailureClass.AUTH
    assert not first.quota_reported
    assert _strikes(gate, STREAM.name) == 1
    assert STREAM.name not in gate.snapshot().engines or (
        gate.snapshot().engines[STREAM.name].status != "paused"
    )

    second = call("hi", route=route_of(STREAM), timeout=0.9, quota_gate=gate)

    assert second.quota_reported
    assert gate.snapshot().engines[STREAM.name].status == "paused"


def test_success_records_usage_windows_and_resets_auth_strikes(env):
    gate = gate_of(env)
    gate.increment_auth_strike(engine=STREAM.name, observed_at=datetime.now(timezone.utc))
    assert _strikes(gate, STREAM.name) == 1
    install_success(env, STREAM)

    result = call("hi", route=route_of(STREAM), timeout=0.9, quota_gate=gate)

    assert result.ok
    assert gate.read_state()["usage"][STREAM.name]["windows"]
    assert _strikes(gate, STREAM.name) == 0


def test_all_candidates_paused_returns_without_running_anything(env):
    gate = gate_of(env)
    install_failing(env, STREAM, "You've hit your session limit", marker="first.ran")
    call("hi", route=route_of(STREAM), timeout=0.9, quota_gate=gate)
    (env / "first.ran").unlink()

    result = call("hi", route=route_of(STREAM), timeout=0.9, quota_gate=gate)

    assert result.attempts == 0
    assert result.failure_class is FailureClass.QUOTA_EXHAUSTED
    assert STREAM.name in result.stderr
    assert not (env / "first.ran").exists()


def test_resume_on_unsupported_engine_raises_before_launch(env):
    write_fake_cli(env / "bin", NO_RESUME.cli, f"printf ran > '{env / 'ran'}'")

    with pytest.raises(EngineCapabilityError):
        call("hi", route=[(NO_RESUME.name, "m")], resume_session_id="s1", timeout=0.9)

    assert not (env / "ran").exists()


def test_empty_route_raises_config_error(env):
    with pytest.raises(ConfigError):
        call("hi", route=[])


def _stream_with_result(text: str) -> str:
    events = [
        {"type": "system", "subtype": "init", "session_id": "sid"},
        {"type": "result", "subtype": "success", "is_error": False,
         "result": text, "session_id": "sid"},
    ]
    return "".join(json.dumps(e) + "\n" for e in events)


def test_json_output_format_extracts_json_body_and_keeps_raw_stream(env):
    payload = json.dumps({"answer": 1})
    raw = _stream_with_result(payload)
    install_success(env, STREAM, stdout=raw)
    permission = dataclasses.replace(TEXT_ONLY, output_format="json")

    result = call("hi", route=route_of(STREAM), permission=permission, timeout=0.9)

    assert result.ok
    assert json.loads(result.body) == {"answer": 1}
    assert result.raw_stdout == raw


def test_stream_mode_keeps_original_stream_and_returns_final_text(env):
    raw = _stream_with_result("final text")
    install_success(env, STREAM, stdout=raw)
    permission = dataclasses.replace(TEXT_ONLY, stream=True)

    result = call("hi", route=route_of(STREAM), permission=permission, timeout=0.9)

    assert result.ok
    assert result.raw_stdout == raw
    assert result.body == "final text"


LAUNCH_VAR = "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"


def _env_dump_cli(env, spec) -> Path:
    dump = env / f"{spec.name}.env"
    out = env / f"{spec.name}.out"
    out.write_text(fixture_stdout(spec))
    write_fake_cli(env / "bin", spec.cli, f"/usr/bin/env > '{dump}'\n/bin/cat '{out}'")
    return dump


@pytest.mark.parametrize("resume", [None, "sess-1"])
@pytest.mark.parametrize("parent", [None, "0"])
def test_claude_launch_env_applied(env, monkeypatch, resume, parent):
    claude = ENGINE_SPECS["claude"]
    if parent is None:
        monkeypatch.delenv(LAUNCH_VAR, raising=False)
    else:
        monkeypatch.setenv(LAUNCH_VAR, parent)
    dump = _env_dump_cli(env, claude)
    call("hi", route=route_of(claude), cwd=env / "work", timeout=5, resume_session_id=resume)
    assert f"{LAUNCH_VAR}=1" in dump.read_text().splitlines()


@pytest.mark.parametrize("name", ["cursor", "codex"])
def test_other_engines_do_not_get_launch_env(env, monkeypatch, name):
    monkeypatch.delenv(LAUNCH_VAR, raising=False)
    spec = ENGINE_SPECS[name]
    if not (FIXTURES / name / "success.txt").is_file():
        pytest.skip("no fixture")
    dump = _env_dump_cli(env, spec)
    result = call("hi", route=route_of(spec), cwd=env / "work", timeout=5)
    assert LAUNCH_VAR not in dump.read_text()
    assert result.result_event_count is None
