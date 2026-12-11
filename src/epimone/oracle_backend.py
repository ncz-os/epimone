"""Oracle backend for the connection contract, over oracledb thin (async).

Generic parts only. A product plugs in what is its own through ``rewrite``:
Hive renames its tables and JSON helpers there.

SQL keeps ``?`` placeholders at the contract; they become ``:1..:n`` inside
the backend, and a trailing ``LIMIT`` becomes ``FETCH FIRST ... ROWS ONLY``.
Oracle has no ``RELEASE SAVEPOINT`` statement: savepoints simply vanish when
the transaction commits or rolls back, so the savepoint scope only rolls back
to its savepoint on failure and runs nothing on success.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any

from .backends import parse_dsn, require_driver
from .binds import normalize_oracle_row
from .connection import Backend, ExecuteResult, NestableTransaction, RowCursor, SavepointNames
from .dialect import rewrite_limit, rewrite_placeholders
from .migrate import split_oracle_statements

log = logging.getLogger("epimone.oracle")


async def _aclose(closeable: Any) -> None:
    """Close a cursor whose ``close`` may be sync or async, like the drivers differ.

    Never raises: cleanup in a ``finally`` must not mask the error that is
    already propagating.
    """
    with suppress(Exception):
        result = closeable.close()
        if asyncio.iscoroutine(result):
            await result


def _loop_is_closed(loop: Any) -> bool:
    """True only for a real event loop that has been closed."""
    return isinstance(loop, asyncio.AbstractEventLoop) and loop.is_closed()


async def _aclose_pool(pool: Any) -> None:
    """Close a pool whose ``close`` may be sync or async, without raising."""
    with suppress(Exception):
        result = pool.close(force=True)
        if asyncio.iscoroutine(result):
            await result


class OracleTransaction:
    """One oracledb async connection used as a transaction.

    oracledb connections are autocommit-off, so the transaction starts with
    the first statement and ``commit``/``rollback`` end it.
    """

    def __init__(
        self,
        conn: Any,
        *,
        fatal_errors: tuple[type[BaseException], ...] = (),
        rewrite: Callable[[str], str] | None = None,
        pool: Any = None,
    ):
        self._conn = conn
        self._fatal_errors = fatal_errors
        self._rewrite = rewrite or (lambda sql: sql)
        self._pool = pool
        self._discarded = False
        self._names = SavepointNames()

    def _guard(self) -> None:
        if self._discarded:
            raise ConnectionError("Oracle connection discarded")

    def discard(self) -> None:
        # Mark only; the owning backend drops the connection when the borrow ends.
        self._discarded = True
        self._pool = None

    @property
    def discarded(self) -> bool:
        return self._discarded

    def _translate(self, sql: str, params: Any, *, rewrite: bool = True) -> tuple[str, tuple[Any, ...]]:
        if rewrite:
            sql = self._rewrite(sql)
        numbered = rewrite_placeholders("oracle", sql)
        translated, values = rewrite_limit("oracle", numbered, tuple(params or ()))
        return translated, values

    def _translate_shape(self, sql: str) -> str:
        """Translate one statement's shape without binds.

        Placeholder numbering and the trailing LIMIT rewrite depend only on
        the ``?`` markers in the SQL text, never on bound values, so bulk
        statements translate with no params at all.
        """
        translated, _ = self._translate(sql, ())
        return translated

    def execute(self, sql: str, params: Any = None) -> ExecuteResult:
        return ExecuteResult(self._run(sql, params))

    async def _raw_run(self, sql: str, params: Any = None) -> RowCursor:
        """Run one statement with placeholders already translated; no product rewrite."""
        self._guard()
        translated, values = self._translate(sql, params, rewrite=False)
        cur = self._conn.cursor()
        try:
            if values:
                await cur.execute(translated, values)
            else:
                await cur.execute(translated)
            if cur.description is None:
                return await self._dml_result(cur)
            return await self._query_result(cur)
        except self._fatal_errors:
            self.discard()
            raise
        finally:
            await _aclose(cur)

    @staticmethod
    async def _dml_result(cur: Any) -> RowCursor:
        """Build the result for a statement that returns no rows.

        ``rowcount`` is a plain driver attribute, not a round trip; oracledb
        reports ``-1`` when the count is unknown, which maps to ``0`` here.
        The cursor itself stays open: the caller's ``finally`` closes it.
        """
        count = cur.rowcount
        if isinstance(count, int) and count >= 0:
            return RowCursor(rowcount=count)
        return RowCursor(rowcount=0)

    @staticmethod
    async def _query_result(cur: Any) -> RowCursor:
        """Fetch and normalize every row for a statement that returns rows.

        Rows are fully materialized into the returned ``RowCursor`` (see the
        contract in ``connection.RowCursor``: rows fetched up front), so the
        driver cursor the caller closes in ``finally`` is never observed after
        it is closed.
        """
        fetched = await cur.fetchall()
        rows = [await normalize_oracle_row(row) for row in fetched]
        return RowCursor(list(rows), rowcount=len(rows))

    async def _run(self, sql: str, params: Any = None) -> RowCursor:
        return await self._raw_run(self._rewrite(sql), params)

    @staticmethod
    def _bulk_rows(seq_of_params: Any) -> list[tuple[Any, ...]]:
        """Normalize bulk rows to tuples, rejecting anything that is not a sequence.

        oracledb ``executemany`` takes a sequence of sequences (or mappings
        for named binds). Scalars carry no column positions, so name the
        failing row instead of letting ``tuple()`` raise a bare TypeError.

        ``str`` and ``bytes`` are refused outright rather than split: ``tuple("ab")``
        would silently bind two one-character parameters, and a mapping would
        become a tuple of its keys. Neither is a row of column values, so both
        fail with the same message as a scalar row.
        """
        try:
            items = list(seq_of_params)
        except TypeError:
            raise TypeError("executemany needs a sequence of parameter sequences") from None
        rows: list[tuple[Any, ...]] = []
        for index, item in enumerate(items):
            if isinstance(item, (str, bytes, bytearray, dict)):
                # Iterable, but never a row of column values: ``tuple("ab")``
                # would silently bind two one-character parameters and a mapping
                # would become a tuple of its keys. Refuse both outright.
                raise TypeError(f"executemany row {index} is not a parameter sequence")
            if isinstance(item, (tuple, list)):
                # A row is a sequence of column values; a list is one too.
                rows.append(item if isinstance(item, tuple) else tuple(item))
            else:
                try:
                    rows.append(tuple(item))
                except TypeError:
                    raise TypeError(f"executemany row {index} is not a parameter sequence") from None
        return rows

    async def executemany(self, sql: str, seq_of_params: Any) -> RowCursor:
        self._guard()
        seq = self._bulk_rows(seq_of_params)
        # One rewrite only: ``_translate_shape`` runs the same translation as
        # ``execute``, and passing already-rewritten SQL through it would run a
        # non-idempotent product hook twice over one statement.
        translated = self._translate_shape(sql)
        cur = self._conn.cursor()
        try:
            await cur.executemany(translated, seq)
            # Read the driver's count before ``finally`` closes the cursor:
            # oracledb reports -1 once a cursor is closed, and it reports -1
            # rather than 0 when array DML row counts were not requested. A
            # batch with no rows to send has nothing to count either way.
            if not seq:
                return RowCursor(rowcount=0)
            return await self._dml_result(cur)
        except self._fatal_errors:
            self.discard()
            raise
        finally:
            await _aclose(cur)

    async def executescript(self, script: str) -> RowCursor:
        # Guard up front: an empty or comment-only script runs no statement, so
        # nothing below would notice a discarded connection on its own.
        self._guard()
        for statement in split_oracle_statements(script):
            await self._run(statement, ())
        return RowCursor()

    async def commit(self) -> None:
        self._guard()
        try:
            await self._conn.commit()
        except self._fatal_errors:
            self.discard()
            raise

    async def rollback(self) -> None:
        self._guard()
        try:
            await self._conn.rollback()
        except self._fatal_errors:
            self.discard()
            raise

    @asynccontextmanager
    async def savepoint(self) -> AsyncIterator[Any]:
        # Oracle releases every savepoint with the transaction itself, so on a
        # clean exit there is nothing to run; on failure roll back to the
        # savepoint and let the caller's error propagate. Control statements
        # bypass the product rewrite, which only maps domain SQL. Names come
        # from the transaction-local counter below, so they are always
        # identifier-safe; the guard rejects anything else if that changes.
        name = self._names.next()
        if not name.replace("_", "").isalnum() or not name[0].isalpha():
            raise ValueError(f"Refusing to interpolate an unsafe savepoint name: {name!r}")
        await self._raw_run(f"SAVEPOINT {name}")
        try:
            yield self
        except BaseException:
            # Cleanup must not mask the propagating error, and it must not
            # swallow task cancellation either: suppressing BaseException here
            # would trap CancelledError and leave the task un-cancellable, so
            # only Exception is suppressed, matching the sibling savepoint_scope.
            with suppress(Exception):
                await self._raw_run(f"ROLLBACK TO SAVEPOINT {name}")
            raise

    def raw_connection(self) -> Any:
        return self._conn


def _fatal_error_types(fatal_errors: tuple[type[BaseException], ...] | None) -> tuple[type[BaseException], ...]:
    if fatal_errors is not None:
        return fatal_errors
    oracledb = require_driver("oracle")
    # Only a broken client session is fatal: ``InterfaceError`` covers a lost or
    # unusable connection, which is the one error that leaves the session state
    # unknown and the pooled connection unusable.
    #
    # ``DatabaseError`` is deliberately NOT in this tuple. It is the base of
    # almost every server-side SQL error (``IntegrityError``, ``ProgrammingError``,
    # ``DataError``, ``OperationalError``...), so treating it as fatal would
    # discard the connection on an ordinary constraint violation: a caught SQL
    # error would then break ``savepoint()`` (``ROLLBACK TO SAVEPOINT`` hits the
    # guard), stop the transaction from running any further statement, and drop a
    # connection that is still healthy. Such errors propagate and leave the
    # borrowed connection usable, which is the contract's rule: only the fatal
    # tuple discards. Products that know of further failure modes can pass their
    # own ``fatal_errors`` tuple to widen it.
    return (oracledb.InterfaceError,)


class OracleBackend(Backend):
    """An oracledb async pool bound to the event loop that created it, or one connection per borrow."""

    def __init__(
        self,
        dsn: str,
        *,
        pooled: bool = True,
        min_size: int = 1,
        max_size: int = 10,
        rewrite: Callable[[str], str] | None = None,
        fatal_errors: tuple[type[BaseException], ...] | None = None,
    ):
        super().__init__("oracle")
        self._args = parse_dsn("oracle", dsn)
        self.pooled = pooled
        self.min_size = min_size
        self.max_size = max_size
        self._rewrite = rewrite
        self._fatal_errors = fatal_errors
        self._pool: Any = None
        self._pool_loop: Any = None
        # Eager locks avoid a lock-creation race: every loop registers its own
        # lock once, under a thread guard, before any pool is built.
        self._pool_lock = asyncio.Lock()
        self._pool_lock_loop: Any = None
        self._pool_lock_guard: Any = None
        self._ready = False
        try:
            import threading

            self._pool_lock_guard = threading.Lock()
        except Exception:  # noqa: BLE001
            self._pool_lock_guard = None

    async def _discard_conn(self, pool: Any, conn: Any) -> None:
        """Drop a connection that must never serve again."""
        with suppress(Exception):
            await pool.drop(conn)

    def _lock_for(self, loop: Any) -> Any:
        """Return the creation lock for ``loop``, registering it once."""
        # The identity check runs under the guard too: two threads racing for
        # different loops must not both skip the guard on a stale read and
        # then overwrite each other's freshly made lock.
        guard = self._pool_lock_guard
        if guard is None:
            if self._pool_lock_loop is not loop:
                self._pool_lock, self._pool_lock_loop = asyncio.Lock(), loop
            return self._pool_lock
        with guard:
            if self._pool_lock_loop is not loop:
                self._pool_lock, self._pool_lock_loop = asyncio.Lock(), loop
            return self._pool_lock

    async def _get_pool(self) -> Any:
        oracledb = require_driver("oracle")
        loop = asyncio.get_running_loop()
        # Read the fast path only under the creation lock: the pre-lock check
        # in the previous revision could hand out a pool that another task was
        # still replacing. One lock acquisition per borrow is cheap next to a
        # network round trip, and the lock itself is per-loop under a guard.
        # Closedness is keyed on loop identity, like the sibling backend: the
        # driver pool object exposes no ``closed`` flag, so a pool owned by a
        # dead loop is closed and rebuilt rather than probed.
        async with self._lock_for(loop):
            pool = self._pool
            if pool is not None and self._pool_loop is loop:
                return pool
            if pool is None or self._pool_loop is not loop:
                old, old_loop, self._pool, self._pool_loop = pool, self._pool_loop, None, None
                if old is not None and not _loop_is_closed(old_loop):
                    # Owned by another loop; close it before replacing, like the
                    # sibling backend drops its pool first. A pool whose loop is
                    # already closed cannot be closed from here (its background
                    # task is gone and awaiting it raises CancelledError): drop it.
                    await _aclose_pool(old)
                kwargs = dict(self._args)
                dsn = kwargs.pop("dsn", None)
                # A sync factory, not a coroutine: it returns the pool object
                # directly, like asyncpg's awaited create_pool returns its pool.
                # Verified against the installed oracledb (thin async): calling
                # it must NOT be awaited, or the stored value would never be a
                # pool. Any awaitable result (coroutine, Future) fails fast here
                # instead of being stored as the pool.
                made = oracledb.create_pool_async(
                    dsn=dsn,
                    min=self.min_size,
                    max=self.max_size,
                    increment=1,
                    getmode=oracledb.POOL_GETMODE_TIMEDWAIT,
                    wait_timeout=5000,
                    **kwargs,
                )
                if inspect.isawaitable(made):
                    if asyncio.iscoroutine(made):
                        made.close()
                    raise TypeError("oracledb.create_pool_async returned an awaitable; cannot use it as a pool")
                self._pool = made
                self._pool_loop = loop
        return self._pool

    async def init(self) -> None:
        require_driver("oracle")
        self._ready = True

    async def close(self) -> None:
        pool, pool_loop, self._pool, self._pool_loop = self._pool, self._pool_loop, None, None
        if pool is None:
            return
        if pool_loop is not None and pool_loop is not asyncio.get_running_loop():
            # Owned by another loop; it rebuilds its own pool on next use.
            if not _loop_is_closed(pool_loop):
                await _aclose_pool(pool)
            return
        # oracledb refuses a plain ``close()`` while a connection is still
        # borrowed, and swallowing that refusal would leak the pool unclosed.
        # Retry once with ``force``, which closes the pool and its in-flight
        # connections; if that also fails there is nothing left to try.
        with suppress(Exception):
            result = pool.close()
            if asyncio.iscoroutine(result):
                await result
            return
        await _aclose_pool(pool)

    @asynccontextmanager
    async def connection(self, *, commit_on_exit: bool = False) -> AsyncIterator[NestableTransaction]:
        if not self._ready:
            raise RuntimeError("Call init() before borrowing a connection.")
        oracledb = require_driver("oracle")
        pool = await self._get_pool() if self.pooled else None
        conn: Any = None
        tx: OracleTransaction | None = None
        try:
            if pool is not None:
                conn = await pool.acquire()
            else:
                kwargs = dict(self._args)
                conn = await oracledb.connect_async(dsn=kwargs.pop("dsn", None), **kwargs)
            tx = OracleTransaction(
                conn, fatal_errors=_fatal_error_types(self._fatal_errors), rewrite=self._rewrite, pool=pool
            )
            try:
                yield tx
            except BaseException:
                if not tx.discarded:
                    try:
                        await tx.rollback()
                    except BaseException:
                        # discard() only flips a flag and cannot raise; the
                        # original error from the borrow body keeps propagating.
                        log.warning("rollback after a failed request failed; discarding its connection", exc_info=True)
                        with suppress(Exception):
                            tx.discard()
                raise
            else:
                try:
                    if not tx.discarded:
                        if commit_on_exit:
                            await tx.commit()
                        else:
                            await tx.rollback()
                except BaseException:
                    with suppress(Exception):
                        tx.discard()
                    raise
        finally:
            if tx is None or conn is None:
                # Acquisition or construction failed before the borrow began:
                # drop a pooled connection nobody owns, close an unpooled one.
                # Either cleanup path already suppresses its own errors, so the
                # original failure keeps propagating unchanged.
                if conn is not None:
                    if pool is not None:
                        await self._discard_conn(pool, conn)
                    else:
                        with suppress(Exception):
                            await conn.close()
            elif pool is not None:
                if tx.discarded:
                    await self._discard_conn(pool, conn)
                else:
                    # Never leak an unfinished transaction to the next borrower.
                    # A rollback that fails means the state is unknown: drop it.
                    try:
                        await conn.rollback()
                    except BaseException:
                        log.warning("returning an oracle connection failed; dropping it", exc_info=True)
                        await self._discard_conn(pool, conn)
                    else:
                        with suppress(Exception):
                            await pool.release(conn)
            else:
                # Unpooled mode owns this connection outright; always close it,
                # even when the borrow body or its commit/rollback already failed.
                with suppress(Exception):
                    await conn.close()
