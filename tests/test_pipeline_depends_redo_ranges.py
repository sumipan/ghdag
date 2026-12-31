"""Tests for validate_depends and redo_range in ghdag.pipeline.llm_pipeline."""

from __future__ import annotations

import pytest

from ghdag.core.models.workflow import RedoConfig, StepConfig
from ghdag.pipeline.llm_pipeline import DependencyError, redo_range, validate_depends


def S(id, depends=(), redo_from=None, **kw):
    redo = RedoConfig(from_step=redo_from, max=2) if redo_from else None
    return StepConfig(template="t", model="m", id=id, depends=list(depends), redo=redo, **kw)


def chain(*ids):
    return [S(i, [ids[n - 1]] if n else []) for n, i in enumerate(ids)]


def code_of(steps):
    with pytest.raises(DependencyError) as ei:
        validate_depends(steps)
    return ei.value


# --- unknown / cycle ---------------------------------------------------------

def test_valid_acyclic_returns_none():
    assert validate_depends([S("a"), S("b", ["a"]), S("c", ["a", "b"])]) is None


def test_unknown_dependency():
    exc = code_of([S("a"), S("b", ["ghost"])])
    assert exc.code == "STEP_DEPENDENCY_UNKNOWN"
    assert "ghost" in str(exc)


def test_duplicate_id():
    exc = code_of([S("a"), S("a")])
    assert exc.code == "STEP_ID_DUPLICATE"
    assert "'a'" in str(exc)


def test_duplicate_checked_before_unknown_dependency():
    exc = code_of([S("a"), S("a", ["ghost"])])
    assert exc.code == "STEP_ID_DUPLICATE"


def test_missing_ids_are_not_compared():
    assert validate_depends([S(None), S(None), S(""), S("")]) is None


def test_cycle():
    exc = code_of([S("a", ["c"]), S("b", ["a"]), S("c", ["b"])])
    assert exc.code == "STEP_DEPENDENCY_CYCLE"


def test_self_dependency_is_cycle():
    assert code_of([S("a", ["a"])]).code == "STEP_DEPENDENCY_CYCLE"


# --- resume_from -------------------------------------------------------------

def test_resume_from_transitive_ancestor_accepted():
    steps = chain("a", "b", "c")
    steps[2].resume_from = "a"
    assert validate_depends(steps) is None


def test_resume_from_unknown():
    steps = chain("a", "b")
    steps[1].resume_from = "zzz"
    exc = code_of(steps)
    assert exc.code == "STEP_RESUME_FROM_INVALID"
    assert "zzz" in str(exc)


def test_resume_from_self():
    steps = chain("a", "b")
    steps[1].resume_from = "b"
    assert code_of(steps).code == "STEP_RESUME_FROM_INVALID"


def test_resume_from_not_ancestor():
    steps = [S("a"), S("b"), S("c", ["a"])]
    steps[2].resume_from = "b"
    exc = code_of(steps)
    assert exc.code == "STEP_RESUME_FROM_INVALID"
    assert "b" in str(exc) and "c" in str(exc)


def test_resume_from_non_string():
    steps = chain("a", "b")
    steps[1].resume_from = ["a"]
    assert code_of(steps).code == "STEP_RESUME_FROM_INVALID"


def test_resume_from_without_step_id():
    steps = [S("a"), S(None, ["a"], resume_from="a")]
    assert code_of(steps).code == "STEP_RESUME_FROM_INVALID"


# --- resume_from_task / resume_required --------------------------------------

def test_resume_from_and_task_exclusive():
    steps = chain("a", "b")
    steps[1].resume_from = "a"
    steps[1].resume_from_task = "uuid-1"
    assert code_of(steps).code == "STEP_RESUME_FROM_INVALID"


def test_resume_required_without_source():
    assert code_of([S("a", resume_required=True)]).code == "STEP_RESUME_FROM_INVALID"


def test_resume_required_with_task_ok():
    assert validate_depends([S("a", resume_required=True, resume_from_task="u")]) is None


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_resume_from_task(value):
    assert code_of([S("a", resume_from_task=value)]).code == "STEP_RESUME_FROM_INVALID"


# --- redo ranges via validate_depends ----------------------------------------

def test_redo_from_not_ancestor():
    steps = [S("a"), S("b"), S("c", ["b"], redo_from="a")]
    assert code_of(steps).code == "STEP_REDO_INVALID"


def test_redo_from_unknown_step():
    steps = chain("a", "b")
    steps[1].redo = RedoConfig(from_step="nope", max=1)
    exc = code_of(steps)
    assert exc.code == "STEP_REDO_INVALID"
    assert "nope" in str(exc)


def test_redo_side_branch_names_branching_step():
    steps = [S("a"), S("b", ["a"]), S("c", ["b"], redo_from="a"), S("side", ["b"])]
    exc = code_of(steps)
    assert exc.code == "STEP_REDO_INVALID"
    assert "side" in str(exc)


def test_redo_overlapping_ranges():
    steps = [
        S("a"),
        S("b", ["a"]),
        S("c", ["b"], redo_from="a"),
        S("d", ["c"], redo_from="b"),
        S("e", ["d"]),
    ]
    exc = code_of(steps)
    assert exc.code == "STEP_REDO_INVALID"
    assert "c" in str(exc) and "d" in str(exc)


def test_redo_nested_ranges_accepted():
    steps = [
        S("a"),
        S("b", ["a"]),
        S("c", ["b"], redo_from="a"),
        S("d", ["c"]),
        S("e", ["d"], redo_from="a"),
    ]
    assert validate_depends(steps) is None


def test_redo_disjoint_ranges_accepted():
    steps = [
        S("a"),
        S("b", ["a"], redo_from="a"),
        S("c", ["b"]),
        S("d", ["c"], redo_from="c"),
    ]
    assert validate_depends(steps) is None


# --- redo_range --------------------------------------------------------------

def test_redo_range_in_step_order_excluding_outside():
    steps = [
        S("pre"),
        S("a", ["pre"]),
        S("b", ["a"]),
        S("c", ["b"], redo_from="a"),
        S("post", ["c"]),
    ]
    assert redo_range(steps, 3) == [1, 2, 3]


def test_redo_range_includes_producer_and_check_only():
    steps = [S("a"), S("b", ["a"], redo_from="a")]
    assert redo_range(steps, 1) == [0, 1]


def test_redo_range_orders_by_index_not_dependency_discovery():
    steps = [S("a"), S("x", ["a"]), S("y", ["a"]), S("c", ["x", "y"], redo_from="a")]
    assert redo_range(steps, 3) == [0, 1, 2, 3]


def test_redo_range_without_redo_raises():
    with pytest.raises(DependencyError) as ei:
        redo_range(chain("a", "b"), 1)
    assert ei.value.code == "STEP_REDO_INVALID"
    assert "b" in str(ei.value)


def test_redo_range_without_redo_unlabeled_step():
    with pytest.raises(DependencyError) as ei:
        redo_range([S(None)], 0)
    assert ei.value.code == "STEP_REDO_INVALID"
