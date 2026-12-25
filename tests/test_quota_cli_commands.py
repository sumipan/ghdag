"""``ghdag quota`` subcommands driven through ``ghdag.cli.main.main``.

Real package parts run on files under ``tmp_path``. Only the engine CLI binary
is faked (a ``sh`` script alone on ``PATH``) for the probe tests.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ghdag.cli.main import main
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.quota import QuotaGate

FIXTURES = Path(__file__).parent / "fixtures" / "cli_output"
STDOUT_MARK = "--- stdout ---"
STDERR_MARK = "--- stderr ---"

ENGINE = next(iter(ENGINE_SPECS))
OTHER = next(n for n in ENGINE_SPECS if n != ENGINE)
UNSUPPORTED = next(n for n, s in ENGINE_SPECS.items() if s.quota_probe_model is None)
PROBE_SPEC = next(
    s for s in ENGINE_SPECS.values()
    if s.quota_probe_model is not None and (FIXTURES / s.name / "success.txt").is_file()
)
T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)
RESUME = T0 + timedelta(hours=5)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    return tmp_path


def state_file(tmp: Path) -> Path:
    return tmp / "state" / "quota-gate.json"


def gate(tmp: Path) -> QuotaGate:
    return QuotaGate(state_file(tmp))


def run(tmp: Path, capsys, *argv: str):
    """Run ``ghdag quota ...``; return (exit code, stdout, stderr)."""
    argv = list(argv)
    argv += ["--state-dir", str(tmp / "state")]
    if argv[0] == "status" and "--exec-jsonl" not in argv:
        argv += ["--exec-jsonl", str(tmp / "exec.jsonl"), "--done-dir", str(tmp / "done")]
    code = 0
    try:
        main(["quota", *argv])
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def status(tmp: Path, capsys) -> dict:
    code, out, err = run(tmp, capsys, "status")
    assert code == 0, err
    return json.loads(out)


def eng(tmp: Path, capsys, name: str = ENGINE) -> dict:
    default = {"status": "available", "quota_status": "available", "draining": False}
    return status(tmp, capsys)["engines"].get(name, default)


def report(tmp, capsys, name=ENGINE, st="paused", at=T0, *extra):
    return run(tmp, capsys, "report", name, "--status", st, "--observed-at", at.isoformat(), *extra)


def write_fake_cli(tmp: Path, spec, body: str) -> None:
    path = tmp / "bin" / spec.cli
    path.write_text("#!/bin/sh\n/bin/cat > /dev/null\n" + body + "\n")
    path.chmod(0o755)


def fixture_stdout(spec) -> str:
    text = (FIXTURES / spec.name / "success.txt").read_text()
    return text.split(STDOUT_MARK + "\n", 1)[1].split("\n" + STDERR_MARK, 1)[0] + "\n"


# 1. status payload ---------------------------------------------------------

def test_status_payload_for_paused_and_default_engines(env, capsys):
    code, out, err = report(env, capsys, ENGINE, "paused", T0, "--resume-at", RESUME.isoformat())
    assert code == 0, err
    assert json.loads(out)["applied"] is True
    payload = status(env, capsys)
    entry = payload["engines"][ENGINE]
    assert entry["status"] == "paused"
    assert datetime.fromisoformat(entry["resume_at"]) == RESUME
    assert entry["queued"] == 0
    assert payload["unresolved"] == 0
    assert OTHER not in payload["engines"]


def test_status_defaults_for_engine_without_quota_state(env, capsys):
    gate(env).modify(lambda s: s.update(limits={ENGINE: 2}))
    entry = eng(env, capsys)
    assert entry["status"] == "available"
    assert entry["quota_status"] == "available"
    assert entry["observed_at"] is None and entry["resume_at"] is None
    assert entry["draining"] is False and entry["permanent_pause"] is False
    assert entry["queued"] == 0 and entry["running"] == 0 and entry["idle"] is True
    assert entry["limit"] == 2 and entry["usage"] is None


def test_status_without_state_file_is_empty(env, capsys):
    assert status(env, capsys)["engines"] == {}
    assert not state_file(env).exists()


# 2. state changes visible in the next status -------------------------------

def test_report_paused_then_available(env, capsys):
    report(env, capsys, ENGINE, "paused", T0)
    assert state_file(env).exists()
    assert eng(env, capsys)["status"] == "paused"
    code, out, _ = report(env, capsys, ENGINE, "available", T0 + timedelta(minutes=1))
    assert code == 0 and json.loads(out)["status"] == "available"
    assert eng(env, capsys)["status"] == "available"


def test_clear_removes_pause(env, capsys):
    report(env, capsys, ENGINE, "paused", T0)
    code, out, _ = run(env, capsys, "clear", ENGINE, "--observed-at", (T0 + timedelta(minutes=1)).isoformat())
    assert code == 0
    assert json.loads(out)["applied"] is True
    assert eng(env, capsys)["status"] == "available"


def test_drain_then_resume(env, capsys):
    code, out, err = run(env, capsys, "drain", ENGINE, "--reason", "maintenance")
    assert code == 0, err
    drained = json.loads(out)
    assert drained["draining"] is True and drained["quota_status"] == "paused"
    assert state_file(env).exists()
    entry = eng(env, capsys)
    assert entry["draining"] is True and entry["quota_status"] == "paused"
    code, out, _ = run(env, capsys, "resume", ENGINE)
    assert code == 0 and json.loads(out)["draining"] is False
    entry = eng(env, capsys)
    assert entry["draining"] is False and entry["status"] == "available"


# 3. resume on a non-draining engine ----------------------------------------

def test_resume_without_state_file_creates_nothing(env, capsys):
    code, out, _ = run(env, capsys, "resume", ENGINE)
    payload = json.loads(out)
    assert code == 0
    assert payload["draining"] is False
    assert not payload["released"]
    assert not state_file(env).exists()


def test_resume_on_unrelated_engine_leaves_state_bytes(env, capsys):
    report(env, capsys, ENGINE, "paused", T0)
    before = state_file(env).read_bytes()
    code, out, _ = run(env, capsys, "resume", OTHER)
    payload = json.loads(out)
    assert code == 0 and payload["draining"] is False and not payload["released"]
    assert state_file(env).read_bytes() == before


# 4/5. probe ------------------------------------------------------------------

def test_probe_unsupported_engine(env, capsys):
    code, out, err = run(env, capsys, "probe", UNSUPPORTED)
    assert code != 0
    assert "error[QUOTA_PROBE_UNSUPPORTED_ENGINE]" in err
    assert not state_file(env).exists()


def test_probe_records_usage_from_fake_cli(env, capsys):
    out_file = env / "probe.out"
    out_file.write_text(fixture_stdout(PROBE_SPEC))
    write_fake_cli(env, PROBE_SPEC, f"/bin/cat '{out_file}'")
    code, out, err = run(env, capsys, "probe", PROBE_SPEC.name)
    assert code == 0, err
    payload = json.loads(out)
    assert payload["recorded"] is True
    assert payload["usage"]["windows"]
    assert eng(env, capsys, PROBE_SPEC.name)["usage"] == payload["usage"]


def test_probe_failure_records_nothing(env, capsys):
    write_fake_cli(env, PROBE_SPEC, "echo 'first' >&2\necho 'rate limited' >&2\necho >&2\nexit 1")
    code, out, err = run(env, capsys, "probe", PROBE_SPEC.name)
    assert code == 1
    payload = json.loads(out)
    assert payload["recorded"] is False and payload["usage"] is None
    assert err.strip().splitlines()[-1] == "rate limited"
    assert not state_file(env).exists()


# 6. date-time input errors ---------------------------------------------------

BAD_DATES = ["not-a-date", "2026-01-01T00:00:00"]


@pytest.mark.parametrize("bad", BAD_DATES)
@pytest.mark.parametrize("which", ["report-observed", "report-resume", "clear-observed"])
def test_invalid_datetime_inputs(env, capsys, which, bad):
    good = T0.isoformat()
    if which == "report-observed":
        argv = ["report", ENGINE, "--status", "paused", "--observed-at", bad]
    elif which == "report-resume":
        argv = ["report", ENGINE, "--status", "paused", "--observed-at", good, "--resume-at", bad]
    else:
        argv = ["clear", ENGINE, "--observed-at", bad]
    code, _, err = run(env, capsys, *argv)
    assert code != 0
    assert "error[QUOTA_INVALID_INPUT]" in err
    assert "hint:" in err
    assert not state_file(env).exists()


# 7. corrupt state file -------------------------------------------------------

@pytest.mark.parametrize("content", ["{not json", json.dumps({"schema_version": 999})])
@pytest.mark.parametrize("cmd", ["status", "report", "clear", "drain", "resume"])
def test_corrupt_state_file(env, capsys, cmd, content):
    state_file(env).parent.mkdir(parents=True)
    state_file(env).write_text(content)
    extra = {
        "report": ["--status", "paused", "--observed-at", T0.isoformat()],
        "clear": ["--observed-at", T0.isoformat()],
    }.get(cmd, [])
    argv = [cmd] + ([ENGINE] if cmd != "status" else []) + extra
    code, _, err = run(env, capsys, *argv)
    assert code != 0
    assert "QUOTA_INVALID_INPUT" in err
    hint = [ln for ln in err.splitlines() if ln.strip().startswith("hint:")]
    assert hint and str(state_file(env)) in hint[0]
    assert state_file(env).read_text() == content


# 8. queued count -------------------------------------------------------------

def _task(uuid: str, command: str, engine: str | None = None) -> str:
    rec = {"uuid": uuid, "command": command}
    if engine:
        rec["engine"] = engine
    return json.dumps(rec)


def test_queued_counts_skip_done_and_running(env, capsys):
    from ghdag.io.done import mark_done

    cli = ENGINE_SPECS[ENGINE].cli
    lines = [
        _task("q1", "echo a", ENGINE),
        _task("q2", f"{cli} -p hi"),
        _task("done1", "echo b", ENGINE),
        _task("run1", "echo c", ENGINE),
        _task("other1", "echo d", OTHER),
        _task("nowhere", "echo unknown"),
    ]
    (env / "exec.jsonl").write_text("\n".join(lines) + "\n")
    mark_done(env / "done", "done1", 0)
    assert gate(env).begin_run(task_uuid="run1", engine=ENGINE).allowed
    payload = status(env, capsys)
    assert payload["engines"][ENGINE]["queued"] == 2
    assert payload["engines"][ENGINE]["running"] == 1
    assert payload["engines"][ENGINE]["idle"] is False
    assert payload["engines"][OTHER]["queued"] == 1
    assert payload["unresolved"] == 1


def test_queued_is_zero_without_exec_jsonl(env, capsys):
    gate(env).report(engine=ENGINE, status="paused", observed_at=T0)
    assert not (env / "exec.jsonl").exists()
    payload = status(env, capsys)
    assert payload["engines"][ENGINE]["queued"] == 0
    assert payload["unresolved"] == 0


def test_status_default_done_dir_is_next_to_exec_jsonl(env, capsys):
    from ghdag.io.done import mark_done

    (env / "run").mkdir()
    (env / "run" / "exec.jsonl").write_text(_task("t1", "echo", ENGINE) + "\n")
    code, out, _ = run(env, capsys, "status", "--exec-jsonl", str(env / "run" / "exec.jsonl"))
    assert code == 0 and json.loads(out)["engines"][ENGINE]["queued"] == 1
    mark_done(env / "run" / "done", "t1", 0)
    code, out, _ = run(env, capsys, "status", "--exec-jsonl", str(env / "run" / "exec.jsonl"))
    assert json.loads(out)["engines"].get(ENGINE, {}).get("queued", 0) == 0


# 9. gate branches through the public API -------------------------------------

def test_manual_available_override_hides_earlier_failure_pause(env, capsys):
    g = gate(env)
    now = datetime.now(timezone.utc)
    g.report(engine=ENGINE, status="paused", observed_at=now - timedelta(minutes=3), resume_at=now + timedelta(hours=1))
    g.report(engine=ENGINE, status="available", observed_at=now - timedelta(minutes=2), kind="manual",
             resume_at=now + timedelta(hours=1))
    assert eng(env, capsys)["status"] == "available"
    later = g.report(engine=ENGINE, status="paused", observed_at=now - timedelta(minutes=1),
                     resume_at=now + timedelta(hours=1))
    assert later.applied is True
    assert eng(env, capsys)["status"] == "paused"


def test_failure_pause_does_not_apply_under_newer_manual_override(env, capsys):
    g = gate(env)
    now = datetime.now(timezone.utc)
    g.report(engine=ENGINE, status="available", observed_at=now - timedelta(minutes=1), kind="manual",
             resume_at=now + timedelta(hours=1))
    result = g.report(engine=ENGINE, status="paused", observed_at=now - timedelta(minutes=2),
                      resume_at=now + timedelta(hours=1))
    assert result.applied is False
    assert eng(env, capsys)["status"] == "available"


def test_drain_kind_report_adds_and_removes_drain(env, capsys):
    g = gate(env)
    g.report(engine=ENGINE, status="paused", observed_at=T0, kind="drain")
    entry = eng(env, capsys)
    assert entry["draining"] is True and entry["status"] == "paused"
    g.report(engine=ENGINE, status="available", observed_at=T0 + timedelta(minutes=1), kind="drain")
    entry = eng(env, capsys)
    assert entry["draining"] is False and entry["status"] == "available"


def test_clear_ttl_sets_manual_override(env, capsys):
    g = gate(env)
    now = datetime.now(timezone.utc)
    g.report(engine=ENGINE, status="paused", observed_at=now - timedelta(minutes=2), resume_at=now + timedelta(hours=1))
    g.clear(engine=ENGINE, observed_at=now - timedelta(minutes=1), ttl_seconds=3600)
    assert eng(env, capsys)["status"] == "available"
    with pytest.raises(Exception, match="cannot be specified together"):
        g.clear(engine=ENGINE, observed_at=now, kind="manual", ttl_seconds=1)
    with pytest.raises(Exception, match=">= 0"):
        g.clear(engine=ENGINE, observed_at=now, ttl_seconds=-1)


def test_clear_kind_removes_only_that_kind(env, capsys):
    g = gate(env)
    now = datetime.now(timezone.utc)
    later = now + timedelta(hours=2)
    g.report(engine=ENGINE, status="paused", observed_at=now - timedelta(minutes=3), resume_at=later, kind="failure")
    g.report(engine=ENGINE, status="paused", observed_at=now - timedelta(minutes=3), resume_at=later, kind="manual")
    g.clear(engine=ENGINE, observed_at=now - timedelta(minutes=1), kind="failure")
    assert eng(env, capsys)["status"] == "paused"
    g.clear(engine=ENGINE, observed_at=now - timedelta(minutes=1), kind="manual")
    assert eng(env, capsys)["status"] == "available"


def test_stale_clear_and_stale_report_are_ignored(env, capsys):
    g = gate(env)
    g.report(engine=ENGINE, status="paused", observed_at=T0, resume_at=RESUME)
    for result in (
        g.clear(engine=ENGINE, observed_at=T0 - timedelta(minutes=1), kind="failure"),
        g.clear(engine=ENGINE, observed_at=T0 - timedelta(minutes=1)),
        g.report(engine=ENGINE, status="available", observed_at=T0 - timedelta(minutes=1)),
    ):
        assert result.stale_ignored is True and result.applied is False
    assert eng(env, capsys)["status"] == "paused"


def test_resume_keeps_other_pause_sources_and_double_drain_is_harmless(env, capsys):
    g = gate(env)
    g.report(engine=ENGINE, status="paused", observed_at=T0, resume_at=RESUME)
    g.drain(engine=ENGINE, reason="one")
    g.drain(engine=ENGINE, reason="two")
    entry = eng(env, capsys)
    assert entry["draining"] is True and entry["reason"] is not None
    assert g.resume(engine=ENGINE) == []
    entry = eng(env, capsys)
    assert entry["draining"] is False and entry["status"] == "paused"
    assert datetime.fromisoformat(entry["resume_at"]) == RESUME


def test_modify_auth_strike_and_observe_on_fresh_state(env, capsys):
    g = gate(env)
    assert g.increment_auth_strike(engine=ENGINE, observed_at=T0) == 1
    assert g.increment_auth_strike(engine=ENGINE, observed_at=T0) == 2
    g.reset_auth_strike(engine=ENGINE)
    assert "auth_strikes" in g.read_state() and ENGINE not in g.read_state()["auth_strikes"]
    result = g.modify(lambda s: {**s, "limits": {ENGINE: 3}})
    assert result["limits"] == {ENGINE: 3}
    assert eng(env, capsys)["limit"] == 3

    g2 = QuotaGate(env / "state2" / "quota-gate.json")
    g2.observe(engine=ENGINE, windows=(), observed_at=T0)
    assert not (env / "state2" / "quota-gate.json").exists()
    from ghdag.core.models.metrics import QuotaWindow

    g2.observe(engine=ENGINE, windows=(QuotaWindow(300, 12.5, RESUME),), observed_at=T0)
    assert g2.snapshot().usage[ENGINE].windows[0].used_percent == 12.5


def test_status_skips_malformed_usage_and_limits(env, capsys):
    good = {"window_minutes": 60, "used_percent": 10, "resets_at": RESUME.isoformat()}
    bad_windows = [
        "text",
        {**good, "window_minutes": 0},
        {**good, "used_percent": "x"},
        {**good, "resets_at": ""},
        {**good, "resets_at": "garbage"},
    ]
    usage = {
        ENGINE: {"observed_at": T0.isoformat(), "windows": [good, *bad_windows]},
        OTHER: {"observed_at": T0.isoformat(), "windows": "nope"},
        "no-time": {"windows": []},
        "not-dict": 5,
    }
    gate(env).modify(lambda s: s.update(usage=usage, limits={ENGINE: 2, OTHER: "many"}) or None)
    payload = status(env, capsys)
    assert [w["window_minutes"] for w in payload["engines"][ENGINE]["usage"]["windows"]] == [60]
    assert payload["engines"][ENGINE]["limit"] == 2
    assert payload["engines"].get(OTHER, {}).get("usage") is None
    assert payload["engines"].get(OTHER, {}).get("limit") is None
    assert "no-time" not in payload["engines"] and "not-dict" not in payload["engines"]
