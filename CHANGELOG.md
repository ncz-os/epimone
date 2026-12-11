# Changelog

All notable changes to this project are documented in this file.

## Unreleased

- Added the MySQL and MariaDB connection backend (`epimone.mysql_backend`), ported from Hive's MySQL
  connection wrapper: `?` placeholders become `%s` with literal percents escaped, `ON CONFLICT` upserts
  become `ON DUPLICATE KEY UPDATE`, the connection opens with autocommit off so the contract's explicit
  BEGIN, COMMIT, ROLLBACK and savepoints own the transaction, and the pool is bound to the event loop
  that created it. The MariaDB name selects the same backend and driver.
- Parametrized the connection contract tests (`tests/test_connection.py`) for MySQL and MariaDB, which
  run when `EPIMONE_TEST_MYSQL_DSN` or `EPIMONE_TEST_MARIADB_DSN` is set, and added fake-based unit
  tests (`tests/test_mysql_backend.py`) that run everywhere.
- Added the Oracle connection backend (`epimone.oracle_backend`, over oracledb thin async): contract `?` placeholders become `:n` binds with a trailing `LIMIT` rewritten to `FETCH FIRST ... ROWS ONLY`, Oracle-style savepoints, and per-loop pooling. Contract tests in `tests/test_connection.py` now cover Oracle when `EPIMONE_TEST_ORACLE_DSN` is set, with fake-driver tests in `tests/test_oracle_backend.py` that run everywhere.
- Oracle connections are discarded only on `oracledb.InterfaceError`, a broken client session. `oracledb.DatabaseError` is the base of every server-side SQL error, so discarding on it dropped healthy pooled connections on an ordinary constraint violation and broke the savepoint scope with them.
- Oracle `executemany` runs the product `rewrite` hook once instead of twice, reports the row count the driver returned rather than always the batch size, and refuses `str`, `bytes` and mapping rows instead of splitting them into character tuples or key tuples.
- Oracle `executescript` refuses a discarded connection even when the script holds no statement, and `OracleBackend.close()` forces the pool shut when a connection is still borrowed, instead of leaking it unclosed.
- Added the Db2 connection backend (`epimone.db2_backend`): one `ibm_db_dbi` connection per borrow,
  every driver call on a worker thread, `?` placeholders passed through, lazy transactions that
  reopen after commit or rollback, and `executescript` over Db2 statement splitting. The contract
  tests run on Db2 when `EPIMONE_TEST_DB2_DSN` is set; driver-free tests run everywhere.
- Db2 `SAVEPOINT` statements carry the `ON ROLLBACK RETAIN CURSORS` clause Db2 requires, and statements without a result set (DDL and DML) no longer try to fetch rows.
- The MySQL and MariaDB backend ends its exit transaction without reopening one, so the pool keeps the connection instead of discarding it on release.
- The Oracle backend no longer awaits the close of a pool whose event loop is already closed.
