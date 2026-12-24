"""One-shot ``ghdag.workflow.trigger`` API and CLI parity."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ghdag.cli.commands.trigger import _load_workflow_for_cli
from ghdag.cli.main import main
from ghdag.core.exceptions import GhdagError
from ghdag.forge.local import LocalForge
from ghdag.workflow import TriggerResult, trigger
from ghdag.workflow.oneshot import resolve_workflow_handler

WF = """name: {name}
template_dir: templates
triggers:
  - label: "go"
    handler: h
handlers:
  h:
{extra}    steps:
      - id: s
        template: s
        engine: shell
"""


def _write(tmp_path, name="wf", extra=""):
    d = tmp_path / "workflows"
    w = d / name
    (w / "templates").mkdir(parents=True, exist_ok=True)
    (w / "templates" / "s.md").write_text("true\n")
    (w / "workflow.yml").write_text(WF.format(name=name, extra=extra), encoding="utf-8")
    return d


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    forge = LocalForge(tmp_path / "forge")
    n = forge.issue_create("t", "b")
    d = _write(tmp_path)
    return SimpleNamespace(forge=forge, n=n, dir=d, exec=tmp_path / "exec.jsonl", tmp=tmp_path)


def _call(env, **kw):
    return trigger(
        env.n, "h", workflows_dir=env.dir, exec_jsonl_path=env.exec, forge=env.forge, **kw
    )


def _lines(env):
    return len(env.exec.read_text().splitlines()) if env.exec.exists() else 0


def test_dispatch_and_repeat(env, capsys):
    r = _call(env)
    assert isinstance(r, TriggerResult)
    assert r.status == "dispatched"
    assert r.reason is None
    assert r.exec_line_count == _lines(env) > 0
    assert (r.handler, r.workflow) == ("h", "wf")
    r2 = _call(env)
    assert r2.status == "skipped"
    assert r2.reason == "already dispatched"
    assert r2.exec_line_count == 0
    assert capsys.readouterr().out == ""


def test_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    forge = LocalForge(tmp_path / "forge")
    n = forge.issue_create("t", "b")
    ex = tmp_path / "exec.jsonl"

    def run(d, handler="h", workflow=None):
        return trigger(
            n, handler, workflows_dir=d, exec_jsonl_path=ex, workflow=workflow, forge=forge
        )

    with pytest.raises(GhdagError) as e:
        run(tmp_path / "missing")
    assert e.value.code == "WORKFLOWS_DIR_NOT_FOUND"
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(GhdagError) as e:
        run(empty)
    assert e.value.code == "WORKFLOW_NONE_FOUND"
    d = _write(tmp_path)
    with pytest.raises(GhdagError) as e:
        run(d, workflow="nope")
    assert e.value.code == "WORKFLOW_NOT_FOUND"
    with pytest.raises(GhdagError) as e:
        run(d, handler="nope")
    assert e.value.code == "HANDLER_NOT_FOUND"
    _write(tmp_path, name="wf2")
    with pytest.raises(GhdagError) as e:
        run(d)
    assert e.value.code == "WORKFLOW_AMBIGUOUS"


def test_default_state_dir(env):
    (env.tmp / "jobs").mkdir()
    ex = env.tmp / "jobs" / "exec.jsonl"
    trigger(env.n, "h", workflows_dir=env.dir, exec_jsonl_path=ex, forge=env.forge)
    trigger(
        env.n, "h", workflows_dir=env.dir, exec_jsonl_path=ex, forge=env.forge, redispatch=True
    )
    assert any((env.tmp / ".pipeline-state").iterdir())


def test_context_hook_resolves_from_cwd(env):
    (env.tmp / "hook.sh").write_text("#!/bin/sh\necho '{}'\ntouch hook-ran\n")
    (env.tmp / "hook.sh").chmod(0o755)
    _write(env.tmp, extra="    context_hook: ./hook.sh\n")
    r = _call(env)
    assert r.status == "dispatched"
    assert (env.tmp / "hook-ran").exists()


def test_cli_parity(env, monkeypatch, capsys):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(env.tmp / "forge"))
    argv = [
        "trigger", str(env.n), "--handler", "h",
        "--workflows-dir", str(env.dir), "--exec-jsonl", str(env.exec),
    ]
    assert main(argv) in (0, None)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"trigger: issue #{env.n} handler=h → dispatched"
    assert out[1] == "  exec_lines: 1 step(s)"
    with pytest.raises(SystemExit) as e:
        main(argv)
    assert e.value.code == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith("→ skipped")
    assert out[1] == "  reason: already dispatched"


def test_cli_json(env, monkeypatch, capsys):
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(env.tmp / "forge"))
    argv = [
        "trigger", str(env.n), "--handler", "h", "--json",
        "--workflows-dir", str(env.dir), "--exec-jsonl", str(env.exec),
    ]
    assert main(argv) in (0, None)
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"issue", "handler", "status", "reason", "exec_lines"}


def test_load_workflow_for_cli_matches(env):
    args = SimpleNamespace(handler="h", workflow=None)
    a = _load_workflow_for_cli(args, workflows_path=env.dir)
    b = resolve_workflow_handler(env.dir, handler="h")
    assert a[1] == b[1] == "h"
    assert a[0].name == b[0].name
