"""Behavior tests for workflow loader rejections, references, folder scan and defaults."""

from __future__ import annotations

import copy
import logging

import pytest
import yaml

from ghdag.core.models.workflow import RedoConfig
from ghdag.workflow import collect_workflows, load_workflow_file, load_workflows
from ghdag.workflow.loader import ValidationError

DEFAULT_CODE = "WORKFLOW_INVALID"


def minimal() -> dict:
    return {
        "name": "wf",
        "triggers": [{"label": "go", "handler": "h"}],
        "handlers": {"h": {"steps": [{"id": "a", "template": "t", "model": "m"}]}},
    }


def write(root, data, folder="wf", templates=None, subdir=None):
    """Write <root>/<folder>/workflow.yml plus template files; return the yml path."""
    wf_dir = root / folder
    wf_dir.mkdir(parents=True, exist_ok=True)
    tdir = wf_dir / subdir if subdir else wf_dir
    tdir.mkdir(parents=True, exist_ok=True)
    for name, body in (templates or {"t": "hello"}).items():
        (tdir / f"{name}.md").write_text(body, encoding="utf-8")
    path = wf_dir / "workflow.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def load_mutated(tmp_path, mutate, templates=None):
    data = minimal()
    mutate(data)
    return load_workflow_file(write(tmp_path / "wfs", data, templates=templates))


def step_of(d):
    return d["handlers"]["h"]["steps"][0]


def with_steps(*steps):
    def mutate(d):
        d["handlers"]["h"]["steps"] = [dict(s) if isinstance(s, dict) else s for s in steps]
    return mutate


def on_step(fn):
    return lambda d: fn(step_of(d))


def set_step(**kw):
    return on_step(lambda s: s.update(kw))


def drop_step(key, **kw):
    def fn(s):
        del s[key]
        s.update(kw)
    return on_step(fn)


def set_handler(value):
    return lambda d: d["handlers"].__setitem__("h", value)


def set_top(key, value):
    return lambda d: d.__setitem__(key, value)


def set_trigger(value):
    return lambda d: d.__setitem__("triggers", [value])


def set_nc(**kw):
    return lambda d: d.__setitem__(
        "nonterminal_closed", {"action": "reopen", "terminal_labels": ["x"], **kw}
    )


A = {"id": "a", "template": "t", "model": "m"}

STRUCTURE_CASES = [
    (lambda d: d.pop("name"), DEFAULT_CODE, ["workflow.yml", "name"]),
    (set_top("triggers", []), DEFAULT_CODE, ["workflow.yml", "triggers"]),
    (set_top("handlers", None), DEFAULT_CODE, ["workflow.yml", "handlers"]),
    (set_top("handlers", ["h"]), DEFAULT_CODE, ["workflow.yml", "handlers"]),
    (set_top("bogus", 1), "WORKFLOW_UNKNOWN_KEY", ["workflow.yml", "bogus"]),
    (set_trigger("go"), DEFAULT_CODE, ["workflow.yml", "triggers[0]"]),
    (set_trigger({"handler": "h"}), DEFAULT_CODE, ["workflow.yml", "triggers[0]", "label"]),
    (set_trigger({"label": "go"}), DEFAULT_CODE, ["workflow.yml", "triggers[0]", "handler"]),
    (set_trigger({"label": "go", "handler": "nope"}), "TRIGGER_HANDLER_UNDEFINED",
     ["workflow.yml", "triggers[0]", "nope"]),
    (set_handler("x"), DEFAULT_CODE, ["workflow.yml", "'h'"]),
    (set_handler({"steps": [], "bogus": 1}), "WORKFLOW_UNKNOWN_KEY", ["workflow.yml", "handlers.h"]),
    (set_handler({"steps": [], "on_trigger": {"bogus": 1}}), "WORKFLOW_UNKNOWN_KEY",
     ["workflow.yml", "handlers.h.on_trigger"]),
    (set_handler({}), DEFAULT_CODE, ["workflow.yml", "'h'", "steps"]),
    (set_handler({"steps": "x"}), DEFAULT_CODE, ["workflow.yml", "'h'", "steps"]),
    (set_top("nonterminal_closed", "x"), DEFAULT_CODE, ["workflow.yml", "nonterminal_closed"]),
    (set_nc(bogus=1), "WORKFLOW_UNKNOWN_KEY", ["workflow.yml", "nonterminal_closed.bogus"]),
    (set_nc(action="bogus"), DEFAULT_CODE, ["workflow.yml", "action"]),
    (set_nc(terminal_labels=[]), DEFAULT_CODE, ["workflow.yml", "terminal_labels"]),
    (set_nc(action="trigger"), DEFAULT_CODE, ["workflow.yml", "trigger"]),
]


@pytest.mark.parametrize("mutate,code,needles", STRUCTURE_CASES)
def test_structure_errors_name_file_and_field(tmp_path, mutate, code, needles):
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, mutate)
    assert exc.value.code == code
    for needle in needles:
        assert needle in exc.value.message


@pytest.mark.parametrize(
    "text,code",
    [("name: [unclosed\n", "WORKFLOW_YAML_PARSE"), ("- a\n- b\n", DEFAULT_CODE)],
)
def test_unparseable_or_non_mapping_root_is_rejected(tmp_path, text, code):
    path = tmp_path / "workflow.yml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValidationError) as exc:
        load_workflow_file(path)
    assert exc.value.code == code
    assert "workflow.yml" in exc.value.message


B_SHELL = {"id": "b", "template": "t", "engine": "shell", "resume_from": "a"}
STEP_CASES = [
    (with_steps(A, "x"), 1, DEFAULT_CODE),
    (with_steps(A, {**A, "id": "b", "bogus": 1}), 1, "WORKFLOW_UNKNOWN_KEY"),
    (drop_step("template"), 0, "STEP_TEMPLATE_REQUIRED"),
    (set_step(route=[{"engine": "claude", "model": "m"}]), 0, "STEP_ROUTE_INVALID"),
    (drop_step("model", route=[{"engine": "claude", "model": "m"}], render="live"), 0,
     "STEP_ROUTE_INVALID"),
    (drop_step("model", route=[]), 0, "STEP_ROUTE_INVALID"),
    (drop_step("model", route=["claude"]), 0, "STEP_ROUTE_INVALID"),
    (drop_step("model", route=[{"engine": "claude", "model": "m", "x": 1}]), 0,
     "STEP_ROUTE_INVALID"),
    (set_step(engine="nope"), 0, "STEP_ENGINE_UNKNOWN"),
    (drop_step("model", route=[{"engine": "nope", "model": "m"}]), 0, "STEP_ENGINE_UNKNOWN"),
    (drop_step("model"), 0, "STEP_MODEL_REQUIRED"),
    (drop_step("model", route=[{"engine": "claude"}]), 0, "STEP_MODEL_REQUIRED"),
    (set_step(permission="nope"), 0, "STEP_PERMISSION_UNKNOWN"),
    (set_step(render="bogus"), 0, DEFAULT_CODE),
    (set_step(node_label=5), 0, "STEP_NODE_LABEL_INVALID"),
    (set_step(node_label="$"), 0, "STEP_NODE_LABEL_INVALID"),
    (set_step(node_label="  "), 0, "STEP_NODE_LABEL_INVALID"),
    (set_step(node_group=5), 0, "STEP_NODE_GROUP_INVALID"),
    (set_step(node_group="$"), 0, "STEP_NODE_GROUP_INVALID"),
    (set_step(node_group=" "), 0, "STEP_NODE_GROUP_INVALID"),
    (set_step(redo="x"), 0, "STEP_REDO_INVALID"),
    (set_step(redo={"max": 1}), 0, "STEP_REDO_INVALID"),
    (set_step(redo={"from": "a", "max": 0}), 0, "STEP_REDO_INVALID"),
    (set_step(redo={"from": "a", "max": 1, "x": 1}), 0, "WORKFLOW_UNKNOWN_KEY"),
    (set_step(resume_from=5), 0, DEFAULT_CODE),
    (set_step(resume_from="zz"), 0, "STEP_RESUME_FROM_INVALID"),
    (with_steps(A, B_SHELL), 1, "STEP_RESUME_FROM_INVALID"),
    (set_step(resume_required="yes"), 0, "STEP_RESUME_FROM_INVALID"),
    (set_step(resume_required=True), 0, "STEP_RESUME_FROM_INVALID"),
    (with_steps(A, {**A, "id": "b", "resume_from": "a", "resume_from_task": "t"}), 1,
     "STEP_RESUME_FROM_INVALID"),
    (set_step(resume_from_task="  "), 0, "STEP_RESUME_FROM_INVALID"),
]


@pytest.mark.parametrize("mutate,index,code", STEP_CASES)
def test_step_errors_name_handler_and_index(tmp_path, mutate, index, code):
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, mutate)
    msg = exc.value.message
    assert exc.value.code == code
    assert "'h'" in msg or "handlers.h" in msg
    assert f"[{index}]" in msg


def test_missing_template_file_names_handler_and_template(tmp_path):
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, lambda d: None, templates={"other": "x"})
    assert exc.value.code == DEFAULT_CODE
    assert "'h'" in exc.value.message
    assert "t.md" in exc.value.message


def test_depends_on_unknown_step_is_rejected(tmp_path):
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, set_step(depends=["zz"]))
    assert exc.value.code == "STEP_DEPENDENCY_UNKNOWN"
    assert "'h'" in exc.value.message


@pytest.mark.parametrize(
    "body,depends,code",
    [
        ("see ${a_result_content}", ["a"], "STEP_RESULT_CONTENT_SAME_HANDLER"),
        ("see ${a_result_filename}", [], DEFAULT_CODE),
    ],
)
def test_result_references_to_same_handler_steps_are_checked(tmp_path, body, depends, code):
    b = {"id": "b", "template": "t2", "model": "m", "depends": depends}
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, with_steps(A, b), templates={"t": "x", "t2": body})
    assert exc.value.code == code
    assert "'h'" in exc.value.message


def test_result_filename_reference_is_accepted_with_depends(tmp_path):
    b = {"id": "b", "template": "t2", "model": "m", "depends": ["a"]}
    cfg = load_mutated(
        tmp_path, with_steps(A, b), templates={"t": "x", "t2": "${a_result_filename}"}
    )
    assert [s.id for s in cfg.handlers["h"].steps] == ["a", "b"]


def test_missing_context_hook_command_warns_and_still_loads(tmp_path, monkeypatch, caplog):
    empty = tmp_path / "empty_bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    hook = "ghdag-no-such-command --flag"
    with caplog.at_level(logging.WARNING, logger="ghdag.workflow.loader"):
        cfg = load_mutated(tmp_path, lambda d: d["handlers"]["h"].update(context_hook=hook))
    messages = [r.getMessage() for r in caplog.records if r.name == "ghdag.workflow.loader"]
    assert any("'h'" in m and "ghdag-no-such-command" in m for m in messages)
    assert cfg.handlers["h"].context_hook == hook


def named(name):
    data = minimal()
    data["name"] = name
    return data


def test_load_workflows_reads_workflow_folders_in_sorted_order(tmp_path):
    root = tmp_path / "wfs"
    write(root, named("zeta"), folder="a")
    write(root, named("alpha"), folder="b")
    (root / "empty_folder").mkdir()
    (root / "notes.txt").write_text("not a workflow", encoding="utf-8")
    assert [c.name for c in load_workflows(root)] == ["zeta", "alpha"]


def test_load_workflows_on_a_plain_file_returns_empty(tmp_path):
    file_path = tmp_path / "plain.txt"
    file_path.write_text("x", encoding="utf-8")
    assert load_workflows(file_path) == []


@pytest.mark.parametrize("name,expected", [("named", "named"), (5, None)])
def test_top_level_yml_is_misplaced(tmp_path, name, expected):
    root = tmp_path / "wfs"
    write(root, named("ok"), folder="good")
    (root / "flat.yml").write_text(yaml.safe_dump(named(name)), encoding="utf-8")
    with pytest.raises(ValidationError) as exc:
        load_workflows(root)
    assert exc.value.code == "WORKFLOW_FILE_MISPLACED"
    result = collect_workflows(root)
    assert [c.name for c in result.loaded.values()] == ["ok"]
    assert [(f.path.name, f.workflow_name, f.error.code) for f in result.failures] == [
        ("flat.yml", expected, "WORKFLOW_FILE_MISPLACED")
    ]


def test_duplicate_workflow_names_are_rejected(tmp_path):
    root = tmp_path / "wfs"
    write(root, named("same"), folder="a")
    write(root, named("same"), folder="b")
    with pytest.raises(ValidationError) as exc:
        load_workflows(root)
    assert exc.value.code == "WORKFLOW_NAME_DUPLICATE"
    result = collect_workflows(root)
    assert result.loaded == {}
    assert sorted(f.path.parent.name for f in result.failures) == ["a", "b"]
    assert {f.error.code for f in result.failures} == {"WORKFLOW_NAME_DUPLICATE"}


def test_collect_workflows_keeps_valid_and_reports_invalid(tmp_path):
    root = tmp_path / "wfs"
    write(root, named("good"), folder="a")
    bad = named("bad")
    del bad["triggers"]
    write(root, bad, folder="b")
    result = collect_workflows(root)
    assert [c.name for c in result.loaded.values()] == ["good"]
    assert [(f.path.parent.name, f.workflow_name) for f in result.failures] == [("b", "bad")]


def test_omitted_fields_get_defaults(tmp_path):
    cfg = load_workflow_file(write(tmp_path / "wfs", minimal()))
    step = cfg.handlers["h"].steps[0]
    assert cfg.polling_interval == 30
    assert cfg.nonterminal_closed is None
    assert cfg.label_namespace is None
    assert (step.engine, step.render, step.depends) == ("claude", "frozen", [])
    assert step.redo is None
    assert step.resume_required is False
    assert step.env_passthrough == []


def test_relative_template_dir_resolves_against_workflow_folder(tmp_path):
    data = minimal()
    data["template_dir"] = "tpl"
    path = write(tmp_path / "wfs", data, subdir="tpl")
    cfg = load_workflow_file(path)
    assert cfg.template_dir == str((path.parent / "tpl").resolve())


def test_null_handler_is_refused(tmp_path):
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, set_handler(None))
    assert exc.value.code == DEFAULT_CODE
    assert "workflow.yml" in exc.value.message
    assert "handlers.h" in exc.value.message
    assert "steps" in exc.value.hint
    assert "type: reset" in exc.value.hint


def _step_set(**kw):
    return lambda d: step_of(d).update(kw)


TYPE_CASES = [
    (set_top("polling_interval", "30"), "polling_interval", "polling_interval: <"),
    (set_top("polling_interval", [30]), "polling_interval", "polling_interval: <"),
    (set_top("polling_interval", -1), "polling_interval", "polling_interval: <"),
    (set_top("polling_interval", True), "polling_interval", "polling_interval: <"),
    (_step_set(model=5), "handlers.h.steps[0].model", "model: <"),
    (_step_set(model={}), "handlers.h.steps[0].model", "model: <"),
    (_step_set(model=None), "handlers.h.steps[0].model", "model: <"),
    (_step_set(id=5), "handlers.h.steps[0].id", "id: <"),
    (set_top("name", 5), "name", "name: <"),
    (set_trigger({"label": 5, "handler": "h"}), "triggers[0].label", "triggers: ["),
    (_step_set(depends="a"), "handlers.h.steps[0].depends", "depends: ["),
    (_step_set(depends=[1]), "handlers.h.steps[0].depends[0]", "depends: ["),
    (set_top("triggers", 5), "triggers", "triggers: ["),
    (set_trigger({"label": "go", "handler": ["h"]}), "triggers[0].handler", "triggers: ["),
    (_step_set(permission=["x"]), "handlers.h.steps[0].permission", "permission: <"),
    (lambda d: d["handlers"]["h"].update(on_trigger=True), "handlers.h.on_trigger",
     "on_trigger: {"),
]


@pytest.mark.parametrize("mutate,path,form", TYPE_CASES)
def test_wrong_type_names_key_path_and_form(tmp_path, mutate, path, form):
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, mutate)
    assert exc.value.code == DEFAULT_CODE
    assert "workflow.yml" in exc.value.message
    assert path in exc.value.message
    assert form in exc.value.hint


def test_polling_interval_zero_loads(tmp_path):
    cfg = load_mutated(tmp_path, set_top("polling_interval", 0))
    assert cfg.polling_interval == 0


def test_missing_workflow_file_raises_coded_error(tmp_path):
    from ghdag.core.exceptions import InputFileNotFoundError

    path = tmp_path / "missing" / "workflow.yml"
    with pytest.raises(InputFileNotFoundError) as exc:
        load_workflow_file(path)
    assert isinstance(exc.value, FileNotFoundError)
    assert exc.value.code == "INPUT_FILE_NOT_FOUND"
    assert str(path) in exc.value.message
    assert exc.value.hint


def test_collect_workflows_isolates_wrong_type(tmp_path):
    root = tmp_path / "wfs"
    write(root, minimal(), folder="good")
    bad = minimal()
    bad["name"] = "bad"
    bad["polling_interval"] = "30"
    write(root, bad, folder="bad")
    result = collect_workflows(root)
    assert [c.name for c in result.loaded.values()] == ["wf"]
    assert len(result.failures) == 1
    assert result.failures[0].error.code == DEFAULT_CODE


def test_route_sets_engine_and_model_from_first_item(tmp_path):
    route = [{"engine": "codex", "model": "x"}, {"engine": "claude", "model": "y"}]
    cfg = load_mutated(tmp_path, drop_step("model", route=route))
    step = cfg.handlers["h"].steps[0]
    assert (step.engine, step.model) == ("codex", "x")
    assert step.route == [("codex", "x"), ("claude", "y")]


def test_redo_is_parsed_into_redo_config(tmp_path):
    b = {"id": "b", "template": "t", "model": "m", "depends": ["a"],
         "redo": {"from": "a", "max": 2}}
    cfg = load_mutated(tmp_path, with_steps(A, copy.deepcopy(b)))
    assert cfg.handlers["h"].steps[1].redo == RedoConfig(from_step="a", max=2)


def _with_hook(hook):
    return lambda d: d["handlers"]["h"].update(context_hook=hook)


@pytest.mark.parametrize(
    ("hook", "shown", "hint_word"),
    [
        ("python3 ${workflow_dir}/hooks/context.py", "${workflow_dir}", "GHDAG_WORKFLOW_DIR"),
        ("python3 h.py ${issue_number}", "${issue_number}", "last argument"),
        ("python3 $workflow_dir/h.py", "${workflow_dir}", "GHDAG_WORKFLOW_DIR"),
        ("python3 ${workflow_dir:-x}/h.py", "${workflow_dir}", "GHDAG_WORKFLOW_DIR"),
        ('python3 "${workflow_dir}/h.py"', "${workflow_dir}", "GHDAG_WORKFLOW_DIR"),
        ("python3 ${a_result_filename}", "${a_result_filename}", "compute it in the hook"),
    ],
)
def test_context_hook_template_variable_is_rejected(tmp_path, hook, shown, hint_word):
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, _with_hook(hook))
    assert exc.value.code == "CONTEXT_HOOK_TEMPLATE_VARIABLE"
    assert "'h'" in exc.value.message
    assert shown in exc.value.message
    assert hint_word in exc.value.hint


@pytest.mark.parametrize(
    "hook",
    [
        "python3 ${GHDAG_WORKFLOW_DIR}/h.py",
        "python3 $GHDAG_WORKFLOW_DIR/h.py",
        "python3 ${HOME}/h.py",
        "python3 $workflow_dirx/h.py",
        "python3 '${workflow_dir}'",
        "python3 \\$workflow_dir",
        "python3 $$workflow_dir",
        "workflow_dir=/x; python3 $workflow_dir/h.py",
        "export workflow_dir=/x; python3 $workflow_dir/h.py",
        "python3 ${zz_result_filename}",
    ],
)
def test_context_hook_without_template_variable_loads(tmp_path, hook):
    cfg = load_mutated(tmp_path, _with_hook(hook))
    assert cfg.handlers["h"].context_hook == hook


def test_duplicate_step_id_in_one_handler_is_rejected(tmp_path):
    steps = [{"id": "a", "template": "t", "model": "m"}] * 2
    with pytest.raises(ValidationError) as exc:
        load_mutated(tmp_path, with_steps(*steps))
    assert exc.value.code == "STEP_ID_DUPLICATE"
    assert "'h'" in exc.value.message


def test_same_step_id_in_two_handlers_loads(tmp_path):
    def mutate(d):
        d["handlers"]["g"] = {"steps": [{"id": "a", "template": "t", "model": "m"}]}
        d["triggers"].append({"label": "go2", "handler": "g"})

    assert load_mutated(tmp_path, mutate) is not None
