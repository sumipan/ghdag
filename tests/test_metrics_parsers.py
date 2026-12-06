"""G7: parse_engine_model unit tests."""

from __future__ import annotations

import pytest

from ghdag.metrics.parsers import parse_engine_model


@pytest.mark.parametrize("command,expected", [
    ('claude -p "hello" --model claude-opus-4-6', ("claude", "claude-opus-4-6")),
    ('claude -p "hello"', ("claude", None)),
    ('gemini --model gemini-3.1-flash -p "hello"', ("gemini", "gemini-3.1-flash")),
    # cursor CLI was renamed to agent, so a cursor command yields (None, None)
    ('cursor --model claude-sonnet-4-6 -p "hello"', (None, None)),
])
def test_parse_engine_model_normal(command, expected):
    assert parse_engine_model(command) == expected


@pytest.mark.parametrize("command,expected", [
    # bash became the shell CLI, so it returns ("shell", None)
    ('bash -c "echo test"', ("shell", None)),
    ('python script.py', (None, None)),
    ('', (None, None)),
    ('claude --model', ("claude", None)),
    ("claude 'unclosed quote", (None, None)),
])
def test_parse_engine_model_edge_cases(command, expected):
    assert parse_engine_model(command) == expected
