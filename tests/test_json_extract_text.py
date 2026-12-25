"""Tests for ghdag.llm.json_extract.extract_json_text."""

from __future__ import annotations

import json

import pytest

from ghdag.core.exceptions import LLMParseError
from ghdag.llm.json_extract import extract_json_text


def test_leftmost_object_with_surrounding_prose():
    text = 'Here you go: {"a": 1} and later {"b": 2} done.'
    assert extract_json_text(text) == '{"a": 1}'


def test_leftmost_array_with_surrounding_prose():
    assert extract_json_text("result -> [1, 2, 3] <- end") == "[1, 2, 3]"


def test_nested_value_returned_whole():
    text = 'x {"a": [1, {"b": 2}], "c": {}} y'
    assert extract_json_text(text) == '{"a": [1, {"b": 2}], "c": {}}'


def test_fenced_block_preferred_over_prose_json():
    text = 'prose {"p": 1}\n```json\n{"f": 2}\n```\n'
    assert extract_json_text(text) == '{"f": 2}'


def test_last_fenced_block_wins():
    text = '```json\n{"one": 1}\n```\ntext\n```json\n{"two": 2}\n```\n'
    assert extract_json_text(text) == '{"two": 2}'


def test_unparseable_fence_is_skipped():
    text = '```json\n{"good": 1}\n```\n```\nnot json at all\n```\n'
    assert extract_json_text(text) == '{"good": 1}'


def test_empty_fence_is_skipped_and_prose_json_used():
    text = 'before {"p": 1}\n```\n\n```\n'
    assert extract_json_text(text) == '{"p": 1}'


def test_unclosed_fence_falls_back_to_prose_json():
    assert extract_json_text('```json\n{"a": 1}') == '{"a": 1}'


def test_fence_without_newline_is_ignored():
    assert extract_json_text('see ``` {"a": 1}') == '{"a": 1}'


def test_brackets_inside_strings_do_not_cut_value():
    text = 'go {"s": "}]{[ not closing"} end'
    assert extract_json_text(text) == '{"s": "}]{[ not closing"}'


def test_escaped_quote_inside_string():
    text = r'go {"s": "he said \"}\" ok", "t": "\\"} end'
    out = extract_json_text(text)
    assert out == r'{"s": "he said \"}\" ok", "t": "\\"}'
    assert json.loads(out)["t"] == "\\"


def test_mismatched_run_is_skipped_for_next_candidate():
    assert extract_json_text('x {] y {"a": 1}') == '{"a": 1}'


def test_balanced_but_non_json_run_is_skipped():
    assert extract_json_text("{not json} then [1, 2]") == "[1, 2]"


def test_unclosed_value_before_valid_one():
    assert extract_json_text('{"a": [1, 2 then {"b": 1}') == '{"b": 1}'


@pytest.mark.parametrize("text", ["", "   ", "\n\t \n"])
def test_empty_and_whitespace_raise_empty(text):
    with pytest.raises(LLMParseError) as ei:
        extract_json_text(text)
    assert ei.value.reason == "empty"


@pytest.mark.parametrize("text", ["no json here", '{"a": 1', "[1, 2", "{]"])
def test_no_json_or_unclosed_raises(text):
    with pytest.raises(LLMParseError) as ei:
        extract_json_text(text)
    assert ei.value.reason != "empty"


@pytest.mark.parametrize(
    ("text", "expected"),
    [("  42  \n", "42"), ("true", "true"), ('"s"', '"s"'), ("null", "null")],
)
def test_bare_scalar_returned_stripped(text, expected):
    assert extract_json_text(text) == expected
