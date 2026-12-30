"""Numeric options reject out-of-range and non-finite values with CLI_USAGE."""

import logging

import pytest

from ghdag.cli.argtypes import number_at_least
from ghdag.cli.main import _build_parser, main

# (subcommand argv prefix, flag, dest, kind, minimum, below)
OPTIONS = [
    (["watch", "wf"], "--interval-sec", "interval", float, 0.01, "0.009"),
    (["ui"], "--interval-sec", "interval", float, 0.01, "0.009"),
    (["ui"], "--max-visible", "max_visible", int, 1, "0"),
    (["llm", "hi"], "--timeout-sec", "timeout", int, 1, "0"),
    (["quota", "probe", "claude"], "--timeout", "timeout", int, 1, "0"),
    (["cleanup", "repo"], "--cutoff-days", "cutoff_days", int, 0, "-1"),
    (["cleanup", "repo"], "--orphan-days", "orphan_days", int, 0, "-1"),
    (["audit-query", "--burst-detect"], "--window-sec", "window_sec", float, 0.01, "0.009"),
    (["audit-query", "--burst-detect"], "--threshold", "threshold", int, 1, "0"),
]
IDS = [f"{' '.join(o[0][:2])}{o[1]}" for o in OPTIONS]


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _bad_values(kind, below):
    values = [below, "abc"]
    if kind is float:
        values += ["nan", "inf", "-inf"]
    else:
        values += ["1.5"]
    return values


def _cases(kind_filter=None):
    for opt, id_ in zip(OPTIONS, IDS):
        yield pytest.param(*opt, id=id_)


@pytest.mark.parametrize("prefix,flag,dest,kind,minimum,below", list(_cases()))
def test_out_of_range_rejected(prefix, flag, dest, kind, minimum, below, capsys):
    for value in _bad_values(kind, below):
        with pytest.raises(SystemExit) as exc_info:
            main([*prefix, flag, value])
        assert exc_info.value.code == 2, value
        err = capsys.readouterr().err
        assert "error[CLI_USAGE]:" in err, value
        assert "Traceback" not in err


@pytest.mark.parametrize("prefix,flag,dest,kind,minimum,below", list(_cases()))
def test_boundary_parses(prefix, flag, dest, kind, minimum, below):
    parser = _build_parser()
    ns = parser.parse_args([*prefix, flag, str(minimum)])
    value = getattr(ns, dest)
    assert value == minimum
    assert isinstance(value, kind)


def test_converter_direct():
    import argparse

    conv = number_at_least(float, 1)
    assert conv("1") == 1.0
    for bad in ("0.5", "nan", "inf", "x"):
        with pytest.raises(argparse.ArgumentTypeError):
            conv(bad)
