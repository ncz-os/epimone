"""MNEMOS tests/test_oracle_json{,_value}_20261107.py golden codec cases."""

import math

import pytest

from epimone.binds import coerce_json, coerce_text, oracle_json_list_text
from epimone.binds import oracle_json_text as encode
from epimone.binds import oracle_json_value as decode


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"a": 1, "b": [1, 2]}, '{"a":1,"b":[1,2]}'),
        ([1, 2], "[1,2]"),
        ("x", '"x"'),
        ({"b": 1, "a": 2}, '{"b":1,"a":2}'),
        (None, "null"),
        ("", '""'),
        ("héllo", '"h\\u00e9llo"'),
        ((1, 2), "[1,2]"),
        ("null", '"null"'),
    ],
)
def test_json_text(value, expected):
    assert encode(value) == expected


def test_json_text_uses_default_for_none():
    assert encode(None, []) == "[]"
    assert encode(None, {"k": None}) == '{"k":null}'


@pytest.mark.parametrize("value", [{1, 2}, object()])
def test_json_text_unserializable(value):
    with pytest.raises(TypeError):
        encode(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('{"a":1}', {"a": 1}),
        ('{"a": 1}', {"a": 1}),
        ("[1,2]", [1, 2]),
        ("123", 123),
        ("null", None),
        ("false", False),
        ("true", True),
        (None, None),
        ("", None),
        (b'{"a":1}', {"a": 1}),
        (b'["a"]', ["a"]),
        ('"hi"', "hi"),
        ("5", 5),
        (5, 5),
        (1.5, 1.5),
        (123, 123),
        (True, None),
        (False, None),
        (0, 0),
        ("hello", None),
        ('{"a":[1,2]}', {"a": [1, 2]}),
        ("Infinity", float("inf")),
        ("-Infinity", float("-inf")),
    ],
)
def test_json_value(value, expected):
    actual = decode(value)
    assert actual == expected
    assert type(actual) is type(expected)


@pytest.mark.parametrize(
    "value",
    [None, "", "{", "not json", "undefined", "'single'", False, bytearray(b'{"a":1}')],
)
def test_json_value_default(value):
    assert decode(value, "fallback") == "fallback"


def test_json_value_retains_default_identity():
    sentinel = object()
    assert decode("hello", sentinel) is sentinel


@pytest.mark.parametrize("value", [{"a": 1}, [1, 2]])
def test_json_value_retains_container_identity(value):
    assert decode(value) is value
    assert coerce_json(value) is value


def test_json_value_nan():
    assert math.isnan(decode("NaN"))


def test_json_value_invalid_utf8():
    with pytest.raises(UnicodeDecodeError):
        decode(b"\xff")


def test_json_round_trip():
    text = '{"a":1,"b":[1,2]}'
    assert encode(decode(text)) == text
    assert encode(decode('{"a": 1}')) == '{"a":1}'


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("[1, 2]", "[1,2]"),
        (["a"], '["a"]'),
        ('{"a":1}', "[]"),
        (None, "[]"),
        ("bad", "[]"),
    ],
)
def test_json_list_text(value, expected):
    assert oracle_json_list_text(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("hello", "hello"),
        (b"hello", "hello"),
        (b"\xff", "�"),
        (memoryview(b"text"), "text"),
        (bytearray(b"text"), "text"),
        (5, "5"),
    ],
)
def test_materialized_text(value, expected):
    assert coerce_text(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (b'{"a":[1,2]}', {"a": [1, 2]}),
        ("bad", "bad"),
        (bytearray(b"[1]"), [1]),
        (b"\xff", "�"),
        (5, 5),
    ],
)
def test_materialized_json_retains_malformed_text(value, expected):
    assert coerce_json(value) == expected
