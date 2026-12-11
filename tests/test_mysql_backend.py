"""MySQL backend pieces that need no server, plus server checks when a DSN is configured."""

from __future__ import annotations

import asyncio
import functools
import os

import pytest

from epimone.backends import DriverUnavailableError
from epimone.connection import NestableTransaction, Transaction
from epimone.mysql_backend import ISOLATION, MySqlBackend, MySqlTransaction, translate


def sync(fn):
    """Run an async test without a plugin; pytest still sees a plain function with its fixtures."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def test_translate_converts_placeholders_and_upserts():
    assert translate("SELECT * FROM t WHERE a = ? AND b = ?") == "SELECT * FROM t WHERE a = %s AND b = %s"
    # The MySQL translator escapes literal percents and converts every ``?``, quotes included
    # (the pinned behavior in tests/test_dialect_backends.py).
    assert translate("SELECT '?', '10%', ?") == "SELECT '%s', '10%%', %s"
    assert (
        translate("INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a) DO UPDATE SET b = excluded.b")
        == "INSERT INTO t (a, b) VALUES (%s, %s) ON DUPLICATE KEY UPDATE b = VALUES(b)"
    )


class _FakeCursor:
    """An aiomysql cursor double: execute/executemany/close are awaited; the fetches return futures."""

    def __init__(self, conn):
        self._conn = conn
        self.rowcount = 0
        self.lastrowid = None
        self._rows = []
        self._i = 0

    async def execute(self, sql, params=None):
        self._conn.sql.append((sql, params))
        self.rowcount = 3 if sql.upper().startswith("UPDATE") else 1

    async def executemany(self, sql, seq):
        self._conn.sql.append((sql, list(seq)))
        self.rowcount = len(seq)

    def fetchone(self):
        return _Await(self._one())

    def fetchall(self):
        return _Await(self._all())

    def _one(self):
        if self._i >= len(self._rows):
            return None
        row = self._rows[self._i]
        self._i += 1
        return row

    def _all(self):
        rows = self._rows[self._i :]
        self._i = len(self._rows)
        return rows

    async def close(self):
        self._conn.closed.append(self)


class _FakeConnection:
    """An aiomysql connection double. cursor() hands back an awaitable, like the driver's future."""

    def __init__(self, rows=()):
        self.sql: list = []
        self.closed: list = []
        self.committed = 0
        self.rolled_back = 0
        self.ensure_closed_called = 0
        self._cursor = _FakeCursor(self)
        self._cursor._rows = list(rows)

    def cursor(self):
        return _Await(self._cursor)

    async def begin(self):
        self.sql.append(("BEGIN", None))

    async def commit(self):
        self.committed += 1

    async def rollback(self):
        self.rolled_back += 1

    async def ensure_closed(self):
        self.ensure_closed_called += 1

    def close(self):
        self.closed.append("socket")


class _Await:
    """Awaitable wrapper for a value the driver would hand back from a future."""

    def __init__(self, value):
        self._value = value

    def __await__(self):
        async def resolve():
            return self._value

        return resolve().__await__()


def run(awaitable):
    async def go():
        return await awaitable

    return asyncio.run(go())


def test_the_transaction_satisfies_the_protocols():
    tx = MySqlTransaction(_FakeConnection())
    assert isinstance(tx, Transaction)
    assert isinstance(tx, NestableTransaction)


def test_execute_begins_once_and_translates_every_statement():
    conn = _FakeConnection()
    tx = MySqlTransaction(conn)
    cur = run(tx.execute("UPDATE t SET v = ? WHERE id = ?", ("x", 1)))
    assert cur.rowcount == 3
    assert conn.sql[0] == ("BEGIN", None)
    assert conn.sql[1] == ("UPDATE t SET v = %s WHERE id = %s", ("x", 1))
    run(tx.execute("SELECT id FROM t"))
    assert [sql for sql, _ in conn.sql].count("BEGIN") == 1


def test_execute_is_awaitable_and_an_async_context():
    conn = _FakeConnection(rows=[("a",)])
    tx = MySqlTransaction(conn)

    async def go():
        cur = await tx.execute("SELECT v FROM t")
        assert await cur.fetchone() == ("a",)
        # The driver cursor is drained by fetchone; a second statement gets fresh rows.
        conn._cursor._rows = [("b",)]
        conn._cursor._i = 0
        async with tx.execute("SELECT v FROM t") as cur:
            assert await cur.fetchall() == [("b",)]

    run(go())


def test_executemany_translates_and_runs_one_batch():
    conn = _FakeConnection()
    tx = MySqlTransaction(conn)
    cur = run(tx.executemany("INSERT INTO t (a) VALUES (?)", [(1,), (2,)]))
    assert cur.rowcount == 2
    assert conn.sql[-1] == ("INSERT INTO t (a) VALUES (%s)", [(1,), (2,)])


def test_executescript_splits_statements_without_touching_the_dialect():
    conn = _FakeConnection()
    tx = MySqlTransaction(conn)
    script = "-- a; comment\nCREATE TABLE a (x int);\nCREATE TABLE b (y int)"
    run(tx.executescript(script))
    # The splitter keeps leading comments on the statement they head (Hive's behavior),
    # and the semicolon inside the comment never cuts the statement.
    statements = [sql for sql, _ in conn.sql if sql != "BEGIN"]
    assert statements == ["-- a; comment\nCREATE TABLE a (x int)", "CREATE TABLE b (y int)"]


def test_commit_and_rollback_reopen_a_transaction():
    conn = _FakeConnection()
    tx = MySqlTransaction(conn)
    run(tx.commit())
    assert conn.committed == 1
    assert conn.sql == [("BEGIN", None)]
    run(tx.rollback())
    assert conn.rolled_back == 1
    assert conn.sql[-1] == ("BEGIN", None)


def test_savepoint_scope_runs_the_standard_statements():
    conn = _FakeConnection()
    tx = MySqlTransaction(conn)

    async def go():
        async with tx.savepoint() as inner:
            assert inner is tx
            await tx.execute("UPDATE t SET v = 1")

    run(go())
    statements = [sql for sql, _ in conn.sql]
    assert statements.count("SAVEPOINT epimone_sp_1") == 1
    assert statements.count("RELEASE SAVEPOINT epimone_sp_1") == 1
    assert "ROLLBACK TO SAVEPOINT epimone_sp_1" not in statements


def test_a_failed_savepoint_rolls_back_to_it_and_keeps_the_outer_transaction():
    class FailingCursor(_FakeCursor):
        async def execute(self, sql, params=None):
            if sql.startswith("INSERT") and params and "dup" in str(params[0]):
                raise ValueError("duplicate")
            await super().execute(sql, params)

    conn = _FakeConnection()
    conn._cursor = FailingCursor(conn)
    tx = MySqlTransaction(conn)

    async def go():
        async with tx.savepoint():
            await tx.execute("INSERT INTO t (id) VALUES (?)", (1,))
            await tx.execute("INSERT INTO t (id) VALUES (?)", ("dup",))

    with pytest.raises(ValueError):
        run(go())
    statements = [sql for sql, _ in conn.sql]
    assert "ROLLBACK TO SAVEPOINT epimone_sp_1" in statements
    assert "RELEASE SAVEPOINT epimone_sp_1" in statements


def test_raw_connection_is_the_driver_connection():
    conn = _FakeConnection()
    assert MySqlTransaction(conn).raw_connection() is conn


def test_borrowing_before_init_is_refused():
    backend = MySqlBackend("mysql://root@127.0.0.1/none", pooled=False)
    with pytest.raises(RuntimeError):
        run(backend.connection().__aenter__())


def test_a_pooled_borrow_rolls_back_and_releases_without_closing():
    class Pool:
        def __init__(self):
            self.released = []

        async def acquire(self):
            return conn

        async def release(self, c):
            self.released.append(c)

    conn = _FakeConnection()
    pool = Pool()
    backend = MySqlBackend("mysql://root@127.0.0.1/none")
    backend._ready = True

    async def go():
        # _get_pool builds the pool on the running loop; hand it the double instead.
        backend._get_pool = _const(pool)
        async with backend.connection() as tx:
            await tx.execute("SELECT 1")

    run(go())
    # The exit rollback runs exactly once, in the context manager; the return path never
    # rolls back again, and the committed-or-rolled-back connection is released, not closed.
    assert conn.rolled_back == 1
    assert conn.committed == 0
    assert pool.released == [conn]
    assert conn.ensure_closed_called == 0


def test_a_committed_borrow_is_never_rolled_back_by_the_return_path():
    class Pool:
        def __init__(self):
            self.released = []

        async def acquire(self):
            return conn

        async def release(self, c):
            self.released.append(c)

    conn = _FakeConnection()
    pool = Pool()
    backend = MySqlBackend("mysql://root@127.0.0.1/none")
    backend._ready = True

    async def go():
        backend._get_pool = _const(pool)
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("INSERT INTO t (v) VALUES (?)", (1,))

    run(go())
    # The commit is the connection's last transaction step: the return path must not undo it.
    assert conn.committed == 1
    assert conn.rolled_back == 0
    assert pool.released == [conn]
    assert conn.ensure_closed_called == 0


def test_a_failed_block_rolls_back_once_and_still_raises():
    class Pool:
        async def acquire(self):
            return conn

        async def release(self, c):
            pass

    conn = _FakeConnection()
    backend = MySqlBackend("mysql://root@127.0.0.1/none")
    backend._ready = True

    async def go():
        backend._get_pool = _const(Pool())
        with pytest.raises(ValueError):
            async with backend.connection() as tx:
                await tx.execute("INSERT INTO t (v) VALUES (?)", (1,))
                raise ValueError("boom")

    run(go())
    # One rollback owns the failed block; the return path adds none, and the connection is
    # released rather than closed.
    assert conn.rolled_back == 1
    assert conn.committed == 0


def test_a_failed_exit_commit_closes_the_connection_instead_of_releasing_it():
    class Pool:
        def __init__(self):
            self.released = []

        async def acquire(self):
            return conn

        async def release(self, c):
            self.released.append(c)

    class DeadConnection(_FakeConnection):
        async def commit(self):
            raise OSError("connection lost")

    conn = DeadConnection()
    pool = Pool()
    backend = MySqlBackend("mysql://root@127.0.0.1/none")
    backend._ready = True

    async def go():
        backend._get_pool = _const(pool)
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("INSERT INTO t (v) VALUES (?)", (1,))

    run(go())
    # A failed commit means the connection is untrustworthy: it is closed, never released.
    assert pool.released == []
    assert conn.closed == ["socket"]


def test_the_return_helper_only_releases_and_never_touches_transaction_state():
    conn = _FakeConnection()
    pool = _ReleaseRecorder()

    async def go():
        from epimone.mysql_backend import _return

        await _return(conn, pool)

    run(go())
    assert conn.rolled_back == 0
    assert conn.committed == 0
    assert pool.released == [conn]


class _ReleaseRecorder:
    def __init__(self):
        self.released = []

    async def release(self, c):
        self.released.append(c)


def test_a_committed_connection_is_released_not_discarded():
    """The pool must reuse a committed connection: the return path never inspects transaction state."""

    class StatusCheckingConnection(_FakeConnection):
        def get_transaction_status(self):
            raise AssertionError("the return path must not inspect transaction state")

    conn = StatusCheckingConnection()

    class Pool:
        def __init__(self):
            self.released = []

        async def acquire(self):
            return conn

        async def release(self, c):
            self.released.append(c)

    pool = Pool()
    backend = MySqlBackend("mysql://root@127.0.0.1/none")
    backend._ready = True

    async def go():
        backend._get_pool = _const(pool)
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("INSERT INTO t (v) VALUES (?)", (1,))

    run(go())
    # The connection went back to the pool for reuse, with its commit intact.
    assert pool.released == [conn]
    assert conn.committed == 1
    assert conn.rolled_back == 0
    assert conn.closed == []


def test_terminate_pool_closes_free_sockets_without_private_writes():
    """terminate() plus the synchronous socket close, with no mutation of private pool state."""
    from collections import deque

    from epimone.mysql_backend import _terminate_pool

    closed = []

    class FreeConn:
        def close(self):
            closed.append(self)

    class Pool:
        closed = False

        def __init__(self):
            self._free = deque([FreeConn(), FreeConn()])
            self.terminated = 0

        def terminate(self):
            self.terminated += 1
            self.closed = True

    pool = Pool()
    _terminate_pool(pool)
    assert pool.terminated == 1
    assert len(closed) == 2
    assert len(pool._free) == 0


def test_terminate_pool_tolerates_a_missing_free_deque():
    from epimone.mysql_backend import _terminate_pool

    class Pool:
        closed = False

        def terminate(self):
            self.closed = True

    pool = Pool()
    _terminate_pool(pool)  # must not raise
    assert pool.closed is True


def _const(value):
    async def get():
        return value

    return get


def test_an_unpooled_borrow_closes_the_connection():
    class Driver:
        async def connect(self, **kwargs):
            self.kwargs = kwargs
            return conn

    conn = _FakeConnection()
    driver = Driver()
    backend = MySqlBackend("mysql://root:" "pw@127.0.0.1:3306/db", pooled=False)
    backend._ready = True

    async def go():
        async with backend.connection() as tx:
            await tx.execute("SELECT 1")

    import epimone.mysql_backend as module

    original = module.require_driver
    module.require_driver = lambda name: driver
    try:
        run(go())
    finally:
        module.require_driver = original
    assert driver.kwargs["autocommit"] is False
    assert driver.kwargs["init_command"] == ISOLATION
    assert conn.ensure_closed_called == 1


def test_a_missing_driver_names_the_install_target(monkeypatch):
    import epimone.backends as backends

    def fail(_):
        raise ModuleNotFoundError("driver missing")

    monkeypatch.setattr(backends, "import_module", fail)
    with pytest.raises(DriverUnavailableError):
        run(MySqlBackend("mysql://root@127.0.0.1/none").init())


@pytest.mark.skipif(not os.environ.get("EPIMONE_TEST_MYSQL_DSN"), reason="needs EPIMONE_TEST_MYSQL_DSN")
def test_the_pool_is_built_on_init_and_closed_on_close():
    async def go():
        backend = MySqlBackend(os.environ["EPIMONE_TEST_MYSQL_DSN"], min_size=1, max_size=2)
        await backend.init()
        async with backend.connection() as tx, tx.execute("SELECT 1") as cur:
            assert await cur.fetchone() == (1,)
        await backend.close()

    run(go())


@pytest.mark.skipif(not os.environ.get("EPIMONE_TEST_MYSQL_DSN"), reason="needs EPIMONE_TEST_MYSQL_DSN")
def test_a_borrowed_connection_goes_back_to_the_pool_for_reuse():
    """A clean block ends its transaction without reopening one, so the pool keeps the connection."""

    async def go():
        backend = MySqlBackend(os.environ["EPIMONE_TEST_MYSQL_DSN"], min_size=1, max_size=2)
        await backend.init()
        try:
            for commit_on_exit in (False, True, False):
                async with backend.connection(commit_on_exit=commit_on_exit) as tx:
                    await (await tx.execute("select 1")).fetchall()
                assert backend._pool.freesize == 1
        finally:
            await backend.close()

    asyncio.run(go())
