"""IBM Db2 backend for the connection contract, over ibm_db_dbi.

Ported from Hive's ``hive/persistence/db2.py`` connection layer. ``ibm_db_dbi`` is synchronous,
so every driver call runs on a worker thread. ``?`` placeholders pass through unchanged: the Db2 CLI
binds them directly. The reference ``LIMIT``/``FETCH FIRST`` translation and the statement adapter
stay in :mod:`epimone.dialect` and :mod:`epimone.migrate`; this module is transport only.

The transaction starts on the first statement. Commit ends it and the next statement starts a new
one, so one borrow spans several transactions. A failed borrow rolls the transaction back, keeping
an uncommitted state (and its locks) off the next borrower.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from .backends import parse_dsn, require_driver
from .binds import normalize_db2_row
from .connection import (
    Backend,
    ExecuteResult,
    NestableTransaction,
    RowCursor,
    SavepointNames,
    savepoint_scope,
)
from .migrate import split_db2_statements

log = logging.getLogger("epimone.db2")


async def _io(func: Callable[[], Any]) -> Any:
    """Run one blocking driver call on a worker thread."""
    return await asyncio.to_thread(func)


async def _close_quietly(func: Callable[[], Any], what: str) -> None:
    """Close a cursor or connection without letting a cleanup failure replace the error in flight.

    An ordinary cleanup failure (:class:`Exception`) is logged and swallowed: a connection that
    will not close has leaked, and an operator needs to hear about it, but it must not replace the
    error the borrow is already ending on.

    Cancellation and interrupts are different. ``asyncio.CancelledError`` and ``KeyboardInterrupt``
    are :class:`BaseException`, and the asyncio contract is that they must keep propagating:
    swallowing one here would drop a cancel the loop or the caller just issued and can leave the
    task in a broken state. So they are logged too, then re-raised. The helper hides cleanup noise,
    not a cancellation.
    """
    try:
        await _io(func)
    except asyncio.CancelledError:
        log.warning("closing the db2 %s was cancelled", what, exc_info=True)
        raise
    except KeyboardInterrupt:
        log.warning("closing the db2 %s was interrupted", what, exc_info=True)
        raise
    except Exception:
        log.warning("closing the db2 %s failed", what, exc_info=True)


class _StateGuard:
    """Guards the transaction-state transition against re-entrant entry.

    ``_begin`` probes through ``_run`` and ``_run`` calls ``_begin``, so one caller enters the
    transition recursively. A depth counter handles that re-entry, which an :class:`asyncio.Lock`
    cannot: it would deadlock on the probe, and it binds to the loop that first awaited it, so a
    transaction object reused across event loops would await a lock that can never be released.

    This is not a concurrency primitive. One task drives one transaction, as on every other backend
    here, because the driver reports ``threadsafety = 0``; concurrent statements on one Db2
    connection are the caller's error to prevent, not one this class can serialise away.
    """

    def __init__(self) -> None:
        self._depth = 0

    @property
    def busy(self) -> bool:
        return self._depth > 0

    async def __aenter__(self) -> _StateGuard:
        self._depth += 1
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._depth -= 1


class Db2Transaction:
    """One ibm_db_dbi connection used as a transaction. The transaction starts on the first statement.

    One task drives one transaction at a time, as on every other backend here. The driver reports
    ``threadsafety = 0``, so a connection carries one statement at a time; the transaction offers no
    in-process mutual exclusion, because none is available that would also survive being reused
    across event loops. Callers that fan statements out over one borrow must serialise them.

    ``_begin`` probes through ``_run``, and ``_run`` calls ``_begin``, so the transaction-state
    transition is re-entrant: ``_state`` is a depth counter rather than an :class:`asyncio.Lock`,
    which would deadlock on that re-entry and bind to whichever loop first awaited it.
    """

    def __init__(self, conn: Any, *, rewrite: Callable[[str], str] | None = None):
        self._conn = conn
        self._rewrite = rewrite or (lambda sql: sql)
        self._names = SavepointNames()
        self._open = False
        self._state = _StateGuard()

    def _translate(self, sql: str) -> str:
        # ibm_db_dbi binds question marks directly; products rewrite through the hook.
        return self._rewrite(sql)

    def execute(self, sql: str, params: Any = None) -> ExecuteResult:
        return ExecuteResult(self._run(sql, params))

    async def _run(self, sql: str, params: Any = None) -> RowCursor:
        await self._begin()
        translated = self._translate(sql)
        values = tuple(params or ())
        holder: list[Any] = []

        def go() -> Any:
            cursor = self._conn.cursor()
            # Publish the cursor before the statement runs: an execute that raises would otherwise
            # leave it open, with nothing outside this closure able to close it.
            holder.append(cursor)
            if values:
                cursor.execute(translated, values)
            else:
                cursor.execute(translated)
            return cursor

        try:
            cursor = await _io(go)
            if getattr(cursor, "description", "") is None:
                # DDL and DML produce no result set; fetching would raise in ibm_db_dbi.
                count = cursor.rowcount
                return RowCursor(rowcount=count if isinstance(count, int) and count >= 0 else 0)
            rows = [await normalize_db2_row(row) for row in await _io(cursor.fetchall)]
            return RowCursor(rows, rowcount=len(rows))
        finally:
            # A cursor that fails to close must not replace the error in flight.
            if holder:
                await _close_quietly(holder[0].close, "cursor")

    async def executemany(self, sql: str, seq_of_params: Any) -> RowCursor:
        seq = [tuple(p) for p in seq_of_params]
        if not seq:
            return RowCursor()
        await self._begin()
        translated = self._translate(sql)
        holder: list[Any] = []

        def go() -> Any:
            cursor = self._conn.cursor()
            holder.append(cursor)
            cursor.executemany(translated, seq)
            return cursor

        try:
            await _io(go)
            return RowCursor(rowcount=len(seq))
        finally:
            if holder:
                await _close_quietly(holder[0].close, "cursor")

    async def executescript(self, script: str) -> RowCursor:
        await self._begin()
        for statement in split_db2_statements(script):
            await self.execute(statement)
        return RowCursor()

    async def _begin(self) -> None:
        # ibm_db_dbi connections are autocommit-off, so the first statement of a borrow or of a
        # statement after commit/rollback opens a new transaction. The probe goes through _run,
        # which calls _begin: the re-entered call sees the transition already in flight and
        # returns, rather than probing again or recursing.
        if self._open or self._state.busy:
            return
        async with self._state:
            await self._run("VALUES 1")
            # Only a probe that reached the server opened a transaction: a failed one leaves the
            # next statement to try again rather than run outside a transaction.
            self._open = True

    async def commit(self) -> None:
        async with self._state:
            if self._open:
                await _io(self._conn.commit)
            self._open = False

    async def rollback(self) -> None:
        async with self._state:
            if self._open:
                await _io(self._conn.rollback)
            self._open = False

    def savepoint(self):
        # Db2 requires the ON ROLLBACK RETAIN CURSORS clause on every SAVEPOINT statement.
        return savepoint_scope(self, self._names, open_suffix=" ON ROLLBACK RETAIN CURSORS")

    def raw_connection(self) -> Any:
        return self._conn


class Db2Backend(Backend):
    """One ibm_db_dbi connection per borrow. The driver is synchronous, so calls are threaded."""

    def __init__(
        self,
        dsn: str,
        *,
        rewrite: Callable[[str], str] | None = None,
        connect: Callable[..., Any] | None = None,
    ):
        super().__init__("db2")
        self.dsn = dsn
        self._rewrite = rewrite
        self._connect = connect
        self._ready = False

    async def init(self) -> None:
        require_driver("db2")
        self._ready = True

    async def close(self) -> None:
        self._ready = False

    def _dsn_string(self) -> str:
        if "://" in self.dsn:
            return parse_dsn("db2", self.dsn)["dsn"]
        # A cataloged data-source name: the driver prefixes it with DSN= itself.
        return self.dsn

    def _open_connection(self) -> Any:
        if self._connect is not None:
            return self._connect(self._dsn_string())
        ibm_db_dbi = require_driver("db2")
        return ibm_db_dbi.connect(self._dsn_string(), "", "")

    @asynccontextmanager
    async def connection(self, *, commit_on_exit: bool = False) -> AsyncIterator[NestableTransaction]:
        if not self._ready:
            raise RuntimeError("Call init() before borrowing a connection.")
        conn = await asyncio.to_thread(self._open_connection)
        # Take ownership of the connection before anything that can raise: a failure while building
        # the transaction would otherwise leave an open connection with no borrow to close it.
        try:
            tx = Db2Transaction(conn, rewrite=self._rewrite)
            try:
                yield tx
            except BaseException:
                try:
                    await tx.rollback()
                except BaseException:
                    log.warning(
                        "rollback after a failed db2 borrow failed; the connection is discarded", exc_info=True
                    )
                raise
            else:
                try:
                    if commit_on_exit:
                        await tx.commit()
                    else:
                        await tx.rollback()
                except BaseException:
                    log.warning("ending a clean db2 borrow failed; the connection is discarded", exc_info=True)
                    raise
        finally:
            # The one and only close. A borrow owns its connection for its whole life, so no other
            # path closes it, and a close that fails must never replace the error already in flight.
            await _close_quietly(conn.close, "connection")
