"""PostgreSQL backend pieces that need no server, plus server checks when a DSN is configured."""

from __future__ import annotations

import asyncio
import os

import pytest

from epimone.postgres_backend import (
    CONTROL,
    READ,
    READ_LOCKING,
    WRITE,
    PostgresBackend,
    PostgresTransaction,
    StatementHooks,
    classify_statement,
    type_null_checks,
)


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("SELECT 1", READ),
        ("  select * from t", READ),
        ("SELECT id FROM t FOR UPDATE", READ_LOCKING),
        ("WITH i AS (INSERT INTO t VALUES (1) RETURNING id) SELECT id FROM i", READ_LOCKING),
        ("WITH c AS (SELECT 1) SELECT * FROM c", READ),
        ("SAVEPOINT s1", CONTROL),
        ("ROLLBACK TO SAVEPOINT s1", CONTROL),
        ("SET LOCAL x = 1", CONTROL),
        ("UPDATE t SET v = 1", WRITE),
        ("INSERT INTO t VALUES (1)", WRITE),
    ],
)
def test_classify_statement(sql, kind):
    assert classify_statement(sql) == kind


def test_null_checks_are_typed_from_the_bound_value():
    sql = "UPDATE t SET a = $1 WHERE b IS NOT NULL AND $2 IS NULL AND $3 IS NOT NULL AND $4 IS NULL"
    out = type_null_checks(sql, (1, None, 1.5, True))
    assert "$2::text IS NULL" in out
    assert "$3::double precision IS NOT NULL" in out
    assert "$4::boolean IS NULL" in out
    assert "$1 " in out


class _FakeTransaction:
    def __init__(self):
        self.events = []

    async def start(self):
        self.events.append("start")

    async def commit(self):
        self.events.append("commit")

    async def rollback(self):
        self.events.append("rollback")


class _FakeConn:
    def __init__(self, fail=None):
        self.tx = _FakeTransaction()
        self.sql = []
        self.terminated = False
        self.fail = fail

    def transaction(self):
        return self.tx

    async def fetch(self, sql, *args):
        self.sql.append((sql, args))
        if self.fail:
            raise self.fail
        return [(1,)]

    async def execute(self, sql, *args):
        self.sql.append((sql, args))
        return "UPDATE 3" if sql.startswith("UPDATE") else "INSERT 0 1"

    async def executemany(self, sql, seq):
        self.sql.append((sql, list(seq)))

    def terminate(self):
        self.terminated = True


def run(awaitable):
    async def go():
        return await awaitable

    return asyncio.run(go())


def test_statements_are_translated_and_rowcount_comes_from_the_command_tag():
    conn = _FakeConn()
    tx = PostgresTransaction(conn)
    cur = run(tx.execute("UPDATE t SET v = ? WHERE id = ?", ("x", 1)))
    assert conn.sql[0][0] == "UPDATE t SET v = $1 WHERE id = $2"
    assert cur.rowcount == 3
    cur = run(tx.execute("SELECT id FROM t WHERE id = ?", (1,)))
    assert cur.rowcount == 1
    assert conn.tx.events == ["start"]


def test_the_rewrite_hook_runs_before_translation():
    conn = _FakeConn()
    tx = PostgresTransaction(conn, rewrite=lambda sql: sql.replace("OLD", "new"))
    run(tx.execute("SELECT OLD(?)", (1,)))
    assert conn.sql[0][0] == "SELECT new($1)"


def test_hooks_see_every_statement_and_the_end_of_the_transaction():
    seen = []

    class Hooks(StatementHooks):
        def statement(self, sql, kind):
            seen.append((sql.split()[0], kind))

        def transaction_ended(self):
            seen.append(("end", None))

    conn = _FakeConn()
    tx = PostgresTransaction(conn, hooks=Hooks())

    async def go():
        await tx.execute("SAVEPOINT s")
        await tx.execute("UPDATE t SET v = 1")
        await tx.commit()

    run(go())
    assert seen == [("SAVEPOINT", CONTROL), ("UPDATE", WRITE), ("end", None)]


def test_a_fatal_driver_error_discards_the_connection():
    conn = _FakeConn(fail=ConnectionResetError("gone"))
    tx = PostgresTransaction(conn, fatal_errors=(ConnectionResetError,))
    with pytest.raises(ConnectionResetError):
        run(tx.execute("SELECT 1"))
    assert tx.discarded and conn.terminated
    with pytest.raises(ConnectionError):
        run(tx.execute("SELECT 1"))


def test_executescript_splits_statements_and_keeps_dollar_bodies_whole():
    conn = _FakeConn()
    tx = PostgresTransaction(conn)
    script = "-- a; comment\nCREATE TABLE a (x int);\nDO $$ BEGIN PERFORM 1; END $$;\nCREATE TABLE b (y int)"
    run(tx.executescript(script))
    statements = [s for s, _ in conn.sql]
    assert len(statements) == 3
    assert statements[1].startswith("DO $$") and statements[1].endswith("$$")


def test_a_rollback_without_a_transaction_does_nothing():
    conn = _FakeConn()
    tx = PostgresTransaction(conn)
    run(tx.rollback())
    assert conn.tx.events == []


@pytest.mark.skipif(not os.environ.get("EPIMONE_TEST_POSTGRES_DSN"), reason="needs EPIMONE_TEST_POSTGRES_DSN")
def test_pool_is_rebuilt_for_a_new_event_loop():
    backend = PostgresBackend(os.environ["EPIMONE_TEST_POSTGRES_DSN"], max_size=2)

    async def one(close):
        try:
            async with backend.connection() as tx, tx.execute("select 1") as cur:
                return (await cur.fetchone())[0]
        finally:
            if close:
                await backend.close()

    # The first loop ends with its pool still open; the second loop must build its own, then close it.
    assert asyncio.run(one(False)) == 1
    assert asyncio.run(one(True)) == 1


def test_borrow_connection_releases_and_terminates_on_fatal_errors():
    from epimone.postgres_backend import borrow_connection

    class Pool:
        def __init__(self):
            self.released = []

        async def acquire(self, timeout=None):
            return conn

        async def release(self, c, timeout=None):
            self.released.append(c)

    conn = _FakeConn()
    pool = Pool()

    async def ok():
        async with borrow_connection(pool, fatal_errors=(ConnectionResetError,)) as c:
            assert c is conn

    run(ok())
    assert pool.released == [conn] and not conn.terminated

    async def fatal():
        async with borrow_connection(pool, fatal_errors=(ConnectionResetError,)):
            raise ConnectionResetError("gone")

    with pytest.raises(ConnectionResetError):
        run(fatal())
    assert conn.terminated and pool.released == [conn, conn]

    conn.terminated = False

    async def other():
        async with borrow_connection(pool, fatal_errors=(ConnectionResetError,)):
            raise ValueError("app error")

    with pytest.raises(ValueError):
        run(other())
    assert not conn.terminated


def test_a_failed_release_terminates_instead_of_raising():
    from epimone.postgres_backend import borrow_connection

    class Pool:
        async def acquire(self, timeout=None):
            return conn

        async def release(self, c, timeout=None):
            raise RuntimeError("release broke")

    conn = _FakeConn()

    async def go():
        async with borrow_connection(Pool(), fatal_errors=()):
            pass

    run(go())
    assert conn.terminated


def test_borrow_connection_accepts_a_pool_that_only_offers_async_with():
    from epimone.postgres_backend import borrow_connection

    events = []
    conn = _FakeConn()

    class Ctx:
        async def __aenter__(self):
            events.append("enter")
            return conn

        async def __aexit__(self, *exc):
            events.append("exit")

    class Pool:
        def acquire(self):
            return Ctx()

    async def fatal():
        async with borrow_connection(Pool(), fatal_errors=(ConnectionResetError,)):
            raise ConnectionResetError("gone")

    with pytest.raises(ConnectionResetError):
        run(fatal())
    assert events == ["enter", "exit"] and conn.terminated

    async def ok():
        async with borrow_connection(Pool(), fatal_errors=()) as c:
            assert c is conn

    run(ok())
    assert events[-2:] == ["enter", "exit"]


def test_borrow_connection_can_leave_release_to_the_pool_context_manager():
    from epimone.postgres_backend import borrow_connection

    events = []
    conn = _FakeConn()

    class Ctx:
        async def __aenter__(self):
            events.append("enter")
            return conn

        async def __aexit__(self, *exc):
            events.append("exit")

        def __await__(self):
            async def conn_only():
                events.append("awaited")
                return conn

            return conn_only().__await__()

    class Pool:
        def acquire(self):
            return Ctx()

        async def release(self, c, timeout=None):
            events.append("release")

    async def go(bounded):
        async with borrow_connection(Pool(), bounded_release=bounded, fatal_errors=()):
            pass

    run(go(False))
    assert events == ["enter", "exit"]
    events.clear()
    run(go(True))
    assert events == ["awaited", "release"]
