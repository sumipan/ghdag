"""WorkflowDispatcher polling loop, closed-issue scan, pause, reload, hooks and redispatch.

Real LocalForge, TaskQueue and workflow files under tmp_path; no fakes.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from types import SimpleNamespace

import pytest

from ghdag.core.models.workflow import ORDER_TEMPLATE_VARIABLES, DispatchResult
from ghdag.forge.local import LocalForge
from ghdag.pipeline.llm_pipeline import build_order_builders
from ghdag.pipeline.order import TemplateOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.workflow.dispatcher import WorkflowDispatcher
from ghdag.workflow.loader import load_workflows
from ghdag.workflow.render import build_live_trampoline

WF = """name: wf
template_dir: templates
polling_interval: 0
triggers:
  - label: "p:a-ready"
    handler: h
  - label: "p:reset"
    handler: r
{extra_triggers}nonterminal_closed:
  terminal_labels: ["p:done"]
  trigger: "p:a-ready"
  action: {action}
handlers:
  h:
    on_trigger:
      issue_context: true
{hook}    steps:
      - id: s
        template: s
        engine: shell
{render}  r:
    type: reset
    steps: []
{extra_handlers}"""


def write_wf(
    tmp_path,
    *,
    action="reopen",
    hook=None,
    render=None,
    template="true\n",
    extra=False,
    raw=None,
):
    d = tmp_path / "workflows" / "wf"
    (d / "templates").mkdir(parents=True, exist_ok=True)
    (d / "templates" / "s.md").write_text(template, encoding="utf-8")
    text = raw
    if text is None:
        text = WF.format(
            action=action,
            hook=f"    context_hook: {hook}\n" if hook else "",
            render=f"        render: {render}\n" if render else "",
            extra_triggers='  - label: "p:b-ready"\n    handler: h2\n' if extra else "",
            extra_handlers=(
                "  h2:\n    steps:\n      - id: s\n        template: s\n        engine: shell\n"
                if extra
                else ""
            ),
        )
    path = d / "workflow.yml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("GHDAG_QUOTA_VIEW",):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "queue").mkdir()
    wf_path = write_wf(tmp_path)
    forge = LocalForge(tmp_path / "forge")

    def build(**kw):
        workflows = load_workflows(tmp_path / "workflows")
        queue = TaskQueue(
            tmp_path / "state",
            tmp_path / "exec.jsonl",
            queue_dir=str(tmp_path / "queue"),
            order_builders=build_order_builders(workflows),
        )
        disp = WorkflowDispatcher(
            workflows,
            forge,
            queue,
            queue_dir=str(tmp_path / "queue"),
            pause_file=tmp_path / "pause",
            workflows_dir=tmp_path / "workflows",
        )
        return SimpleNamespace(disp=disp, workflows=workflows)

    b = build()
    return SimpleNamespace(
        tmp=tmp_path,
        forge=forge,
        build=build,
        disp=b.disp,
        wf=b.workflows[0],
        wf_path=wf_path,
        exec=tmp_path / "exec.jsonl",
        audit=tmp_path / "queue" / "audit.jsonl",
        base_mtime=wf_path.stat().st_mtime,
    )


def records(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def keys(env):
    return [r.get("idempotency_key") for r in records(env.exec)]


def events(env, kind):
    return [r for r in records(env.audit) if r.get("event_type") == kind]


def labels(env, n):
    return {lb["name"] for lb in env.forge.issue_get(n, ["labels"])["labels"]}


def make_issue(env, *labs, title="t", body="b"):
    return env.forge.issue_create(title, body, labels=list(labs))


def reload_with(env, bump, **kw):
    write_wf(env.tmp, **kw)
    os.utime(env.wf_path, (env.base_mtime + bump, env.base_mtime + bump))


def order_text(env, record):
    token = next(t for t in record["command"].split() if "queue/" in t)
    return (env.tmp / token.strip("'\"")).read_text(encoding="utf-8")


def comment_bodies(env, n):
    return [c["body"] for c in env.forge.get_issue_comments(n)]


def dispatch_h(env, issue, **kw):
    return env.disp.dispatch(issue, env.wf, env.wf.handlers["h"], **kw)


# 1
def test_poll_enqueues_and_relabels(env):
    n = make_issue(env, "p:a-ready")
    env.disp.run(max_iterations=1)
    assert keys(env) == [f"wf:h:{n}"]
    assert labels(env, n) == {"p:a-running"}


def test_poll_ignores_unlabeled_and_closed_issues(env):
    make_issue(env)
    closed = make_issue(env, "p:a-ready", "p:done")
    env.forge.issue_close(closed)
    assert env.disp.poll_once() == []
    env.disp.run(max_iterations=1)
    assert keys(env) == []


# 2
def test_dispatch_is_idempotent(env):
    n = make_issue(env, "p:a-ready")
    issue = env.forge.issue_get(n)
    first = dispatch_h(env, issue)
    assert first.status == "dispatched"
    before = env.exec.read_text()
    again = dispatch_h(env, issue)
    assert again == DispatchResult(status="skipped", reason="already dispatched")
    assert env.exec.read_text() == before


# 3
def test_reset_clears_records_and_labels(env):
    n = make_issue(env, "p:a-ready")
    env.disp.run(max_iterations=1)
    assert labels(env, n) == {"p:a-running"}
    env.forge.issue_update(n, labels_add=["p:reset"])
    matches = env.disp.poll_once()
    reset_match = next(m for m in matches if m["handler"] == "r")
    result = env.disp.dispatch(
        reset_match["_issue_data"],
        reset_match["_workflow"],
        reset_match["_handler"],
        trigger=reset_match["_trigger"],
        trigger_rank=reset_match["_trigger_rank"],
    )
    assert result.status == "reset"
    assert not any(k and k.startswith("wf:") and k.split(":")[2] == str(n) for k in keys(env))
    assert not {lb for lb in labels(env, n) if lb.startswith("p:")}
    again = dispatch_h(env, env.forge.issue_get(n))
    assert again.status == "dispatched"


# 4
def test_nonterminal_closed_reopen(env):
    n = make_issue(env, "p:a-ready")
    env.forge.issue_close(n)
    env.disp.run(max_iterations=1)
    assert env.forge.issue_get(n)["state"] == "open"
    marker = f"<!-- ghdag:nonterminal_closed:reopen:{n} -->"
    assert sum(marker in b for b in comment_bodies(env, n)) == 1
    env.forge.issue_close(n)
    env.disp.poll_once()
    assert env.forge.issue_get(n)["state"] == "closed"
    assert len(comment_bodies(env, n)) == 1


def test_nonterminal_closed_trigger(env):
    reload_with(env, 10, action="trigger")
    env.disp = env.build().disp
    n = make_issue(env, "p:a-ready")
    env.forge.issue_close(n)
    matches = [m for m in env.disp.poll_once() if m["issue"] == n]
    assert [m["handler"] for m in matches] == ["h"]
    marker = f"<!-- ghdag:nonterminal_closed:trigger:{n} -->"
    assert sum(marker in b for b in comment_bodies(env, n)) == 1
    assert [m for m in env.disp.poll_once() if m["issue"] == n] == []
    assert len(comment_bodies(env, n)) == 1


def test_nonterminal_closed_skips_terminal_label(env):
    reload_with(env, 10, action="trigger")
    env.disp = env.build().disp
    n = make_issue(env, "p:a-ready", "p:done")
    env.forge.issue_close(n)
    assert [m for m in env.disp.poll_once() if m["issue"] == n] == []
    assert comment_bodies(env, n) == []


def test_nonterminal_closed_reopen_skips_terminal_label(env):
    n = make_issue(env, "p:a-ready", "p:done")
    env.forge.issue_close(n)
    env.disp.poll_once()
    assert env.forge.issue_get(n)["state"] == "closed"
    assert comment_bodies(env, n) == []


# 5
def test_pause_and_resume(env):
    n = make_issue(env, "p:a-ready")
    pause = env.tmp / "pause"
    pause.write_text("maintenance")
    env.disp.run(max_iterations=1)
    assert keys(env) == []
    pauses = events(env, "dispatcher_pause")
    assert [p["reason"] for p in pauses] == ["maintenance"]
    env.disp.run(max_iterations=1)
    assert len(events(env, "dispatcher_pause")) == 1
    pause.unlink()
    env.disp.run(max_iterations=1)
    assert len(events(env, "dispatcher_resume")) == 1
    assert keys(env) == [f"wf:h:{n}"]


# 6
def test_reload_adds_trigger_and_survives_invalid_yaml(env):
    n = make_issue(env, "p:b-ready")
    env.disp.run(max_iterations=1)
    assert keys(env) == []
    reload_with(env, 10, extra=True)
    env.disp.run(max_iterations=1)
    assert keys(env) == [f"wf:h2:{n}"]
    assert events(env, "workflow_load_failed") == []

    reload_with(env, 20, raw="name: wf\ntriggers: [unclosed\n")
    m = make_issue(env, "p:a-ready")
    k = make_issue(env, "p:b-ready")
    env.disp.run(max_iterations=1)
    failed = events(env, "workflow_load_failed")
    assert len(failed) == 1
    assert "wf" in failed[0]["file"]
    assert f"wf:h:{m}" in keys(env)
    assert f"wf:h2:{k}" in keys(env)


# 7
def test_issue_context_written(env):
    n = make_issue(env, "p:a-ready", title="Fancy title", body="Body text here")
    env.forge.issue_comment(n, "Comment text here")
    env.disp.run(max_iterations=1)
    design = (env.tmp / "queue" / f"issue-{n}-design.md").read_text(encoding="utf-8")
    assert "Fancy title" in design
    assert "Body text here" in design
    assert "Comment text here" in design


# 8
def test_run_polls_each_iteration(env):
    n = make_issue(env, "p:b-ready")
    reload_with(env, 10, extra=True)
    env.disp.run(max_iterations=2)
    assert keys(env) == [f"wf:h2:{n}"]
    # a second iteration really ran: it saw the issue that became ready between passes
    assert len(events(env, "dispatcher_dispatch_failed")) == 0


def test_run_two_iterations_picks_up_late_issue_after_resume(env):
    pause = env.tmp / "pause"
    pause.write_text("x")
    n = make_issue(env, "p:a-ready")
    env.disp.run(max_iterations=1)
    pause.unlink()
    env.disp.run(max_iterations=2)
    assert keys(env) == [f"wf:h:{n}"]
    assert len(events(env, "dispatcher_resume")) == 1


def test_order_template_context_keys_match_constant(env, monkeypatch):
    seen = []
    original = TemplateOrderBuilder.build_order

    def spy(self, step_id, context):
        seen.append(dict(context))
        return original(self, step_id, context)

    monkeypatch.setattr(TemplateOrderBuilder, "build_order", spy)
    make_issue(env, "p:a-ready")
    env.disp.run(max_iterations=1)
    assert len(seen) == 1
    assert set(seen[0]) == ORDER_TEMPLATE_VARIABLES


# 9
def test_context_hook_values_reach_order(env):
    script = env.tmp / "hook.py"
    script.write_text('import json\nprint(json.dumps({"hookval": "HOOK-VALUE-42"}))\n')
    reload_with(env, 10, hook=f"{sys.executable} {script}", template="echo $hookval\n")
    n = make_issue(env, "p:a-ready")
    env.disp.run(max_iterations=1)
    (rec,) = [r for r in records(env.exec) if r["idempotency_key"] == f"wf:h:{n}"]
    assert "HOOK-VALUE-42" in order_text(env, rec)


def test_context_hook_failure_is_isolated(env):
    script = env.tmp / "hook.py"
    script.write_text(
        "import sys\n"
        "if sys.argv[1] == '1':\n"
        "    sys.stderr.write('boom')\n"
        "    sys.exit(3)\n"
        "print('{}')\n"
    )
    reload_with(env, 10, hook=f"{sys.executable} {script}")
    bad = make_issue(env, "p:a-ready")
    good = make_issue(env, "p:a-ready")
    assert (bad, good) == (1, 2)
    env.disp.run(max_iterations=2)
    failed = events(env, "dispatcher_dispatch_failed")
    assert [f["exception_class"] for f in failed] == ["ContextHookError"] * 2
    assert [f["issue_number"] for f in failed] == [bad, bad]
    assert [f["consecutive_failures"] for f in failed] == [1, 2]
    assert keys(env) == [f"wf:h:{good}"]
    assert labels(env, bad) == {"p:a-ready"}


# 10
def test_redispatch_bumps_generation(env):
    n = make_issue(env, "p:a-ready")
    issue = env.forge.issue_get(n)
    assert dispatch_h(env, issue).status == "dispatched"
    result = dispatch_h(
        env,
        issue,
        redispatch=True,
        redispatch_reason="why",
    )
    assert result.status == "dispatched"
    assert f"wf:h:{n}:1" in keys(env)
    (audit,) = events(env, "redispatch")
    assert audit["generation"] == 1
    assert audit["reason"] == "why"


def test_redispatch_without_reason_records_placeholder(env):
    n = make_issue(env, "p:a-ready")
    dispatch_h(env, env.forge.issue_get(n), redispatch=True)
    (audit,) = events(env, "redispatch")
    assert audit["reason"] == "(no reason)"


# 11
def test_backward_transition_skipped(env):
    n = make_issue(env, "p:a-running")
    result = dispatch_h(env, env.forge.issue_get(n))
    assert result == DispatchResult(status="skipped", reason="backward transition")
    assert keys(env) == []


# 12
def test_render_live_uses_trampoline(env):
    reload_with(env, 10, render="live", template="echo frozen-body\n")
    n = make_issue(env, "p:a-ready")
    env.disp.run(max_iterations=1)
    (rec,) = [r for r in records(env.exec) if r["idempotency_key"] == f"wf:h:{n}"]
    text = order_text(env, rec)
    assert "frozen-body" not in text
    assert "ghdag.workflow.render" in text
    assert "templates/s.md" in text
    prefix = shlex.quote(sys.executable) + " -m ghdag.workflow.render"
    assert text.startswith(prefix)
    assert build_live_trampoline("x", {}).startswith(prefix)


def test_live_trampoline_runs_without_python_on_path(tmp_path):
    import shutil
    import subprocess

    bindir = tmp_path / "bin"
    bindir.mkdir()
    bash = shutil.which("bash")
    assert bash
    (bindir / "bash").symlink_to(bash)
    template = tmp_path / "t.md"
    template.write_text("echo hello $name\n", encoding="utf-8")
    cmd = build_live_trampoline(template, {"name": "world"})
    res = subprocess.run(
        [bash, "-c", cmd], env={"PATH": str(bindir)}, capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr
    assert "hello world" in res.stdout


def test_context_hook_logs_and_error_have_no_token(env, caplog):
    token = "ghp_" + "A" * 36
    script = env.tmp / "hook.py"
    script.write_text(f"import sys\nsys.stderr.write('bad {token}')\nsys.exit(1)\n")
    reload_with(env, 10, hook=f"{sys.executable} {script} {token}")
    make_issue(env, "p:a-ready")
    with caplog.at_level("DEBUG"):
        env.disp.run(max_iterations=1)
    assert any("context_hook" in r.getMessage() for r in caplog.records)
    assert all(token not in r.getMessage() for r in caplog.records)
    for rec in events(env, "dispatcher_dispatch_failed"):
        assert token not in json.dumps(rec)
