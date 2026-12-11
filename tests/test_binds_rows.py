"""Oracle/Db2 bind and row cases from Hive and MNEMOS."""

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from epimone import binds


class AsyncLOB:
    def __init__(self, value):
        self.value = value

    async def read(self):
        return self.value


class SyncLOB:
    def __init__(self, value):
        self.value = value

    def read(self):
        return self.value


# Hive tests/test_perf_native_json.py
@pytest.mark.parametrize(
    "value", [{}, [], {"nested": [1, True, None, "hello", {"x": 3.5}]}, [1, 2]]
)
def test_oracle_native_fast_path_skips_codec(value):
    with patch("epimone.binds.json.dumps", side_effect=AssertionError("encoded")):
        row = asyncio.run(binds.normalize_oracle_row((value,), preserve_json=True))
    assert row[0] is value


@pytest.mark.parametrize(
    ("value", "wire"),
    [
        (
            {"d": Decimal("1.25"), "whole": Decimal(2), "time": datetime(2026, 1, 1)},
            '{"d":1.25,"whole":2,"time":"2026-01-01T00:00:00"}',
        ),
        (
            {"bytes": b"hello", "uuid": b"0123456789abcdef"},
            '{"bytes":"hello","uuid":"30313233-3435-3637-3839-616263646566"}',
        ),
        ({1: "integer key", "tuple": (1, 2)}, '{"1":"integer key","tuple":[1,2]}'),
        ({"wide": 2**80}, '{"wide":1208925819614629174706176}'),
    ],
)
def test_oracle_special_values_fall_back_to_codec(value, wire):
    assert asyncio.run(binds.normalize_oracle_row((value,))) == (wire,)
    assert asyncio.run(binds.normalize_oracle_row((value,), preserve_json=True)) == (
        wire,
    )


def test_oracle_legacy_rows_and_lobs():
    assert asyncio.run(binds.normalize_oracle_row(({}, AsyncLOB('{"lob":true}')))) == (
        "{}",
        '{"lob":true}',
    )
    assert asyncio.run(binds.normalize_oracle_row(([], None))) == ("[]", None)
    assert asyncio.run(binds.normalize_oracle_row(None)) is None


# MNEMOS tests/test_worker_lifecycle_ops_lobs.py, exercised at the row boundary.
@pytest.mark.parametrize(
    ("row", "content", "metadata"),
    [
        (
            (
                "m1",
                AsyncLOB("the only copy of this memory"),
                AsyncLOB('{"k": 1}'),
                datetime(2026, 1, 2, tzinfo=UTC),
            ),
            "the only copy of this memory",
            '{"k": 1}',
        ),
        (("m2", SyncLOB("payload"), SyncLOB("{}"), None), "payload", "{}"),
    ],
)
def test_materialize_row(row, content, metadata):
    cursor = SimpleNamespace(
        description=[("ID",), ("CONTENT",), ("METADATA",), ("CREATED",)]
    )
    assert asyncio.run(binds.row_to_dict(cursor, row)) == {
        "id": row[0],
        "content": content,
        "metadata": metadata,
        "created": row[3],
    }
    assert asyncio.run(binds.row_to_dict(cursor, None)) is None


@pytest.mark.parametrize("lob_type", [AsyncLOB, SyncLOB])
def test_materialized_json_binds_round_trip(lob_type):
    # Payloads from MNEMOS tests/persistence/test_{oracle,db2}_oauth_sessions_consultations.py.
    metadata = {"ip": "127.0.0.1"}
    payload = {"provider": "github"}
    cursor = SimpleNamespace(description=[("METADATA",), ("PAYLOAD",)])
    row = (
        lob_type(binds.oracle_json_text(metadata, {})),
        lob_type(binds.oracle_json_text(payload, {})),
    )
    fetched = asyncio.run(binds.row_to_dict(cursor, row))
    assert binds.oracle_json_value(fetched["metadata"], {}) == metadata
    assert binds.oracle_json_value(fetched["payload"], {}) == payload


@pytest.mark.parametrize("async_fetch", [True, False])
def test_fetch_all_materializes_every_lob(async_fetch):
    rows = [
        ("m1", AsyncLOB("first"), AsyncLOB('{"a": 1}'), None),
        ("m2", AsyncLOB("second"), AsyncLOB('{"a": 2}'), None),
    ]

    async def fetch():
        return rows

    cursor = SimpleNamespace(
        description=[("ID",), ("CONTENT",), ("METADATA",), ("CREATED",)],
        fetchall=fetch if async_fetch else lambda: rows,
    )
    assert asyncio.run(binds.fetch_all_dicts(cursor)) == [
        {"id": "m1", "content": "first", "metadata": '{"a": 1}', "created": None},
        {"id": "m2", "content": "second", "metadata": '{"a": 2}', "created": None},
    ]


def test_db2_rows_materialize_async_lobs():
    row = ("m1", AsyncLOB("db2 payload"), AsyncLOB("{}"), None)
    assert asyncio.run(binds.normalize_db2_row(row)) == (
        "m1",
        "db2 payload",
        "{}",
        None,
    )


def test_db2_blocking_read_runs_off_event_loop():
    main = threading.get_ident()

    class Lob:
        def read(self):
            assert threading.get_ident() != main
            return b"\xff"

    assert asyncio.run(binds.normalize_db2_row((Lob(),))) == (b"\xff",)
    assert asyncio.run(binds.normalize_db2_row(None)) is None


@pytest.mark.parametrize(
    ("normalize", "lob_type"),
    [(binds.normalize_oracle_row, AsyncLOB), (binds.normalize_db2_row, SyncLOB)],
)
def test_blob_bytes_are_returned_verbatim(normalize, lob_type):
    # The drivers also return bare 16-byte columns. A BLOB read keeps its bytes.
    data = bytes(range(16))
    assert asyncio.run(normalize((lob_type(data),))) == (data,)


def test_scalar_and_nested_values_follow_driver_rules():
    raw = b"0123456789abcdef"
    uuid_text = "30313233-3435-3637-3839-616263646566"
    naive = datetime(1970, 1, 1)
    aware = datetime(1970, 1, 1, 1, tzinfo=timezone(timedelta(hours=1)))
    row = (raw, b"\xff", naive, aware, Decimal("1.5"), Decimal(2))
    assert asyncio.run(binds.normalize_oracle_row(row)) == (
        uuid_text,
        b"\xff",
        0.0,
        0.0,
        1.5,
        2,
    )
    assert asyncio.run(binds.normalize_db2_row(row)) == (
        raw.decode(),
        "�",
        0.0,
        0.0,
        1.5,
        2,
    )
    (encoded,) = asyncio.run(binds.normalize_db2_row((list(row),)))
    assert json.loads(encoded) == [
        raw.decode(),
        "�",
        "1970-01-01T00:00:00",
        "1970-01-01T01:00:00+01:00",
        1.5,
        2,
    ]


def test_oracle_sets_named_clob_bind_types(monkeypatch):
    driver = Mock()
    gate = Mock(return_value=driver)
    monkeypatch.setattr(binds, "require_driver", gate)
    cursor = Mock()
    binds.set_clob_inputs(cursor, "oracle", "payload", "details")
    gate.assert_called_once_with("oracle")
    cursor.setinputsizes.assert_called_once_with(
        payload=driver.DB_TYPE_CLOB, details=driver.DB_TYPE_CLOB
    )


def test_db2_binds_strings_directly(monkeypatch):
    monkeypatch.setattr(
        binds, "require_driver", Mock(side_effect=AssertionError("driver imported"))
    )
    binds.set_clob_inputs(object(), "db2", "payload")
    with pytest.raises(ValueError, match="CLOB"):
        binds.set_clob_inputs(object(), "sqlite", "payload")
