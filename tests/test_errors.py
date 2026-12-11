import sqlite3
from types import SimpleNamespace

import pytest

from epimone.errors import (
    ErrorKind,
    classify_error,
    is_duplicate_error,
    is_integrity_error,
    is_retryable_error,
)


class PostgresError(Exception):
    def __init__(self, sqlstate):
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (PostgresError("23505"), ErrorKind.DUPLICATE),
        (PostgresError("23503"), ErrorKind.INTEGRITY),
        (PostgresError("40001"), ErrorKind.RETRYABLE),
        (PostgresError("40P01"), ErrorKind.RETRYABLE),
        (PostgresError("42601"), ErrorKind.OTHER),
        (Exception(1062, "duplicate"), ErrorKind.DUPLICATE),
        (Exception(1586, "duplicate with key name"), ErrorKind.DUPLICATE),
        (Exception(SimpleNamespace(errno=1062)), ErrorKind.DUPLICATE),
        (Exception(1452, "foreign key"), ErrorKind.INTEGRITY),
        (Exception(1216, "foreign key"), ErrorKind.INTEGRITY),
        (Exception(1213, "deadlock"), ErrorKind.RETRYABLE),
        (Exception(1205, "lock wait"), ErrorKind.RETRYABLE),
        (Exception(SimpleNamespace(code=1)), ErrorKind.DUPLICATE),
        (Exception("ORA-00001: unique constraint"), ErrorKind.DUPLICATE),
        (Exception(SimpleNamespace(code=2291)), ErrorKind.INTEGRITY),
        (Exception(SimpleNamespace(code=1438)), ErrorKind.INTEGRITY),
        (Exception(SimpleNamespace(code=60)), ErrorKind.RETRYABLE),
        (Exception("ORA-00942: table or view does not exist"), ErrorKind.OTHER),
        (Exception("[IBM][CLI Driver] SQL0803N  SQLSTATE=23505"), ErrorKind.DUPLICATE),
        (Exception("[IBM][CLI Driver] SQL0803N"), ErrorKind.DUPLICATE),
        (Exception("[IBM][CLI Driver] SQLSTATE=23502"), ErrorKind.INTEGRITY),
        (
            Exception(
                '[IBM][CLI Driver][DB2] SQL0545N constraint "T.SQLSTATE=23505". '
                "SQLSTATE=23513 SQLCODE=-545"
            ),
            ErrorKind.INTEGRITY,
        ),
        (Exception('[IBM][CLI Driver] SQL0204N "SQL0803N"'), ErrorKind.OTHER),
        (Exception("[IBM][CLI Driver] SQL0911N SQLSTATE=40001"), ErrorKind.RETRYABLE),
        (Exception("unexpected diagnostic 1062"), ErrorKind.OTHER),
        (Exception(), ErrorKind.OTHER),
    ],
)
def test_driver_diagnostics(exc, kind):
    assert classify_error(exc) is kind
    assert is_duplicate_error(exc) is (kind is ErrorKind.DUPLICATE)
    assert is_integrity_error(exc) is (
        kind in {ErrorKind.DUPLICATE, ErrorKind.INTEGRITY}
    )
    assert is_retryable_error(exc) is (kind is ErrorKind.RETRYABLE)


def test_real_sqlite_unique_not_null_and_lock_codes(tmp_path):
    from contextlib import closing

    path = tmp_path / "errors.sqlite"
    with (
        closing(sqlite3.connect(path)) as conn,
        closing(sqlite3.connect(path, timeout=0)) as peer,
    ):
        conn.execute(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, value TEXT NOT NULL UNIQUE)"
        )
        conn.execute("INSERT INTO t VALUES (1, 'taken')")
        for values, kind in [
            ((1, "new"), ErrorKind.DUPLICATE),
            ((2, "taken"), ErrorKind.DUPLICATE),
            ((2, None), ErrorKind.INTEGRITY),
        ]:
            with pytest.raises(sqlite3.IntegrityError) as caught:
                conn.execute("INSERT INTO t VALUES (?, ?)", values)
            assert classify_error(caught.value) is kind
        with pytest.raises(sqlite3.OperationalError) as caught:
            peer.execute("INSERT INTO t VALUES (3, 'next')")
        assert is_retryable_error(caught.value)


def test_native_diagnostic_takes_precedence_over_identifiers():
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(
            'CREATE TABLE t (x INTEGER CONSTRAINT "SQLSTATE=23505" CHECK(x > 0))'
        )
        with pytest.raises(sqlite3.IntegrityError) as caught:
            conn.execute("INSERT INTO t VALUES (-1)")
        assert classify_error(caught.value) is ErrorKind.INTEGRITY
        with pytest.raises(sqlite3.OperationalError) as missing:
            conn.execute('SELECT * FROM "ORA-00001"')
        assert classify_error(missing.value) is ErrorKind.OTHER
    exc = PostgresError("22P02")
    exc.args = ('invalid input syntax for type integer: "ORA-00001"',)
    assert classify_error(exc) is ErrorKind.OTHER
    assert is_duplicate_error(Exception("SQLCODE=-803"))
    assert not is_duplicate_error(RuntimeError('bad table "ORA-00001"'))


def test_unrecognized_code_preserves_driver_integrity_class():
    class IntegrityError(Exception):
        pass

    # Message text may quote data and cannot upgrade an unknown driver code to duplicate.
    exc = IntegrityError(9999, "invalid value 'duplicate key'")
    assert classify_error(exc) is ErrorKind.INTEGRITY
    exc = PostgresError("23503")
    exc.errno = 9999
    assert classify_error(exc) is ErrorKind.INTEGRITY
