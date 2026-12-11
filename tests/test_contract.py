"""A single read-only driver contract for every configured test database."""

import asyncio
from contextlib import closing

from epimone.backends import parse_dsn
from epimone.dialect import rewrite_placeholders


def test_bound_scalar_round_trip(contract_backend):
    target = contract_backend
    name, driver = target.name, target.driver
    kwargs = parse_dsn(name, target.dsn)
    sql = {"oracle": "SELECT ? FROM dual", "db2": "VALUES CAST(? AS INTEGER)"}.get(
        name, "SELECT ?"
    )
    sql = rewrite_placeholders(name, sql)

    async def scalar():
        if name == "sqlite":
            async with (
                driver.connect(**kwargs) as conn,
                conn.execute(sql, (42,)) as cur,
            ):
                return (await cur.fetchone())[0]
        if name == "postgres":
            conn = await driver.connect(**kwargs)
            try:
                # An explicit type is required for an uncontextualised PostgreSQL bind.
                return await conn.fetchval(sql + "::integer", 42)
            finally:
                await conn.close()
        if name == "mysql":
            conn = await driver.connect(**kwargs)
            try:
                async with conn.cursor() as cur:
                    await cur.execute(sql, (42,))
                    return (await cur.fetchone())[0]
            finally:
                conn.close()
        if name == "oracle":
            async with driver.connect_async(**kwargs) as conn:
                with conn.cursor() as cur:
                    await cur.execute(sql, (42,))
                    return (await cur.fetchone())[0]
        with closing(driver.connect(**kwargs)) as conn, closing(conn.cursor()) as cur:
            cur.execute(sql, (42,))
            return cur.fetchone()[0]

    assert asyncio.run(scalar()) == 42
