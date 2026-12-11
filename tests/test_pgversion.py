"""PostgreSQL version gates and statements. Server checks run when EPIMONE_TEST_POSTGRES_DSN is set."""

from __future__ import annotations

import asyncio
import os

import pytest

from epimone.pgversion import (
    PG16,
    PG19,
    insert_or_get_sql,
    repack_sql,
    server_version_num,
    supports,
    wait_for_lsn_sql,
)

DSN = os.environ.get("EPIMONE_TEST_POSTGRES_DSN", "").strip()
needs_server = pytest.mark.skipif(not DSN, reason="needs EPIMONE_TEST_POSTGRES_DSN")


def test_supports_follows_the_version_number():
    assert supports("repack", PG19) and not supports("repack", 180007)
    assert supports("on_conflict_do_select", 190001)
    assert not supports("wait_for_lsn", PG16)
    with pytest.raises(ValueError):
        supports("nonsense", PG19)


def test_repack_sql_falls_back_to_vacuum_full():
    assert repack_sql("memories", PG19) == 'REPACK "memories"'
    assert repack_sql("public.memories", PG19, verbose=True) == 'REPACK (VERBOSE) "public"."memories"'
    assert repack_sql("memories", PG16) == 'VACUUM (FULL) "memories"'
    assert repack_sql("memories", PG16, verbose=True) == 'VACUUM (FULL, VERBOSE) "memories"'


def test_repack_concurrently_is_19_only():
    assert repack_sql("t", PG19, concurrently=True) == 'REPACK (CONCURRENTLY) "t"'
    assert repack_sql("t", PG19, concurrently=True, verbose=True) == 'REPACK (CONCURRENTLY, VERBOSE) "t"'
    with pytest.raises(ValueError, match="19"):
        repack_sql("t", PG16, concurrently=True)


@pytest.mark.parametrize("bad", ["a;drop table x", "a b", "", "a.b.c", '"a"', "a-b"])
def test_repack_rejects_anything_but_plain_names(bad):
    with pytest.raises(ValueError):
        repack_sql(bad, PG19)


def test_insert_or_get_uses_do_select_on_19_and_a_noop_update_before():
    base = "INSERT INTO t (id, v) VALUES ($1, $2)"
    assert insert_or_get_sql(base, ("id",), PG19) == base + ' ON CONFLICT ("id") DO SELECT RETURNING *'
    old = insert_or_get_sql(base + ";", ("id", "k"), PG16, returning="id, v")
    assert old == base + ' ON CONFLICT ("id", "k") DO UPDATE SET "id" = EXCLUDED."id" RETURNING id, v'


def test_insert_or_get_rejects_bad_conflict_columns():
    with pytest.raises(ValueError):
        insert_or_get_sql("INSERT INTO t VALUES (1)", ("id; x",), PG19)
    with pytest.raises(ValueError):
        insert_or_get_sql("INSERT INTO t VALUES (1)", (), PG19)


def test_wait_for_lsn_is_none_before_19_and_validates_the_lsn():
    assert wait_for_lsn_sql("0/16B3748", PG16) is None
    assert wait_for_lsn_sql("0/16B3748", PG19) == "WAIT FOR LSN '0/16B3748' WITH (NO_THROW)"
    assert wait_for_lsn_sql("A/FF", PG19, timeout_ms=250) == "WAIT FOR LSN 'A/FF' WITH (TIMEOUT '250ms', NO_THROW)"
    with pytest.raises(ValueError):
        wait_for_lsn_sql("0/0'; drop table x; --", PG19)


async def _with_conn(fn):
    import asyncpg

    conn = await asyncpg.connect(DSN)
    try:
        return await fn(conn)
    finally:
        await conn.close()


@needs_server
def test_the_statements_run_on_the_server_that_supports_them():
    async def go(conn):
        version = await server_version_num(conn)
        await conn.execute("create table if not exists epimone_pv (id int primary key, v text)")
        try:
            await conn.execute(repack_sql("epimone_pv", version))
            if supports("repack", version):
                await conn.execute(repack_sql("epimone_pv", version, concurrently=True))
            sql = insert_or_get_sql(
                "INSERT INTO epimone_pv (id, v) VALUES ($1, $2)", ("id",), version, returning="id, v"
            )
            first = await conn.fetchrow(sql, 1, "a")
            again = await conn.fetchrow(sql, 1, "b")
            assert tuple(first) == (1, "a")
            # Before 19 the no-op update returns the incoming row's values for non-key columns it did not touch.
            assert again["id"] == 1
            if supports("on_conflict_do_select", version):
                assert again["v"] == "a"
            wait = wait_for_lsn_sql("0/0", version)
            if wait is None:
                assert not supports("wait_for_lsn", version)
            else:
                assert await conn.fetchval(wait) == "not in recovery"
        finally:
            await conn.execute("drop table if exists epimone_pv")
        return version

    version = asyncio.run(_with_conn(go))
    assert version >= PG16


@needs_server
def test_unsupported_statements_really_fail_before_19():
    async def go(conn):
        version = await server_version_num(conn)
        if version >= PG19:
            return
        for sql in ("repack pg_class", "wait for lsn '0/0'"):
            with pytest.raises(Exception, match="syntax"):
                await conn.execute(sql)

    asyncio.run(_with_conn(go))
