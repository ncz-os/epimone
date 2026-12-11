"""Oracle backend pieces that need no server, plus live checks when a DSN is configured."""

from __future__ import annotations

import asyncio
import os

import pytest

from epimone.oracle_backend import OracleBackend, OracleTransaction, _fatal_error_types


def run(awaitable):
    async def go():
        return await awaitable

    return asyncio.run(go())


class _FakeCursor:
    def __init__(self, rows=None, rowcount=-1, fail=None):
        self.description = None if rows is None else [("v",)]
        self._rows = list(rows or [])
        self.rowcount = rowcount
        self.sql = []
        self.fail = fail
        #: rows the driver reports affected by ``executemany``; oracledb leaves
        #: this -1 unless array DML row counts are asked for.
        self.bulk_rowcount = rowcount
        self.closed = 0

    async def execute(self, sql, params=None):
        self.sql.append((sql, params))
        if self.fail is not None:
            raise self.fail

    async def executemany(self, sql, seq):
        self.sql.append((sql, list(seq)))
        self.rowcount = self.bulk_rowcount

    async def fetchall(self):
        return list(self._rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        self.closed += 1
        # oracledb reports -1 for the rowcount of a closed cursor.
        self.rowcount = -1


class _FakeConn:
    def __init__(self, cursor=None):
        self.cursor_obj = cursor or _FakeCursor()
        self.cursors = []
        self.committed = 0
        self.rolled_back = 0
        self.closed = 0

    def cursor(self):
        self.cursors.append(self.cursor_obj)
        return self.cursor_obj

    async def commit(self):
        self.committed += 1

    async def rollback(self):
        self.rolled_back += 1

    async def close(self):
        self.closed += 1


class _FakePool:
    def __init__(self, conn=None, close_fails=False):
        self.conn = conn or _FakeConn()
        self.released = []
        self.dropped = []
        self.closed = 0
        self.force = []
        #: ``close_fails`` makes a plain close() raise, like oracledb does while
        #: a connection is still borrowed; only force=True then succeeds.
        self.close_fails = close_fails

    async def acquire(self):
        return self.conn

    async def release(self, conn):
        self.released.append(conn)

    async def drop(self, conn):
        self.dropped.append(conn)

    async def close(self, force=False):
        if self.close_fails and not force:
            raise RuntimeError("DPD-8136: a connection was acquired and not released back to the pool")
        self.force.append(force)
        self.closed += 1


def _as_coro(value):
    async def go(*args, **kwargs):
        return value

    return go


async def _boom_connect(dsn=None, **kwargs):
    raise RuntimeError("no connection")


def _boom_transaction(*args, **kwargs):
    raise RuntimeError("setup blew up")


def test_statements_translate_qmarks_and_a_trailing_limit():
    conn = _FakeConn(_FakeCursor(rows=[(1,)]))
    tx = OracleTransaction(conn)
    cur = run(tx.execute("select v from t where id = ? limit ?", (1, 10)))
    assert conn.cursor_obj.sql[0][0] == "select v from t where id = :1 FETCH FIRST :2 ROWS ONLY"
    assert conn.cursor_obj.sql[0][1] == (1, 10)
    assert cur.rowcount == 1


def test_write_rowcount_comes_from_the_cursor():
    conn = _FakeConn(_FakeCursor(rowcount=3))
    tx = OracleTransaction(conn)
    cur = run(tx.execute("update t set v = ? where id = ?", ("x", 1)))
    assert conn.cursor_obj.sql[0][0] == "update t set v = :1 where id = :2"
    assert cur.rowcount == 3


def test_no_params_runs_without_binds():
    conn = _FakeConn(_FakeCursor(rows=[(1,)]))
    tx = OracleTransaction(conn)
    run(tx.execute("select 1 from dual"))
    assert conn.cursor_obj.sql[0][1] is None


def test_executemany_reports_the_rows_the_driver_affected():
    conn = _FakeConn()
    conn.cursor_obj.bulk_rowcount = 2
    tx = OracleTransaction(conn)
    cur = run(tx.executemany("insert into t (id, v) values (?, ?)", [(1, "a"), (2, "b")]))
    assert conn.cursor_obj.sql[0][0] == "insert into t (id, v) values (:1, :2)"
    assert cur.rowcount == 2


def test_executemany_reports_a_partial_batch_count():
    conn = _FakeConn()
    conn.cursor_obj.bulk_rowcount = 1  # a MERGE that matched only one of the three rows
    tx = OracleTransaction(conn)
    merge = "merge into t using s on (t.id = s.id) when matched then update set v = s.v"
    cur = run(tx.executemany(merge, [(1,), (2,), (3,)]))
    assert cur.rowcount == 1


def test_executemany_reports_zero_when_the_driver_leaves_the_count_unknown():
    """oracledb reports -1 for a bulk DML count unless array counts were asked for."""
    conn = _FakeConn()
    tx = OracleTransaction(conn)
    cur = run(tx.executemany("insert into t (id) values (?)", [(1,), (2,)]))
    assert cur.rowcount == 0


def test_the_rewrite_hook_runs_before_translation():
    conn = _FakeConn(_FakeCursor(rows=[(1,)]))
    tx = OracleTransaction(conn, rewrite=lambda sql: sql.replace("OLD", "new"))
    run(tx.execute("SELECT OLD(?)", (1,)))
    assert conn.cursor_obj.sql[0][0] == "SELECT new(:1)"


def test_a_fatal_driver_error_discards_the_connection():
    conn = _FakeConn(_FakeCursor(fail=ConnectionError("gone")))
    tx = OracleTransaction(conn, fatal_errors=(ConnectionError,))
    with pytest.raises(ConnectionError):
        run(tx.execute("select 1 from dual"))
    assert tx.discarded
    with pytest.raises(ConnectionError, match="discarded"):
        run(tx.execute("select 1 from dual"))


def test_savepoint_rolls_back_only_on_failure():
    conn = _FakeConn(_FakeCursor(rows=[]))
    tx = OracleTransaction(conn)

    async def clean():
        async with tx.savepoint():
            pass

    run(clean())
    assert [sql for sql, _ in conn.cursor_obj.sql] == ["SAVEPOINT epimone_sp_1"]

    conn.cursor_obj.sql.clear()

    async def failed():
        with pytest.raises(RuntimeError):
            async with tx.savepoint():
                raise RuntimeError("inner")

    run(failed())
    assert [sql for sql, _ in conn.cursor_obj.sql] == ["SAVEPOINT epimone_sp_2", "ROLLBACK TO SAVEPOINT epimone_sp_2"]


def test_default_fatal_errors_come_from_oracledb():
    import oracledb

    # Only the broken-client-session error is fatal. DatabaseError is the base of
    # every server-side SQL error, so including it would discard a healthy pooled
    # connection on an ordinary constraint violation.
    assert _fatal_error_types(None) == (oracledb.InterfaceError,)
    assert _fatal_error_types((ValueError,)) == (ValueError,)
    assert not issubclass(oracledb.IntegrityError, oracledb.InterfaceError)
    assert not issubclass(oracledb.OperationalError, oracledb.InterfaceError)
    assert issubclass(oracledb.InterfaceError, oracledb.Error)


def test_an_ordinary_sql_error_keeps_the_transaction_and_the_pool_usable():
    """A constraint violation propagates and the connection is not discarded."""
    import oracledb

    class _DupOnInsert(_FakeCursor):
        """A driver that rejects one statement and accepts the rest."""

        def __init__(self):
            super().__init__(rows=[(1,)])
            self.dupe = oracledb.IntegrityError("ORA-00001: unique constraint violated")

        async def execute(self, sql, params=None):
            if "insert into t" in sql:
                # The driver never records a statement that failed.
                raise self.dupe
            await super().execute(sql, params)

    conn = _FakeConn(_DupOnInsert())
    tx = OracleTransaction(conn, fatal_errors=(oracledb.InterfaceError,))
    with pytest.raises(oracledb.IntegrityError):
        run(tx.execute("insert into t (id) values (1)"))
    # The whole point of the fix: the connection is still usable, so the caller's
    # transaction can carry on and a failed savepoint still rolls back to itself.

    async def go():
        async with tx.savepoint():
            with pytest.raises(oracledb.IntegrityError):
                await tx.execute("insert into t (id) values (2)")
        await tx.execute("select 1 from dual")

    run(go())
    assert not tx.discarded
    # A caught error is a clean exit for Oracle's savepoint scope, which runs
    # nothing on success; what matters is that the guard never fired.
    assert [sql for sql, _ in conn.cursor_obj.sql] == [
        "SAVEPOINT epimone_sp_1",
        "select 1 from dual",
    ]


def test_a_failed_savepoint_rolls_back_to_itself_after_a_sql_error():
    """An error that escapes the scope rolls back to the savepoint, not the transaction."""
    import oracledb

    class _DupOnInsert(_FakeCursor):
        def __init__(self):
            super().__init__(rows=[(1,)])
            self.dupe = oracledb.IntegrityError("ORA-00001: unique constraint violated")

        async def execute(self, sql, params=None):
            if "insert into t" in sql:
                raise self.dupe
            await super().execute(sql, params)

    conn = _FakeConn(_DupOnInsert())
    tx = OracleTransaction(conn, fatal_errors=(oracledb.InterfaceError,))

    async def go():
        with pytest.raises(oracledb.IntegrityError):
            async with tx.savepoint():
                await tx.execute("insert into t (id) values (2)")
        await tx.execute("select 1 from dual")

    run(go())
    assert not tx.discarded
    assert [sql for sql, _ in conn.cursor_obj.sql] == [
        "SAVEPOINT epimone_sp_1",
        "ROLLBACK TO SAVEPOINT epimone_sp_1",
        "select 1 from dual",
    ]


def test_a_broken_session_error_discards_the_connection():
    import oracledb

    conn = _FakeConn(_FakeCursor(fail=oracledb.InterfaceError("DPY-4000: connection is closed")))
    tx = OracleTransaction(conn, fatal_errors=(oracledb.InterfaceError,))
    with pytest.raises(oracledb.InterfaceError):
        run(tx.execute("select 1 from dual"))
    assert tx.discarded


def test_pool_release_rolls_back_first_and_never_leaks():
    pool = _FakePool()
    backend = OracleBackend("LOCAL_ALIAS", min_size=0)
    backend._pool = pool
    backend._pool_loop = None  # replaced below by the running loop

    async def go():
        await backend.init()
        backend._pool_loop = asyncio.get_running_loop()
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("update t set v = 1")
        return pool.conn.committed

    assert run(go()) == 1
    # commit_on_exit commits, then borrowing rolls the released connection back so no state leaks.
    assert pool.conn.rolled_back == 1
    assert pool.released == [pool.conn]


def test_a_discarded_connection_is_dropped_not_released():
    pool = _FakePool()
    backend = OracleBackend("LOCAL_ALIAS")
    backend._pool = pool

    async def go():
        await backend.init()
        backend._pool_loop = asyncio.get_running_loop()
        async with backend.connection() as tx:
            tx.discard()
        return True

    run(go())
    assert pool.dropped == [pool.conn]
    assert pool.released == []


def test_a_failed_return_rollback_drops_instead_of_releasing():
    class _DeadConn(_FakeConn):
        async def rollback(self):
            raise ConnectionError("gone")

    pool = _FakePool(_DeadConn())
    backend = OracleBackend("LOCAL_ALIAS")
    backend._pool = pool

    async def go():
        await backend.init()
        backend._pool_loop = asyncio.get_running_loop()
        with pytest.raises(ConnectionError, match="gone"):
            async with backend.connection():
                pass

    run(go())
    assert pool.dropped == [pool.conn]
    assert pool.released == []


def test_savepoint_rejects_unsafe_names(monkeypatch):
    from epimone.connection import SavepointNames

    conn = _FakeConn(_FakeCursor(rows=[(1,)]))
    tx = OracleTransaction(conn)
    monkeypatch.setattr(tx, "_names", SavepointNames())
    monkeypatch.setattr(SavepointNames, "next", lambda self: "evil; drop table t --")

    async def go():
        async with tx.savepoint():
            pass  # pragma: no cover

    with pytest.raises(ValueError, match="unsafe savepoint name"):
        run(go())
    assert conn.cursor_obj.sql == []


def test_rewrite_does_not_touch_savepoint_control_statements():
    conn = _FakeConn(_FakeCursor(rows=[]))
    tx = OracleTransaction(conn, rewrite=lambda sql: sql.replace("epimone_sp", "MANGLED"))

    async def clean():
        async with tx.savepoint():
            pass

    run(clean())
    assert [sql for sql, _ in conn.cursor_obj.sql] == ["SAVEPOINT epimone_sp_1"]


def test_borrowing_before_init_is_refused():
    backend = OracleBackend("LOCAL_ALIAS")

    async def go():
        async with backend.connection():
            pass

    with pytest.raises(RuntimeError, match="init"):
        run(go())


def test_unpooled_borrowing_connects_and_closes(monkeypatch):
    import oracledb

    conn = _FakeConn(_FakeCursor(rows=[]))
    seen = {}

    async def fake_connect(dsn=None, **kwargs):
        seen.update(dsn=dsn, **kwargs)
        return conn

    monkeypatch.setattr(oracledb, "connect_async", fake_connect)
    backend = OracleBackend("oracle://u:" "p@host:1521/svc", pooled=False)

    async def go():
        await backend.init()
        async with backend.connection(commit_on_exit=True):
            pass

    run(go())
    assert seen == {"dsn": "host:1521/svc", "user": "u", "password": "p"}
    assert conn.committed == 1 and conn.closed == 1


def test_unpooled_borrowing_closes_after_a_failed_block(monkeypatch):
    import oracledb

    conn = _FakeConn(_FakeCursor(rows=[]))

    async def fake_connect(dsn=None, **kwargs):
        return conn

    monkeypatch.setattr(oracledb, "connect_async", fake_connect)
    backend = OracleBackend("oracle://u:" "p@host:1521/svc", pooled=False)

    async def go():
        await backend.init()
        with pytest.raises(RuntimeError, match="boom"):
            async with backend.connection():
                raise RuntimeError("boom")

    run(go())
    assert conn.rolled_back == 1 and conn.closed == 1


def test_failed_acquire_never_leaks_a_connection(monkeypatch):
    conn = _FakeConn(_FakeCursor(rows=[]))
    pool = _FakePool(conn)

    async def boom_acquire():
        raise RuntimeError("no connection")

    monkeypatch.setattr(pool, "acquire", boom_acquire)
    backend = OracleBackend("oracle://u:" "p@h/svc")
    monkeypatch.setattr(backend, "_get_pool", _as_coro(pool))

    async def go():
        await backend.init()
        with pytest.raises(RuntimeError, match="no connection"):
            async with backend.connection():
                pass  # pragma: no cover

    run(go())
    assert pool.released == [] and pool.dropped == []
    assert conn.closed == 0


def test_failed_unpooled_connect_propagates(monkeypatch):
    import oracledb

    backend = OracleBackend("oracle://u:" "p@h/svc", pooled=False)
    monkeypatch.setattr(oracledb, "connect_async", _boom_connect)

    async def go():
        await backend.init()
        with pytest.raises(RuntimeError, match="no connection"):
            async with backend.connection():
                pass  # pragma: no cover

    run(go())


def test_failed_transaction_setup_drops_the_pooled_connection(monkeypatch):
    import oracledb

    conn = _FakeConn(_FakeCursor(rows=[]))
    pool = _FakePool(conn)
    backend = OracleBackend("oracle://u:" "p@h/svc")
    monkeypatch.setattr(backend, "_get_pool", _as_coro(pool))
    monkeypatch.setattr(oracledb, "InterfaceError", RuntimeError, raising=False)
    monkeypatch.setattr(backend, "_fatal_errors", (RuntimeError,))

    async def go():
        await backend.init()
        with pytest.raises(RuntimeError, match="setup blew up"):
            async with backend.connection():
                pass  # pragma: no cover

    monkeypatch.setattr(
        "epimone.oracle_backend.OracleTransaction",
        _boom_transaction,
        raising=True,
    )
    run(go())
    assert pool.dropped == [conn]
    assert pool.released == []


def test_executemany_accepts_lists_and_rejects_scalar_rows():
    conn = _FakeConn()
    conn.cursor_obj.bulk_rowcount = 2
    tx = OracleTransaction(conn)
    cur = run(tx.executemany("insert into t (a, b) values (?, ?)", [[1, "a"], (2, "b")]))
    assert conn.cursor_obj.sql[0][0] == "insert into t (a, b) values (:1, :2)"
    assert conn.cursor_obj.sql[0][1] == [(1, "a"), (2, "b")]
    assert cur.rowcount == 2
    with pytest.raises(TypeError, match="row 1"):
        run(tx.executemany("insert into t (a) values (?)", [(1,), 7]))
    with pytest.raises(TypeError, match="sequence of parameter sequences"):
        run(tx.executemany("insert into t (a) values (?)", 7))


def test_executemany_refuses_rows_that_are_not_sequences():
    """A str row, a bytes row and a mapping row are never a row of column values."""
    conn = _FakeConn()
    tx = OracleTransaction(conn)
    with pytest.raises(TypeError, match="row 1"):
        run(tx.executemany("insert into t (a) values (?)", [(1,), "ab"]))
    with pytest.raises(TypeError, match="row 0"):
        run(tx.executemany("insert into t (a) values (?)", [b"ab"]))
    with pytest.raises(TypeError, match="row 0"):
        run(tx.executemany("insert into t (a) values (?)", [{"a": 1}]))
    # Nothing reached the driver: the statement was refused before the cursor.
    assert conn.cursor_obj.sql == []


def test_executemany_rewrites_the_statement_once():
    """A non-idempotent product hook must run exactly once over a bulk statement."""
    conn = _FakeConn(_FakeCursor(rows=[]))
    calls = []

    def rewrite(sql):
        calls.append(sql)
        return sql.replace("OLD", "new")

    tx = OracleTransaction(conn, rewrite=rewrite)
    run(tx.executemany("insert into OLD (a) values (?)", [(1,), (2,)]))
    assert calls == ["insert into OLD (a) values (?)"]
    assert conn.cursor_obj.sql[0][0] == "insert into new (a) values (:1)"


def test_executescript_runs_every_statement():
    conn = _FakeConn(_FakeCursor(rows=[]))
    tx = OracleTransaction(conn)
    run(tx.executescript("insert into t (id) values (?);\nselect 1 from dual;\n"))
    assert [sql for sql, _ in conn.cursor_obj.sql] == [
        "insert into t (id) values (:1)",
        "select 1 from dual",
    ]


def test_executescript_of_an_empty_script_refuses_a_discarded_connection():
    conn = _FakeConn(_FakeCursor(rows=[]))
    tx = OracleTransaction(conn)
    tx.discard()
    with pytest.raises(ConnectionError, match="discarded"):
        run(tx.executescript(""))
    assert conn.cursor_obj.sql == []


def test_close_forces_the_pool_when_a_connection_is_still_borrowed():
    """oracledb refuses a plain close() with a borrowed connection: retry with force."""
    pool = _FakePool(close_fails=True)
    backend = OracleBackend("LOCAL_ALIAS")

    async def go():
        await backend.init()
        backend._pool = pool
        backend._pool_loop = asyncio.get_running_loop()
        await backend.close()

    run(go())
    assert pool.closed == 1
    assert pool.force == [True]


def test_close_uses_a_plain_close_when_nothing_is_borrowed():
    pool = _FakePool()
    backend = OracleBackend("LOCAL_ALIAS")

    async def go():
        await backend.init()
        backend._pool = pool
        backend._pool_loop = asyncio.get_running_loop()
        await backend.close()

    run(go())
    assert pool.closed == 1
    assert pool.force == [False]


@pytest.mark.skipif(not os.environ.get("EPIMONE_TEST_ORACLE_DSN"), reason="needs EPIMONE_TEST_ORACLE_DSN")
def test_pool_is_rebuilt_for_a_new_event_loop():
    backend = OracleBackend(os.environ["EPIMONE_TEST_ORACLE_DSN"], max_size=2)

    async def one(close):
        await backend.init()
        try:
            async with backend.connection() as tx, tx.execute("select 1 from dual") as cur:
                return (await cur.fetchone())[0]
        finally:
            if close:
                await backend.close()

    assert asyncio.run(one(False)) == 1
    assert asyncio.run(one(True)) == 1


def test_pool_rebuild_ignores_a_pool_from_a_dead_loop(monkeypatch):
    import oracledb

    old_pool = _FakePool()
    made_pool = _FakePool()
    monkeypatch.setattr(oracledb, "create_pool_async", lambda **kwargs: made_pool)
    backend = OracleBackend("LOCAL_ALIAS")

    async def go():
        await backend.init()
        backend._pool = old_pool
        backend._pool_loop = object()  # never the running loop
        async with backend.connection() as tx:
            await tx.execute("select 1 from dual")
        assert backend._pool is made_pool
        assert old_pool.closed == 1

    run(go())
    assert made_pool.released == [made_pool.conn]


def test_an_awaitable_pool_factory_fails_fast(monkeypatch):
    import oracledb

    async def fake_factory(**kwargs):
        return _FakePool()  # pragma: no cover

    monkeypatch.setattr(oracledb, "create_pool_async", fake_factory)
    backend = OracleBackend("LOCAL_ALIAS")

    async def go():
        await backend.init()
        async with backend.connection():
            pass  # pragma: no cover

    with pytest.raises(TypeError, match="awaitable"):
        run(go())
