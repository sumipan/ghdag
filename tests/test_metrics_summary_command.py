"""Tests for ghdag.cli.commands.metrics.main (metrics.jsonl summary)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ghdag.cli.commands.metrics import main


def _write(state_dir: Path, rows: list[Any]) -> None:
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    (state_dir / "metrics.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _row(ts: str = "2026-01-10T00:00:00Z", uuid: str = "u", **extra: Any) -> dict[str, Any]:
    return {"uuid": uuid, "timestamp": ts, **extra}


def _run(capsys: pytest.CaptureFixture[str], state_dir: Path, *args: str) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as exc_info:
        main([str(state_dir), *args])
    out = capsys.readouterr()
    return exc_info.value.code, out.out, out.err


def _json(capsys: pytest.CaptureFixture[str], state_dir: Path, *args: str) -> dict[str, Any]:
    code, out, _ = _run(capsys, state_dir, "--json", *args)
    assert code == 0
    return json.loads(out)


def test_non_task_rows_are_skipped(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row(uuid="a"),
            {"timestamp": "2026-01-10T00:00:00Z"},
            {"uuid": "x", "timestamp": 12345},
            {"uuid": 1, "timestamp": "2026-01-10T00:00:00Z"},
            [1, 2, 3],
            "",
            "   ",
            "{broken json",
            _row(uuid="b"),
        ],
    )
    result = _json(capsys, tmp_path)
    assert result["total"]["count"] == 2


def test_period_includes_both_boundary_days(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row("2026-01-09T23:59:59Z", "before"),
            _row("2026-01-10T00:00:00Z", "since"),
            _row("2026-01-12T23:59:59Z", "until"),
            _row("2026-01-13T00:00:00Z", "after"),
        ],
    )
    result = _json(capsys, tmp_path, "--since", "2026-01-10", "--until", "2026-01-12", "--group-by", "day")
    assert result["total"]["count"] == 2
    assert sorted(r["key"] for r in result["rows"]) == ["2026-01-10", "2026-01-12"]


def test_since_only_and_until_only(tmp_path, capsys):
    _write(
        tmp_path,
        [_row("2026-01-09T00:00:00Z", "a"), _row("2026-01-10T00:00:00Z", "b")],
    )
    assert _json(capsys, tmp_path, "--since", "2026-01-10")["total"]["count"] == 1
    assert _json(capsys, tmp_path, "--until", "2026-01-09")["total"]["count"] == 1


def test_invalid_since_reports_error(tmp_path, capsys):
    _write(tmp_path, [_row()])
    code, _, err = _run(capsys, tmp_path, "--since", "2026-13-01")
    assert code == 2
    assert "METRICS_INVALID_DATE" in err


def test_invalid_until_reports_json_error(tmp_path, capsys):
    _write(tmp_path, [_row()])
    code, out, _ = _run(capsys, tmp_path, "--json", "--until", "not-a-date")
    assert code == 2
    assert json.loads(out)["error"]["code"] == "METRICS_INVALID_DATE"


def test_group_by_default_is_correlation_prefix(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row(uuid="1", correlation_id="a:b:1"),
            _row(uuid="2", correlation_id="a:b:2"),
            _row(uuid="3", correlation_id="a:b:c:d"),
            _row(uuid="4", correlation_id="c:d:1"),
        ],
    )
    result = _json(capsys, tmp_path)
    assert result["group_by"] == "correlation"
    counts = {r["key"]: r["count"] for r in result["rows"]}
    assert counts == {"a:b": 3, "c:d": 1}


def test_group_by_engine(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row(uuid="1", engine="claude"),
            _row(uuid="2", engine="claude"),
            _row(uuid="3", engine="codex"),
        ],
    )
    result = _json(capsys, tmp_path, "--group-by", "engine")
    assert result["group_by"] == "engine"
    assert {r["key"]: r["count"] for r in result["rows"]} == {"claude": 2, "codex": 1}


def test_group_by_model(tmp_path, capsys):
    _write(
        tmp_path,
        [_row(uuid="1", model="m1"), _row(uuid="2", model="m2"), _row(uuid="3", model="m2")],
    )
    result = _json(capsys, tmp_path, "--group-by", "model")
    assert result["group_by"] == "model"
    assert {r["key"]: r["count"] for r in result["rows"]} == {"m1": 1, "m2": 2}


def test_group_by_day(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row("2026-01-10T01:00:00Z", "1"),
            _row("2026-01-10T23:00:00Z", "2"),
            _row("2026-01-11T00:00:00Z", "3"),
        ],
    )
    result = _json(capsys, tmp_path, "--group-by", "day")
    assert result["group_by"] == "day"
    assert {r["key"]: r["count"] for r in result["rows"]} == {
        "2026-01-10": 2,
        "2026-01-11": 1,
    }


def test_missing_group_key_is_null(tmp_path, capsys):
    _write(tmp_path, [_row(uuid="1")])
    assert _json(capsys, tmp_path, "--group-by", "engine")["rows"][0]["key"] is None
    code, out, _ = _run(capsys, tmp_path, "--group-by", "engine")
    assert code == 0
    assert out.startswith("null\tcount=1\t")


def test_totals_sums_and_non_numeric_as_zero(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row(
                uuid="1",
                engine="e",
                cost_usd=0.5,
                input_tokens=10,
                output_tokens=20,
                cache_read_tokens=30,
                cache_creation_tokens=40,
                num_turns=2,
            ),
            _row(
                uuid="2",
                engine="e",
                cost_usd=1.5,
                input_tokens=1,
                output_tokens=2,
                cache_read_tokens=3,
                cache_creation_tokens=4,
                num_turns=3,
            ),
            _row(uuid="3", engine="e", cost_usd="oops", input_tokens=None, num_turns="x"),
        ],
    )
    result = _json(capsys, tmp_path, "--group-by", "engine")
    expected = {
        "count": 3,
        "cost_usd": 2.0,
        "input_tokens": 11,
        "output_tokens": 22,
        "cache_read_tokens": 33,
        "cache_creation_tokens": 44,
        "num_turns": 5,
    }
    assert result["total"] == expected
    (group,) = result["rows"]
    assert {k: group[k] for k in expected} == expected
    assert group["key"] == "e"
    assert group["cost_share"] == 100.0


def test_cost_share_and_sort_order(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row(uuid="1", engine="cheap", cost_usd=1.0),
            _row(uuid="2", engine="pricey", cost_usd=3.0),
        ],
    )
    result = _json(capsys, tmp_path, "--group-by", "engine")
    assert [r["key"] for r in result["rows"]] == ["pricey", "cheap"]
    assert [r["cost_share"] for r in result["rows"]] == [75.0, 25.0]


def test_sort_ties_break_by_count_then_key(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row(uuid="1", engine="b"),
            _row(uuid="2", engine="a"),
            _row(uuid="3", engine="c"),
            _row(uuid="4", engine="c"),
        ],
    )
    result = _json(capsys, tmp_path, "--group-by", "engine")
    assert [r["key"] for r in result["rows"]] == ["c", "a", "b"]


def test_cost_share_is_zero_when_total_cost_is_zero(tmp_path, capsys):
    _write(tmp_path, [_row(uuid="1", engine="a"), _row(uuid="2", engine="b", cost_usd=0)])
    result = _json(capsys, tmp_path, "--group-by", "engine")
    assert result["total"]["cost_usd"] == 0
    assert [r["cost_share"] for r in result["rows"]] == [0.0, 0.0]


def test_table_output_format(tmp_path, capsys):
    _write(
        tmp_path,
        [
            _row(uuid="1", engine="cheap", cost_usd=1.0),
            _row(uuid="2", engine="pricey", cost_usd=3.0, num_turns=4),
        ],
    )
    code, out, err = _run(capsys, tmp_path, "--group-by", "engine")
    assert code == 0
    assert err == ""
    lines = out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("pricey\t")
    assert "cost_share=75.0" in lines[0]
    assert "num_turns=4" in lines[0].split("\t")
    assert lines[1].startswith("cheap\t")
    assert "cost_share=25.0" in lines[1]


def test_empty_file_gives_empty_summary(tmp_path, capsys):
    _write(tmp_path, [])
    result = _json(capsys, tmp_path)
    assert result["rows"] == []
    assert result["total"]["count"] == 0
    code, out, _ = _run(capsys, tmp_path)
    assert (code, out) == (0, "")


def test_missing_file_table_mode(tmp_path, capsys):
    code, out, err = _run(capsys, tmp_path)
    assert code == 1
    assert out == ""
    assert "METRICS_NOT_FOUND" in err


def test_missing_file_json_mode(tmp_path, capsys):
    code, out, _ = _run(capsys, tmp_path, "--json")
    assert code == 1
    assert json.loads(out)["error"]["code"] == "METRICS_NOT_FOUND"


def _run_both(capsys, state_dir, *args):
    from ghdag.cli.main import main as ghdag_main

    results = []
    for entry in (lambda a: ghdag_main(["metrics", *a]), lambda a: main(a)):
        try:
            entry([str(state_dir), *args])
            code = 0
        except SystemExit as exc:
            code = exc.code or 0
        results.append((code, capsys.readouterr().out))
    return results


def test_ghdag_help_lists_metrics(capsys):
    from ghdag.cli.main import main as ghdag_main

    with pytest.raises(SystemExit):
        ghdag_main(["--help"])
    assert "metrics" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc_info:
        ghdag_main(["metrics", "--help"])
    assert exc_info.value.code == 0


@pytest.mark.parametrize("flags", [(), ("--json",), ("--group-by", "day", "--json")])
def test_ghdag_metrics_matches_module_entry(tmp_path, capsys, flags):
    _write(tmp_path, [_row(uuid="a", cost_usd=1.5, engine="claude"), _row(uuid="b", cost_usd=0.5)])
    first, second = _run_both(capsys, tmp_path, *flags)
    assert first == second and first[0] == 0 and first[1]


def test_ghdag_metrics_missing_file_matches_module_entry(tmp_path, capsys):
    first, second = _run_both(capsys, tmp_path, "--json")
    assert first == second and first[0] == 1
