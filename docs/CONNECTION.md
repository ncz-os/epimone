# Connection layer

`epimone.connection` is the shared contract between a product's domain repositories and a database.
MNEMOS and Hive each keep their own repositories (memories and jobs). Both borrow a transaction
from an epimone `Backend` and speak one surface.

## The contract

| Piece | Meaning |
|---|---|
| `Backend` | `init()`, `close()`, `connection(*, commit_on_exit=False)`. `connection()` is an async context manager that lends a transaction. The caller commits; uncommitted work is rolled back when the block ends or raises. `commit_on_exit=True` commits on a clean exit, for blocks that are one unit of work. |
| `Transaction` | `execute(sql, params)`, `executemany`, `commit`, `rollback`. SQL uses `?` placeholders; the backend translates them for its driver. |
| `NestableTransaction` | A `Transaction` that also has `savepoint()` and `raw_connection()`. |
| `Cursor` | `rowcount`, `fetchone`, `fetchall`, `close`, `async for`. |
| `ExecuteResult` | What `execute` returns: await it for the cursor, or use it as an async context manager. This is the aiosqlite shape Hive's bus already uses. |

Savepoint names are unique within a transaction (`SavepointNames`), so an inner rollback never
unwinds an outer scope. A failed statement inside a savepoint leaves the outer transaction usable on
every backend, including PostgreSQL, which aborts a whole transaction on any error.

The contract merges the two product surfaces: Hive's `Transaction` (`execute`, `executemany`,
`commit`, `rollback`, aiosqlite-shaped cursors) and MNEMOS's `Transaction` / `NestableTransaction`
(`commit`, `rollback`, `savepoint`, `raw_connection`).

## Product hooks (PostgreSQL)

`PostgresBackend(dsn, rewrite=..., hooks_factory=...)`. `rewrite` maps each SQL string before placeholder
translation (Hive renames its JSON helper functions there). `StatementHooks.statement(sql, kind)` sees every
statement with its `classify_statement` kind (`read`, `read_locking`, `control`, `write`) and
`transaction_ended()` fires after commit or rollback; Hive's lock-order bookkeeping hangs off these.

## PostgreSQL version gates (`epimone.pgversion`)

`server_version_num(conn)` reads the server version once; `supports(feature, version_num)` gates the PostgreSQL 19
features, and each helper returns SQL for the version it is given:

| Helper | 19 and newer | Before 19 |
|---|---|---|
| `repack_sql(table, v)` | `REPACK table`; `concurrently=True` gives `REPACK (CONCURRENTLY) table` (no `wal_level` change needed) | `VACUUM (FULL) table`; `concurrently=True` raises, there is no concurrent form |
| `insert_or_get_sql(insert, keys, v)` | `ON CONFLICT (keys) DO SELECT RETURNING ...`, nothing written | no-op `DO UPDATE`, which writes a row version |
| `wait_for_lsn_sql(lsn, v)` | `WAIT FOR LSN '...' WITH (TIMEOUT, NO_THROW)`, standby only | `None`: read without waiting |

Checked against PostgreSQL 16.15 and 19.0, including that the 19 statements are syntax errors on 16.

`borrow_connection(pool)` lends one asyncpg connection with a shielded, bounded release and terminates it after a
fatal driver error, for products that keep native asyncpg repositories (MNEMOS).

## What stays with the products

Domain repositories, schemas, pool sizing, lock-order policy (Hive's `LockOrderError`), and any
statement a product writes for one backend. A product can reach the driver through
`raw_connection()` where a capability has no shared surface yet.

## Backends

| Backend | State |
|---|---|
| SQLite (`epimone.sqlite_backend`) | Reference implementation, contract-tested. |
| PostgreSQL (`epimone.postgres_backend`) | Ported from Hive's `_PgConnection`: lazy BEGIN, `?` to `$n`, typed `IS NULL` binds, rowcount from the command tag, fatal driver errors discard the connection, per-loop pool, `executescript`. Contract-tested on PostgreSQL 16 to 19. |
| MySQL / MariaDB (`epimone.mysql_backend`) | Ported from Hive's MySQL connection wrapper: `?` to `%s` (literal percents escaped), `ON CONFLICT` upserts to `ON DUPLICATE KEY UPDATE`, autocommit off with an explicit BEGIN so savepoints own the transaction, per-loop pool, `executescript`. The MariaDB name selects the same backend and driver. Contract-tested on MariaDB 11. |
| Oracle (`epimone.oracle_backend`) | Ported from Hive's `OracleConnection`: `?` to `:n`, trailing `LIMIT` to `FETCH FIRST ... ROWS ONLY`, row normalisation from `epimone.binds`, Oracle-style savepoints (no `RELEASE`), a broken client session (`oracledb.InterfaceError`) discards the connection while ordinary SQL errors leave it usable, per-loop pool, `executescript`. Contract-tested with `EPIMONE_TEST_ORACLE_DSN`. |
| Db2 (`epimone.db2_backend`) | Ported from Hive's `_Db2Connection`: one synchronous `ibm_db_dbi` connection per borrow, every driver call on a worker thread, `?` placeholders passed through (the CLI binds them directly), lazy transaction that reopens after commit or rollback, rows normalized through `epimone.binds`, `executescript` over Db2 statement splitting. Contract-tested when `EPIMONE_TEST_DB2_DSN` is set. |

## Order of adoption

Hive adopts first (operator decision 2026-11-29), one backend at a time (PostgreSQL next) with
`tests/persistence_contract` unchanged, then MNEMOS. Neither product changes its public repository
API or schema.

## Tests

`tests/test_connection.py` is the contract: protocol conformance, awaitable and context `execute`,
`executemany`, commit and rollback on exit, a failed savepoint leaving the outer transaction usable,
nested savepoints, `raw_connection`, and refusal before `init`. Each ported backend must pass the same
cases. SQLite runs always; PostgreSQL, MySQL and MariaDB run when their DSN env var is set
(`EPIMONE_TEST_POSTGRES_DSN`, `EPIMONE_TEST_MYSQL_DSN`, `EPIMONE_TEST_MARIADB_DSN`).
`tests/test_mysql_backend.py` adds the MySQL pieces that need no server (placeholder and upsert
translation, lazy BEGIN, savepoint scope, pool release and close) plus a server check when
`EPIMONE_TEST_MYSQL_DSN` is set.
