"""Connection contract. Runs on SQLite always, and on a server engine when its DSN env var is set.

Each server case opts in through its own variable: ``EPIMONE_TEST_POSTGRES_DSN``,
``EPIMONE_TEST_MYSQL_DSN``, ``EPIMONE_TEST_MARIADB_DSN``, ``EPIMONE_TEST_ORACLE_DSN`` or
``EPIMONE_TEST_DB2_DSN``.
"""

from __future__ import annotations

import asyncio
import functools
import os
import uuid

import pytest

from epimone.connection import Cursor, NestableTransaction, SavepointNames, Transaction, savepoint_scope
from epimone.errors import ErrorKind, classify_error
from epimone.db2_backend import Db2Backend
from epimone.mysql_backend import MySqlBackend
from epimone.oracle_backend import OracleBackend
from epimone.postgres_backend import PostgresBackend
from epimone.sqlite_backend import SqliteBackend


def sync(fn):
    """Run an async test without a plugin; pytest still sees a plain function with its fixtures."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@pytest.fixture(params=("sqlite", "postgres", "mysql", "mariadb", "oracle", "db2"))
def make_backend(request, tmp_path):
    """Return an async factory for a backend with an empty table ``t`` (id integer not null primary key, v varchar(200))."""
    if request.param == "sqlite":
        dsn = str(tmp_path / "c.sqlite3")
    else:
        variable = f"EPIMONE_TEST_{request.param.upper()}_DSN"
        dsn = os.environ.get(variable, "").strip()
        if not dsn:
            pytest.skip(f"Set {variable} to run the {request.param} contract.")
    table = f"t_{uuid.uuid4().hex[:12]}"
    created: list = []

    def make():
        if request.param == "sqlite":
            return SqliteBackend(dsn)
        if request.param == "postgres":
            return PostgresBackend(dsn)
        if request.param == "oracle":
            return OracleBackend(dsn)
        if request.param == "db2":
            return Db2Backend(dsn)
        return MySqlBackend(dsn)

    async def factory():
        backend = make()
        await backend.init()
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute(f"create table {table} (id integer not null primary key, v varchar(200))")
        created.append(backend)
        backend.table = table
        return backend

    yield factory

    async def drop():
        for backend in created:
            async with backend.connection(commit_on_exit=True) as tx:
                await tx.execute(f"drop table if exists {table}")
            await backend.close()

    if created:
        asyncio.run(drop())


async def _ids(backend) -> list[int]:
    async with backend.connection() as tx, tx.execute(f"select id from {backend.table} order by id") as cur:
        return [r[0] for r in await cur.fetchall()]


@sync
async def test_transaction_satisfies_the_protocols(make_backend):
    backend = await make_backend()
    async with backend.connection() as tx:
        assert isinstance(tx, Transaction)
        assert isinstance(tx, NestableTransaction)
        probe = {"OracleBackend": "select 1 from dual", "Db2Backend": "select 1 from sysibm.sysdummy1"}.get(
            type(backend).__name__, "select 1"
        )
        assert isinstance(await tx.execute(probe), Cursor)


@sync
async def test_execute_is_awaitable_and_an_async_context(make_backend):
    backend = await make_backend()
    t = backend.table
    async with backend.connection() as tx:
        cur = await tx.execute(f"insert into {t} (id, v) values (?, ?)", (1, "a"))
        assert cur.rowcount == 1
        async with tx.execute(f"select v from {t}") as cur:
            assert await cur.fetchall() == [("a",)]
        rows = [row async for row in await tx.execute(f"select v from {t}")]
        assert rows == [("a",)]


@sync
async def test_executemany_inserts_every_row(make_backend):
    backend = await make_backend()
    async with backend.connection(commit_on_exit=True) as tx:
        await tx.executemany(f"insert into {backend.table} (id, v) values (?, ?)", [(1, "a"), (2, "b")])
    assert await _ids(backend) == [1, 2]


@sync
async def test_uncommitted_work_is_rolled_back_when_the_block_ends(make_backend):
    backend = await make_backend()
    async with backend.connection() as tx:
        await tx.execute(f"insert into {backend.table} (id, v) values (1, 'dropped')")
    assert await _ids(backend) == []


@sync
async def test_explicit_commit_persists_and_later_work_stays_transactional(make_backend):
    backend = await make_backend()
    t = backend.table
    async with backend.connection() as tx:
        await tx.execute(f"insert into {t} (id, v) values (1, 'first')")
        await tx.commit()
        await tx.execute(f"insert into {t} (id, v) values (2, 'second')")
        await tx.rollback()
        await tx.execute(f"insert into {t} (id, v) values (3, 'third')")
        await tx.commit()
    assert await _ids(backend) == [1, 3]


@sync
async def test_commit_on_exit_commits_a_clean_block_and_rolls_back_a_failed_one(make_backend):
    backend = await make_backend()
    t = backend.table
    async with backend.connection(commit_on_exit=True) as tx:
        await tx.execute(f"insert into {t} (id, v) values (1, 'kept')")
    with pytest.raises(RuntimeError):
        async with backend.connection(commit_on_exit=True) as tx:
            await tx.execute(f"insert into {t} (id, v) values (2, 'dropped')")
            raise RuntimeError("boom")
    assert await _ids(backend) == [1]


@sync
async def test_a_failed_savepoint_leaves_the_outer_transaction_usable(make_backend):
    backend = await make_backend()
    t = backend.table
    async with backend.connection(commit_on_exit=True) as tx:
        await tx.execute(f"insert into {t} (id, v) values (1, 'outer')")
        with pytest.raises(Exception) as caught:
            async with tx.savepoint():
                await tx.execute(f"insert into {t} (id, v) values (2, 'inner')")
                await tx.execute(f"insert into {t} (id, v) values (1, 'dup')")
        assert classify_error(caught.value) is ErrorKind.DUPLICATE
        await tx.execute(f"insert into {t} (id, v) values (3, 'after')")
    assert await _ids(backend) == [1, 3]


@sync
async def test_nested_savepoints_unwind_only_the_inner_scope(make_backend):
    backend = await make_backend()
    t = backend.table
    async with backend.connection(commit_on_exit=True) as tx, tx.savepoint():
        await tx.execute(f"insert into {t} (id, v) values (1, 'a')")
        with pytest.raises(RuntimeError):
            async with tx.savepoint():
                await tx.execute(f"insert into {t} (id, v) values (2, 'b')")
                raise RuntimeError("inner")
    assert await _ids(backend) == [1]


@sync
async def test_raw_connection_is_the_driver_connection(make_backend):
    backend = await make_backend()
    async with backend.connection() as tx:
        assert tx.raw_connection().__class__.__module__.split(".")[0] in {"aiosqlite", "asyncpg", "aiomysql", "oracledb", "ibm_db_dbi"}


@sync
async def test_the_connection_is_usable_again_after_a_failed_statement_block(make_backend):
    backend = await make_backend()
    with pytest.raises(Exception, match="(?i)no_such_table_here"):
        async with backend.connection() as tx:
            await tx.execute("select * from no_such_table_here")
    assert await _ids(backend) == []


def test_savepoint_names_never_repeat():
    names = SavepointNames()
    assert len({names.next() for _ in range(50)}) == 50


@sync
async def test_cleanup_failure_does_not_replace_the_original_error():
    class Dead:
        async def execute(self, sql):
            if not sql.startswith("SAVEPOINT"):
                raise ConnectionError("gone")

    with pytest.raises(ValueError, match="original"):
        async with savepoint_scope(Dead(), SavepointNames()):
            raise ValueError("original")


@sync
async def test_sqlite_borrowing_before_init_is_refused(tmp_path):
    backend = SqliteBackend(str(tmp_path / "x.sqlite3"))
    with pytest.raises(RuntimeError):
        async with backend.connection():
            pass
