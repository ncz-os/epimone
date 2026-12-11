"""MySQL and MariaDB backend for the connection contract, over aiomysql.

Ported from Hive's MySQL connection wrapper: ``?`` placeholders become ``%s`` (literal percents are
escaped), ``ON CONFLICT`` upserts become ``ON DUPLICATE KEY UPDATE``, and the connection opens with
autocommit off so the contract's explicit BEGIN / COMMIT / ROLLBACK and savepoints own the
transaction. Each borrowed connection is one transaction: the block ends by committing or rolling
back exactly once. The return path only releases or closes; a committed connection goes back to the
pool untouched, and the driver's own release discards any connection that still holds a transaction.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from .backends import parse_dsn, require_driver
from .connection import Backend, ExecuteResult, NestableTransaction, SavepointNames, savepoint_scope
from .dialect import mysql_upsert, to_format
from .migrate import split_mysql_statements

log = logging.getLogger("epimone.mysql")

#: The session setting Hive opens every MySQL connection with. Admission reads job state before
#: locking the slot mutex, so the occupancy query after the lock must see newly committed leases.
ISOLATION = "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED"


def translate(sql: str) -> str:
    """Reference SQL -> driver SQL: ``ON CONFLICT`` upserts first, then ``?`` -> ``%s``."""
    return to_format(mysql_upsert(sql))


def _terminate_pool(pool: Any) -> None:
    """Terminate a pool and close its free connections' sockets, from any loop.

    terminate() is the public API and closes the acquired connections. The free ones are closed
    here with the synchronous Connection.close(), which only touches the transport and never the
    (possibly gone) owning loop; the pool's clear() is a coroutine bound to that loop. Draining the
    free deque keeps the pool's own accounting consistent as connections are closed.
    """
    if pool is None or pool.closed:
        return
    pool.terminate()
    free = getattr(pool, "_free", None)
    if free is None:
        # No free-connection handle to close; terminate() already marked the pool closed.
        return
    while free:
        conn = free.popleft()
        with suppress(Exception):
            conn.close()


class MySqlCursor:
    """The driver cursor normalized to the contract's ``Cursor`` shape.

    aiomysql's ``fetchone``/``fetchall`` return futures and whole result sets; this awaits them and
    hands back plain lists, so ``fetchall`` reads the same on every backend.
    """

    def __init__(self, cursor: Any):
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return getattr(self._cursor, "rowcount", 0)

    @property
    def lastrowid(self) -> int | None:
        return getattr(self._cursor, "lastrowid", None)

    async def fetchone(self) -> Any:
        return await self._cursor.fetchone()

    async def fetchall(self) -> list[Any]:
        rows = await self._cursor.fetchall()
        return list(rows or ())

    async def close(self) -> None:
        await self._cursor.close()

    def __aiter__(self) -> MySqlCursor:
        return self

    async def __anext__(self) -> Any:
        row = await self.fetchone()
        if row is None:
            raise StopAsyncIteration
        return row


class MySqlTransaction:
    """One aiomysql connection used as a transaction.

    aiomysql hands back futures from ``Connection.cursor()``, ``Cursor.fetchone()`` and
    ``Cursor.fetchall()``, so those results are awaited here; ``execute`` also accepts a plain
    awaited value, for doubles that await nothing.
    """

    def __init__(self, conn: Any):
        self._conn = conn
        self._names = SavepointNames()
        self._begun = False

    async def _cursor(self) -> Any:
        cursor = await self._conn.cursor()
        if not self._begun:
            await self._conn.begin()
            self._begun = True
        return MySqlCursor(cursor)

    async def _run(self, sql: str, params: Any = ()) -> Any:
        cursor = await self._cursor()
        await cursor._cursor.execute(translate(sql), params or ())
        return cursor

    def execute(self, sql: str, params: Any = ()) -> ExecuteResult:
        return ExecuteResult(self._run(sql, params))

    async def executemany(self, sql: str, seq_of_params: Any) -> Any:
        cursor = await self._cursor()
        await cursor._cursor.executemany(translate(sql), [tuple(p) for p in seq_of_params])
        return cursor

    async def executescript(self, script: str) -> Any:
        """Run a native MySQL/MariaDB migration script statement by statement.

        The splitter (``split_mysql_statements``) parses native backend SQL — the rendered
        migration dialect, already ``%s``-prepared and ``ON DUPLICATE KEY``-shaped — and keeps
        compound trigger bodies intact. Statements pass through verbatim: applying the reference
        ``translate`` here would double-escape literal percents (``LIKE '%x%'`` -> ``'%%x%%'``)
        and corrupt DDL. Use ``execute``/``executemany`` for reference SQL with ``?`` placeholders.
        """
        cursor = await self._cursor()
        for statement in split_mysql_statements(script):
            await cursor._cursor.execute(statement)
        return cursor

    async def commit(self) -> None:
        """Commit, then reopen a transaction so later statements stay inside one."""
        await self._conn.commit()
        await self._conn.begin()

    async def rollback(self) -> None:
        await self._conn.rollback()
        await self._conn.begin()

    def savepoint(self):
        return savepoint_scope(self, self._names)

    def raw_connection(self) -> Any:
        return self._conn


def _dead(conn: Any, reason: str, exc: BaseException | None = None) -> None:
    """Mark a connection dead after a failed transaction step, and log why.

    The exception is passed explicitly and attached to the log record via ``exc_info``, so the
    traceback is the real failure even when ``_dead`` is called outside an ``except`` block
    (where a bare ``exc_info=True`` would print ``NoneType: None``).
    """
    if exc is not None:
        log.warning(reason, exc_info=(type(exc), exc, exc.__traceback__))
    else:
        log.warning(reason)
    with suppress(Exception):
        conn.close()


class MySqlBackend(Backend):
    """One aiomysql connection per borrow, or a pool bound to the event loop that created it."""

    def __init__(
        self,
        dsn: str,
        *,
        pooled: bool = True,
        min_size: int = 1,
        max_size: int = 10,
        isolation: str | None = ISOLATION,
        pool_recycle: int = -1,
    ):
        super().__init__("mysql")
        self.dsn = dsn
        self.pooled = pooled
        self.min_size = min_size
        self.max_size = max_size
        self.isolation = isolation
        self.pool_recycle = pool_recycle
        self._args = parse_dsn("mysql", dsn)
        self._pool: Any = None
        self._pool_loop: Any = None
        self._ready = False

    def _connect_kwargs(self) -> dict[str, Any]:
        return {"autocommit": False, "init_command": self.isolation, **self._args}

    def _drop_pool(self) -> None:
        """Terminate and forget the pool, closing every connection's socket."""
        pool, self._pool, self._pool_loop = self._pool, None, None
        _terminate_pool(pool)

    async def _get_pool(self) -> Any:
        aiomysql = require_driver("mysql")
        loop = asyncio.get_running_loop()
        if self._pool is not None and self._pool_loop is loop and not self._pool.closed:
            return self._pool
        self._drop_pool()
        self._pool = await aiomysql.create_pool(
            minsize=self.min_size,
            maxsize=self.max_size,
            pool_recycle=self.pool_recycle,
            loop=loop,
            **self._connect_kwargs(),
        )
        self._pool_loop = loop
        return self._pool

    async def init(self) -> None:
        require_driver("mysql")
        if self.pooled:
            await self._get_pool()
        self._ready = True

    async def close(self) -> None:
        self._ready = False
        pool, loop = self._pool, self._pool_loop
        self._pool, self._pool_loop = None, None
        if pool is None or pool.closed:
            return
        if loop is not None and loop is asyncio.get_running_loop():
            pool.close()
            await pool.wait_closed()
        else:
            # The owning loop is gone or busy: terminate touches only the sockets.
            _terminate_pool(pool)

    @asynccontextmanager
    async def connection(self, *, commit_on_exit: bool = False) -> AsyncIterator[NestableTransaction]:
        if not self._ready:
            raise RuntimeError("Call init() before borrowing a connection.")
        if self.pooled:
            pool: Any = await self._get_pool()
            conn = await pool.acquire()
            pooled = True
        else:
            pool = None
            conn = await require_driver("mysql").connect(**self._connect_kwargs())
            pooled = False
        tx = MySqlTransaction(conn)
        dead = False
        try:
            try:
                yield tx
            except BaseException:
                # One rollback owns the failed block. If it fails the connection is already
                # untrustworthy, so it is closed and never served again.
                try:
                    # End the transaction without reopening one: a connection that still
                    # holds a transaction is closed by the pool on release.
                    await conn.rollback()
                except Exception as exc:
                    _dead(conn, "mysql rollback after a failed block failed", exc)
                    dead = True
                raise
            else:
                # The exit decision happens exactly once, here: commit for ``commit_on_exit``,
                # rollback otherwise. The return path never re-touches transaction state.
                try:
                    if commit_on_exit:
                        await conn.commit()
                    else:
                        await conn.rollback()
                except Exception as exc:
                    _dead(conn, "mysql exit commit or rollback failed", exc)
                    dead = True
        finally:
            await _return(conn, pool if pooled else None, dead=dead)


async def _return(conn: Any, pool: Any, *, dead: bool = False) -> None:
    """Give one connection back, cleanly. Never raises: the borrower's result stands.

    Transaction state belongs to the borrowing context manager, which has already committed or
    rolled back exactly once. This only releases (pooled) or closes (unpooled) — a committed
    connection goes back to the pool untouched, so it is reused, not discarded. The driver's own
    release() is the authority on pool hygiene: it closes a connection that still holds an open
    transaction, so no status check is needed here. A connection the borrower marked dead is closed
    rather than released, so the pool never serves it again.
    """
    if dead or getattr(conn, "closed", False):
        # Nothing to release: the socket is already gone or was closed deliberately.
        return
    if pool is None:
        await _close_quietly(conn)
        return
    try:
        # release() is synchronous and returns a resolved future; await it for the shape.
        await pool.release(conn)
    except Exception:
        log.warning("releasing a mysql connection to its pool failed", exc_info=True)
        with suppress(Exception):
            conn.close()


async def _close_quietly(conn: Any) -> None:
    """Send the quit packet and close the socket. Never raises."""
    try:
        await conn.ensure_closed()
    except Exception:  # noqa: BLE001 - the connection is gone either way; fall back to the socket close
        log.warning("closing a mysql connection failed", exc_info=True)
        with suppress(Exception):
            conn.close()
