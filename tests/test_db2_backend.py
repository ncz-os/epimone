"""Db2 backend pieces that need no driver, plus server checks when a DSN is configured."""

from __future__ import annotations

import asyncio
import os

import pytest

from epimone.backends import DriverUnavailableError
from epimone.connection import NestableTransaction, Transaction
from epimone.db2_backend import Db2Backend, Db2Transaction


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self.closed = False

    def execute(self, sql, params=None):
        self._conn.calls.append((sql, params))

    def executemany(self, sql, seq):
        self._conn.calls.append((sql, list(seq)))

    def fetchall(self):
        return list(self._conn.rows)

    def close(self):
        self.closed = True


class _FakeConn:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closes += 1


def run(awaitable):
    async def go():
        return await awaitable

    return asyncio.run(go())


def test_statements_keep_qmark_placeholders_and_drive_the_connection():
    conn = _FakeConn(rows=[(1,), (2,)])
    tx = Db2Transaction(conn)
    cur = run(tx.execute("SELECT id FROM t WHERE id = ?", (7,)))
    # The first statement opens the transaction with the probe; the statement itself follows.
    assert conn.calls[0] == ("VALUES 1", None)
    assert conn.calls[1] == ("SELECT id FROM t WHERE id = ?", (7,))
    assert cur.rowcount == 2
    assert run(cur.fetchall()) == [(1,), (2,)]


def test_a_failed_statement_leaves_the_transaction_open_for_the_next():
    class Flaky(_FakeConn):
        def __init__(self):
            super().__init__(rows=[(1,)])
            self.stmt_failures = 1

        def cursor(self):
            if self.stmt_failures:
                self.stmt_failures -= 1
                raise RuntimeError("statement failed")
            return _FakeCursor(self)

    conn = Flaky()
    tx = Db2Transaction(conn)
    with pytest.raises(RuntimeError):
        run(tx.execute("SELECT bad"))
    # The failed statement never reached the driver, so the transaction is still open.
    cur = run(tx.execute("SELECT id FROM t"))
    assert cur.rowcount == 1


def test_commit_and_rollback_end_the_transaction_and_the_next_statement_reopens_it():
    conn = _FakeConn()
    tx = Db2Transaction(conn)
    run(tx.execute("INSERT INTO t VALUES (1)"))
    run(tx.commit())
    assert conn.commits == 1
    run(tx.execute("INSERT INTO t VALUES (2)"))
    # The reopen probe plus the insert, after the first open probe and the first insert.
    assert len(conn.calls) == 4
    run(tx.rollback())
    assert conn.rollbacks == 1
    # A commit or rollback with no open transaction touches nothing.
    run(tx.commit())
    run(tx.rollback())
    assert conn.commits == 1 and conn.rollbacks == 1


def test_executemany_sends_every_row_and_an_empty_sequence_is_a_no_op():
    conn = _FakeConn()
    tx = Db2Transaction(conn)
    cur = run(tx.executemany("INSERT INTO t VALUES (?, ?)", [(1, "a"), (2, "b")]))
    assert cur.rowcount == 2
    assert conn.calls[1] == ("INSERT INTO t VALUES (?, ?)", [(1, "a"), (2, "b")])
    before = len(conn.calls)
    run(tx.executemany("INSERT INTO t VALUES (?, ?)", []))
    assert len(conn.calls) == before


def test_executescript_splits_db2_statements_and_runs_each():
    conn = _FakeConn()
    tx = Db2Transaction(conn)
    script = "CREATE TABLE a (x INT)@\nCREATE TABLE b (y INT)@\n"
    run(tx.executescript(script))
    statements = [sql for sql, _ in conn.calls if not sql.startswith("VALUES 1")]
    assert statements == ["CREATE TABLE a (x INT)", "CREATE TABLE b (y INT)"]


def test_savepoints_run_the_standard_scope_statements():
    conn = _FakeConn()
    tx = Db2Transaction(conn)

    async def go():
        async with tx.savepoint():
            await tx.execute("UPDATE t SET v = 1")

    run(go())
    statements = [sql for sql, _ in conn.calls]
    assert statements[1].startswith("SAVEPOINT ")
    assert statements[-1].startswith("RELEASE SAVEPOINT ")


def test_the_rewrite_hook_runs_before_the_driver_sees_a_statement():
    conn = _FakeConn()
    tx = Db2Transaction(conn, rewrite=lambda sql: sql.replace("OLD", "new"))
    run(tx.execute("SELECT OLD(?)", (1,)))
    assert conn.calls[1][0] == "SELECT new(?)"


def test_rows_are_normalized_like_the_rest_of_the_engine():
    conn = _FakeConn(rows=[(1, b"payload")])
    tx = Db2Transaction(conn)
    cur = run(tx.execute("SELECT id, blob FROM t"))
    assert run(cur.fetchall()) == [(1, "payload")]


def test_raw_connection_is_the_driver_connection():
    conn = _FakeConn()
    tx = Db2Transaction(conn)
    assert tx.raw_connection() is conn


def test_the_transaction_satisfies_the_protocols():
    conn = _FakeConn()
    tx = Db2Transaction(conn)
    assert isinstance(tx, Transaction)
    assert isinstance(tx, NestableTransaction)


def test_borrowing_before_init_is_refused():
    backend = Db2Backend("SAMPLE", connect=lambda dsn: _FakeConn())

    async def go():
        async with backend.connection():
            pass

    with pytest.raises(RuntimeError, match="init"):
        run(go())


def test_a_failed_borrow_rolls_back_and_a_clean_commit_on_exit_block_commits():
    conn = _FakeConn()
    backend = Db2Backend("SAMPLE", connect=lambda dsn: conn)

    async def scenario():
        await backend.init()
        async with backend.connection() as tx:
            await tx.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(ValueError):
            async with backend.connection(commit_on_exit=True) as tx:
                await tx.execute("INSERT INTO t VALUES (1)")
                raise ValueError("boom")
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("INSERT INTO t VALUES (1)")

    run(scenario())
    # The failed borrow rolled back; the clean commit_on_exit block committed; the plain
    # clean block rolled back. Every borrow closed its connection.
    assert conn.rollbacks == 2 and conn.commits == 1 and conn.closes == 3


def test_a_clean_block_without_commit_on_exit_rolls_back():
    conn = _FakeConn()
    backend = Db2Backend("SAMPLE", connect=lambda dsn: conn)

    async def go():
        await backend.init()
        async with backend.connection() as tx:
            await tx.execute("INSERT INTO t VALUES (1)")

    run(go())
    assert conn.rollbacks == 1 and conn.commits == 0 and conn.closes == 1


def test_the_transaction_probe_runs_once_per_transaction():
    """The probe reaches _run, which calls _begin: a re-entrant _begin must not recurse."""
    conn = _FakeConn(rows=[(1,)])
    tx = Db2Transaction(conn)

    async def go():
        await tx.execute("SELECT 1")
        await tx.execute("SELECT 2")
        await tx.commit()
        await tx.execute("SELECT 3")

    run(go())
    probes = [sql for sql, _ in conn.calls if sql == "VALUES 1"]
    # One probe opens the borrow and one reopens after the commit; nothing in between.
    assert len(probes) == 2
    assert conn.calls == [
        ("VALUES 1", None),
        ("SELECT 1", None),
        ("SELECT 2", None),
        ("VALUES 1", None),
        ("SELECT 3", None),
    ]


def test_a_failed_probe_does_not_leave_the_transaction_marked_open():
    class Failing(_FakeConn):
        """Fails the probe statement, then works: the transaction must retry opening."""

        def __init__(self):
            super().__init__(rows=[(1,)])
            self.fail_next = True

        def cursor(self):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("probe failed")
            return _FakeCursor(self)

    conn = Failing()
    tx = Db2Transaction(conn)

    with pytest.raises(RuntimeError, match="probe failed"):
        run(tx.execute("SELECT 1"))
    assert tx._open is False

    # The next statement opens again rather than running inside a transaction that never opened.
    run(tx.execute("SELECT 1"))
    assert tx._open is True
    # The failed probe never reached the driver, so only the successful reopen is recorded.
    assert [sql for sql, _ in conn.calls if sql == "VALUES 1"] == ["VALUES 1"]


def test_a_transaction_stays_usable_across_event_loops():
    """A lock bound to a first loop would hang here: the guard must be loop-independent."""
    conn = _FakeConn(rows=[(1,)])
    tx = Db2Transaction(conn)

    for _ in range(3):
        run(tx.execute("SELECT 1"))
    # The transaction survives each new loop, and stays open: no probe per loop.
    assert tx._open is True
    assert tx._state.busy is False
    assert sum(1 for sql, _ in conn.calls if sql == "VALUES 1") == 1
    assert [sql for sql, _ in conn.calls if sql.startswith("SELECT")] == [
        "SELECT 1",
        "SELECT 1",
        "SELECT 1",
    ]


def test_the_state_guard_releases_on_both_success_and_failure():
    conn = _FakeConn(rows=[(1,)])
    tx = Db2Transaction(conn)
    assert tx._state.busy is False

    async def go():
        async with tx._state:
            assert tx._state.busy is True

    run(go())
    assert tx._state.busy is False

    async def boom():
        async with tx._state:
            raise ValueError("abandoned mid-transition")

    with pytest.raises(ValueError):
        run(boom())
    # An exception out of the block must not leave the guard permanently busy.
    assert tx._state.busy is False


def test_a_concurrent_caller_does_not_probe_more_than_once():
    """Many tasks share one transaction: the probe still runs a single time for the borrow."""
    conn = _FakeConn(rows=[(1,)])
    tx = Db2Transaction(conn)

    async def one(i: int) -> None:
        await tx.execute(f"SELECT {i}")

    async def go():
        await asyncio.gather(*(one(i) for i in range(8)))

    run(go())
    assert sum(1 for sql, _ in conn.calls if sql == "VALUES 1") == 1


def test_a_failed_close_is_logged_rather_than_swallowed(caplog):
    class Leaky(_FakeConn):
        def close(self):
            raise OSError("network dropped during close")

    backend = Db2Backend("SAMPLE", connect=lambda dsn: Leaky())

    async def go():
        await backend.init()
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("INSERT INTO t VALUES (1)")

    with caplog.at_level("WARNING"):
        run(go())
    # The borrow still exits cleanly, but a connection that will not close has leaked: say so.
    assert "closing the db2 connection failed" in caplog.text


def test_a_failed_cursor_close_is_logged(caplog):
    class BadClose:
        def execute(self, sql, params=None):
            pass

        def fetchall(self):
            return [(1,)]

        def close(self):
            raise OSError("cursor close failed")

    class Conn:
        def cursor(self):
            return BadClose()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    tx = Db2Transaction(Conn())
    with caplog.at_level("WARNING"):
        run(tx.execute("SELECT 1"))
    assert "closing the db2 cursor failed" in caplog.text


def test_a_driver_failure_before_the_cursor_exists_propagates_unchanged():
    """The cursor is only bound after the blocking call returns; a failure there has no cursor."""

    class Conn:
        def cursor(self):
            raise ConnectionError("driver refused")

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    tx = Db2Transaction(Conn())
    with pytest.raises(ConnectionError, match="driver refused"):
        run(tx.execute("SELECT 1"))


def test_a_statement_that_fails_still_closes_its_cursor():
    """The cursor exists before the statement runs, so a failing statement must not leak it."""
    made, closed = [], []

    class Cursor:
        def execute(self, sql, params=None):
            raise RuntimeError("statement failed")

        def executemany(self, sql, seq):
            raise RuntimeError("executemany failed")

        def fetchall(self):
            return []

        def close(self):
            closed.append(1)

    class Conn:
        def cursor(self):
            made.append(1)
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    tx = Db2Transaction(Conn())
    with pytest.raises(RuntimeError, match="statement failed"):
        run(tx.execute("INSERT INTO t VALUES (1)"))
    assert made == [1] and closed == [1]

    made.clear(), closed.clear()
    tx2 = Db2Transaction(Conn())
    # The probe runs through execute first, so the failure surfaces from there.
    with pytest.raises(RuntimeError, match="statement failed"):
        run(tx2.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)]))
    assert made == [1] and closed == [1]


def test_a_failing_statement_still_reports_the_original_error(caplog):
    """Closing the cursor must not replace the statement's own failure."""

    class Cursor:
        def execute(self, sql, params=None):
            raise ValueError("the statement itself")

        def fetchall(self):
            return []

        def close(self):
            raise OSError("close exploded too")

    class Conn:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    tx = Db2Transaction(Conn())
    with pytest.raises(ValueError, match="the statement itself"):
        run(tx.execute("INSERT INTO t VALUES (1)"))
    assert "closing the db2 cursor failed" in caplog.text


def test_a_cursor_is_closed_when_the_fetch_fails():
    """The fetch happens after the statement, so the cursor must still be closed on failure."""
    made, closed = [], []

    class Cursor:
        def execute(self, sql, params=None):
            pass

        def fetchall(self):
            raise RuntimeError("fetch failed")

        def close(self):
            closed.append(1)

    class Conn:
        def cursor(self):
            made.append(1)
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    tx = Db2Transaction(Conn())
    with pytest.raises(RuntimeError, match="fetch failed"):
        run(tx.execute("SELECT 1"))
    assert made == [1] and closed == [1]


def test_a_cursor_is_closed_when_a_row_fails_to_normalize():
    """Normalization runs per row after the fetch; a bad row must not leak the cursor."""
    import epimone.db2_backend as module

    made, closed = [], []

    class Cursor:
        def execute(self, sql, params=None):
            pass

        def fetchall(self):
            return [("a",), ("b",)]

        def close(self):
            closed.append(1)

    class Conn:
        def cursor(self):
            made.append(1)
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    async def explode(row):
        raise RuntimeError("row could not be normalized")

    tx = Db2Transaction(Conn())
    original = module.normalize_db2_row
    module.normalize_db2_row = explode
    try:
        with pytest.raises(RuntimeError, match="row could not be normalized"):
            run(tx.execute("SELECT v FROM t"))
    finally:
        module.normalize_db2_row = original
    assert made == [1] and closed == [1]


def test_executescript_runs_one_transaction_for_the_whole_script():
    """A script is one unit of work, so it opens one transaction, not one per statement."""
    conn = _FakeConn(rows=[(1,)])
    backend = Db2Backend("SAMPLE", connect=lambda dsn: conn)

    async def go():
        await backend.init()
        async with backend.connection() as tx:
            return await tx.executescript("INSERT INTO t VALUES (1); INSERT INTO t VALUES (2);")

    run(go())
    sent = [sql for sql, _ in conn.calls]
    assert sent.count("VALUES 1") == 1
    assert sent.count("INSERT INTO t VALUES (1)") == 1
    assert sent.count("INSERT INTO t VALUES (2)") == 1
    assert sent[0] == "VALUES 1", "the probe opens the transaction before the script runs"


def test_a_connection_is_closed_when_the_transaction_cannot_be_built(monkeypatch):
    """A raise while building the transaction must not leave the connection open."""
    import epimone.db2_backend as module

    closed = []

    class Conn(_FakeConn):
        def close(self):
            closed.append(1)

    def boom(*args, **kwargs):
        raise RuntimeError("transaction could not be built")

    monkeypatch.setattr(module, "Db2Transaction", boom)
    backend = Db2Backend("SAMPLE", connect=lambda dsn: Conn())

    async def go():
        await backend.init()
        async with backend.connection():
            pass

    with pytest.raises(RuntimeError, match="transaction could not be built"):
        run(go())
    assert closed == [1]


def test_a_clean_borrow_still_closes_its_connection_once():
    closed = []

    class Conn(_FakeConn):
        def close(self):
            closed.append(1)

    backend = Db2Backend("SAMPLE", connect=lambda dsn: Conn())

    async def go():
        await backend.init()
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("INSERT INTO t VALUES (1)")

    run(go())
    assert closed == [1]


def test_a_borrow_closes_its_connection_exactly_once():
    class Counting(_FakeConn):
        def close(self):
            self.closes += 1
            raise RuntimeError("close exploded")

    conn = Counting()
    backend = Db2Backend("SAMPLE", connect=lambda dsn: conn)

    async def go():
        await backend.init()
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("INSERT INTO t VALUES (1)")

    # A close that explodes must not escape the borrow, and must not run twice.
    run(go())
    assert conn.closes == 1


def test_a_connection_that_fails_to_close_still_propagates_the_callers_error():
    class Hostile(_FakeConn):
        def close(self):
            raise RuntimeError("close exploded")

    backend = Db2Backend("SAMPLE", connect=lambda dsn: Hostile())

    async def go():
        await backend.init()
        async with backend.connection() as tx:
            await tx.execute("INSERT INTO t VALUES (1)")
            raise ValueError("original")

    with pytest.raises(ValueError, match="original"):
        run(go())


def test_a_cursor_that_fails_to_close_does_not_replace_the_statement_error():
    class BadCursor:
        def execute(self, sql, params=None):
            pass

        def fetchall(self):
            raise ValueError("original fetch failure")

        def close(self):
            raise RuntimeError("close exploded")

    class Conn:
        def cursor(self):
            return BadCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    tx = Db2Transaction(Conn())
    with pytest.raises(ValueError, match="original fetch failure"):
        run(tx.execute("SELECT 1"))


def test_a_cursor_close_that_is_cancelled_propagates_the_cancellation():
    """A cancelled driver close must keep propagating, not be swallowed by the cleanup helper.

    ``asyncio.CancelledError`` is a ``BaseException`` and the asyncio contract is that it keeps
    propagating. ``_close_quietly`` logs it and re-raises, so a cancellation issued during cursor
    cleanup is never dropped on the floor.
    """

    class CancellingCursor:
        def execute(self, sql, params=None):
            pass

        def fetchall(self):
            return []

        def close(self):
            raise asyncio.CancelledError

    class Conn:
        def cursor(self):
            return CancellingCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    tx = Db2Transaction(Conn())
    with pytest.raises(asyncio.CancelledError):
        run(tx.execute("SELECT 1"))


def test_a_connection_close_that_is_cancelled_propagates_the_cancellation(caplog):
    """A cancelled borrow close must re-raise the cancellation, not end the borrow silently.

    The asyncio convention is that ``CancelledError`` propagates. ``_close_quietly`` logs the
    cleanup failure and re-raises it, so the borrow ends on the cancellation rather than hiding it.
    """

    class CancelOnClose(_FakeConn):
        def close(self):
            self.closes += 1
            raise asyncio.CancelledError

    conn = CancelOnClose()
    backend = Db2Backend("SAMPLE", connect=lambda dsn: conn)

    async def go():
        backend._ready = True
        async with backend.connection() as tx:
            await tx.execute("INSERT INTO t VALUES (1)")

    with caplog.at_level("WARNING"):
        with pytest.raises(asyncio.CancelledError):
            run(go())
    assert conn.closes == 1
    assert "closing the db2 connection was cancelled" in caplog.text


def test_a_connection_close_that_is_interrupted_propagates_the_interrupt():
    """A ``KeyboardInterrupt`` during borrow close must propagate, not be swallowed."""

    class InterruptOnClose(_FakeConn):
        def close(self):
            self.closes += 1
            raise KeyboardInterrupt

    conn = InterruptOnClose()
    backend = Db2Backend("SAMPLE", connect=lambda dsn: conn)

    async def go():
        backend._ready = True
        async with backend.connection() as tx:
            await tx.execute("INSERT INTO t VALUES (1)")

    with pytest.raises(KeyboardInterrupt):
        run(go())
    assert conn.closes == 1


def test_an_ordinary_connection_close_failure_is_logged_and_swallowed(caplog):
    """A normal cleanup failure is logged and swallowed so it cannot mask the borrow's own error.

    Unlike a cancellation, an ``OSError`` from a leaked connection is exactly the noise the helper
    exists to hide: it is logged, and the borrow still ends on whatever error it started on.
    """

    class OSErrorOnClose(_FakeConn):
        def close(self):
            self.closes += 1
            raise OSError("network dropped during close")

    conn = OSErrorOnClose()
    backend = Db2Backend("SAMPLE", connect=lambda dsn: conn)

    async def go():
        backend._ready = True
        async with backend.connection() as tx:
            await tx.execute("INSERT INTO t VALUES (1)")
            raise ValueError("original")

    with caplog.at_level("WARNING"):
        with pytest.raises(ValueError, match="original"):
            run(go())
    assert conn.closes == 1
    assert "closing the db2 connection failed" in caplog.text


def test_init_requires_the_driver_and_close_is_quiet(monkeypatch):
    import epimone.db2_backend as module

    def missing(_name):
        raise DriverUnavailableError("db2 requires ibm_db_dbi")

    monkeypatch.setattr(module, "require_driver", missing)
    backend = Db2Backend("SAMPLE")

    async def go():
        await backend.close()
        with pytest.raises(DriverUnavailableError):
            await backend.init()

    run(go())


@pytest.mark.skipif(not os.environ.get("EPIMONE_TEST_DB2_DSN"), reason="needs EPIMONE_TEST_DB2_DSN")
def test_a_real_db2_server_round_trip():
    async def go():
        backend = Db2Backend(os.environ["EPIMONE_TEST_DB2_DSN"])
        await backend.init()
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("CREATE TABLE epimone_db2_probe (id INTEGER, v VARCHAR(32))")
            await tx.execute("INSERT INTO epimone_db2_probe VALUES (?, ?)", (1, "a"))
        async with backend.connection() as tx, tx.execute("SELECT v FROM epimone_db2_probe") as cur:
            rows = await cur.fetchall()
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute("DROP TABLE epimone_db2_probe")
        await backend.close()
        return rows

    assert asyncio.run(go()) == [("a",)]
