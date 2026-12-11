# Stage 1 — shared persistence primitives

The standalone package lives in `src/epimone/`. All six modules are ready for testing in this repository. Hive and MNEMOS still use their original implementations for every backend. Product schemas, repository APIs, connection pools, transaction policy and migration execution stay with their owners.

## Port inventory

The source revisions were Hive `3bd06dc0876edeb519215bf774b9b392b8b3e1d0` and MNEMOS `42de1ba0ddf535acdf2cbb751dd1342920cbefd7`. Paths below are relative to the named product.

| Engine functions | Source file and function | Port boundary |
|---|---|---|
| `backends.normalize_backend`, `require_driver` | Hive `hive/persistence/factory.py:get_hive_repository` and lazy imports in `mysql.py:MySqlHiveRepository.connection`, `oracle.py:OracleHiveRepository.init`, `db2.py:_Db2Pool._open`, `postgres.py:PostgresHiveRepository.init` | Registry and import gates. SQLite requires aiosqlite. MariaDB uses the MySQL driver and extra. The other extras are postgres, oracle and db2. |
| `backends.parse_mysql_dsn`, `parse_oracle_dsn`, `parse_db2_dsn`, `db2_dsn_string`, `parse_dsn` | Hive `hive/persistence/mysql.py:MySqlHiveRepository.connection`, `oracle.py:_parse_oracle_url`, `db2.py:_parse_db2_dsn,_dsn_string` and MNEMOS `mnemos/persistence/mysql.py:_parse_mysql_dsn`, `mariadb.py:_parse_mariadb_dsn`, `oracle.py:_parse_oracle_dsn`, `db2.py:_parse_db2_dsn` | Driver endpoint arguments. Hive's MySQL session initialization and MNEMOS's charset stay in their adapters. Oracle accepts a caller-selected default service. Db2 accepts a catalog name or URL and takes its default database from the caller. PostgreSQL passes its DSN to asyncpg. SQLite accepts paths and file URIs. |
| `dialect.to_numbered`, `to_format`, `mysql_upsert`, `postgres_ddl`, `mysql_ddl` | Hive `hive/persistence/dialect.py`, same five function names | Existing raw SQL transforms, including MySQL percent escaping and the source's narrow upsert grammar. The characterisation suite pins their literal and case handling. |
| `dialect.to_oracle_binds`, `rewrite_placeholders` | Hive `hive/persistence/oracle.py:_replace_qmarks` plus the preceding placeholder functions | Oracle numbers positional binds. SQLite and Db2 retain question marks. |
| `dialect.rewrite_limit` | Hive `hive/persistence/oracle.py:_rewrite_limit` and `db2.py:_adapt_sql` | Applied after placeholder translation. Oracle retains a bound limit. Db2 renders an integer literal and removes that bind from the arguments. |
| `dialect.upsert_sql`, `table_ddl` | Hive `hive/persistence/oracle.py:_translate_upsert`, `db2.py:_adapt_sql`, `spend.py:table_ddl` | New single-row upsert builder takes the table, insert columns, conflict keys and incoming columns to update. Portable table definitions accept the source's `{wide}` and `{real}` type markers. Hive still owns its table-specific MERGE branches and hand-written Oracle and Db2 schemas. |
| `migrate.split_statements`, `split_postgres_statements`, `split_oracle_statements`, `split_db2_statements` | Hive `hive/persistence/postgres.py:split_sql_script` and MNEMOS `mnemos/persistence/schema.py:split_postgres_statements,_split_semicolon_statements,split_oracle_statements,split_db2_statements,_uses_db2_at_terminator,_split_db2_at_statements` | Generic splitting recognizes comments, strings and quoted identifiers. Native migrations retain PostgreSQL dollar bodies, Oracle's SQL*Plus line and slash delimiters and Db2's CLP terminator. |
| `migrate.split_mysql_statements`, `strip_mysql_leading_comments`, `split_migration_sql` | MNEMOS `mnemos/persistence/mysql.py:_split_mysql_statements,_strip_leading_comments` | Keeps compound trigger bodies intact. The dispatcher selects native splitting for each backend, including SQLite triggers and the MariaDB alias. |
| `migrate.render_migration_sql` | MNEMOS `mnemos/persistence/schema.py:render_migration_sql` | Reads a UTF-8 template or selects one from a backend-to-path mapping. Substitutions are trusted caller-supplied DDL fragments. Embedding dimensions, index parameters and MNEMOS's legacy index rewrite remain product policy. |
| `binds.materialize_value`, `row_to_dict`, `fetch_all_dicts`, `coerce_text`, `coerce_json` | MNEMOS `mnemos/persistence/oracle_helpers.py:_materialize_value,_row_to_dict,_fetch_all_dicts,_call` and `types.py:_coerce_text,_coerce_json` | Materializes sync or async LOBs while their cursor is open. Handles decoded JSON, text, and byte-backed values. |
| `binds.oracle_json_text`, `oracle_json_value`, `oracle_json_list_text`, `set_clob_inputs` | MNEMOS `mnemos/persistence/oracle.py:_json_text,_json_value,_json_list_text,OracleMorpheusRepository._set_morpheus_clob_inputs` and `db2.py:Db2MorpheusRepository._set_morpheus_clob_inputs` | Preserves compact JSON encoding, fallbacks and named Oracle CLOB hints. Db2 binds strings directly. |
| `binds.normalize_oracle_row`, `normalize_db2_row` | Hive `hive/persistence/oracle.py:_plain_json,BackendCursor._normalize_row` and `db2.py:_Db2Cursor._json_default,_Db2Cursor._normalize_row` | Preserves the two native row formats, including Oracle RAW UUIDs, decimal handling and threaded Db2 LOB reads. The Oracle native JSON fast path is opt-in. |
| `errors.classify_error`, `is_integrity_error`, `is_duplicate_error`, `is_retryable_error` | MNEMOS `mnemos/persistence/oracle.py:_is_unique_violation`, `mysql.py:_mysql_errno,_is_unique_violation`, `base.py:is_duplicate_memory_error` | New cross-driver classifier uses structured native diagnostics first, including SQLite extended codes and PostgreSQL SQLSTATE. Duplicate is a subset of integrity. Retryable means recognized transaction contention. Callers own rollback and retry policy. |
| `testing.ContractBackend`, `contract_backend` | Hive `tests/persistence_contract/conftest.py:backend,_make_repo` | A pytest fixture supplies the name, DSN and driver. SQLite always gets a private database path. Each server case opts in through a dedicated test DSN. |

## Running the contracts

Run `uv run pytest` at the repository root. To opt into a server contract, install the corresponding extra and use a dedicated test database. For example, set `EPIMONE_TEST_POSTGRES_DSN` and run `uv run --extra postgres pytest`. The other variables are `EPIMONE_TEST_ORACLE_DSN`, `EPIMONE_TEST_DB2_DSN`, `EPIMONE_TEST_MYSQL_DSN` and `EPIMONE_TEST_MARIADB_DSN`. Both MySQL-family endpoints use `--extra mysql`. An explicitly configured endpoint must load its driver and complete the query. A missing DSN yields a visible skip.

To run the PostgreSQL contract against every supported major (16 to 19, pgvector images) in throwaway containers, run `EPIMONE_PYTHON=.venv/bin/python scripts/pg_matrix.sh [major ...]`. It needs podman or docker, starts each container with `--rm` and a random password, and stops them on exit.

A consumer test suite can register `pytest_plugins = ["epimone.testing"]` in its top-level `conftest.py` and request the `contract_backend` fixture. The standalone contract binds and reads back an integer over each driver's native connection. Consumer suites supply their own domain workload and test database isolation.

Hive inputs come from `test_dialect_characterisation_20261102.py`, `test_mysql_characterisation_20261102.py`, `tests/persistence_contract/test_persistence_contract_dialect.py` and `tests/test_perf_native_json.py`. The MySQL PRAGMA assertion pins Hive's existing output. The generic splitter separately tests semicolons inside literals and comments. A comparison of the six shared Hive table definitions across five backends matched all 30 source outputs byte for byte.

MNEMOS inputs include `tests/test_oracle_json_20261107.py`, `test_oracle_json_value_20261107.py`, `test_worker_lifecycle_ops_lobs.py`, the Oracle and Db2 session/event cases under `tests/persistence/`, `test_db2_migration_syntax.py`, `test_mysql_trigger_splitter.py`, `test_morpheus_phase_abc_dialects.py`, `test_schema_standup.py`, `test_federation_journal_compaction_sql.py` and `test_f10_index_hygiene_and_limit_caps.py`. Ten migration inputs are included in `tests/fixtures/migrations/`. A separate comparison matched the source statement lists, including their text and boundaries, on 137 PostgreSQL, 73 Oracle, 72 Db2 and 27 MySQL/MariaDB files (1,744 statements total).

## Next step in Hive

1. Select a reviewed engine commit and tag it. Implement `scripts/vendor_epimone.sh <tag>` in Hive. Resolve the exact Git tag in a local EPIMONE source checkout. Read its `src/epimone` tree directly from Git so untracked files and local edits cannot enter the copy.
2. Replace the contents of `vendor/epimone/` with the contents of that tagged subtree, preserving paths, modes and bytes. Write two fields to `vendor/epimone/VERSION`, the exact tag and the Git tree object ID from `git rev-parse "refs/tags/${tag}:src/epimone"`. The tree ID excludes the generated VERSION file.
3. Add a drift test that resolves the recorded tag from the pinned source repository available in CI, checks its subtree ID against VERSION, and compares every vendored path, mode and byte against that tree. Exercise changed content, an added file and a missing file. CI needs the tagged source. Runtime loads the vendored package locally.
4. Move Hive call sites one backend at a time. Keep `tests/persistence_contract` and the root characterisation tests as the acceptance gate at each switch. Keep existing connection, transaction and domain-specific SQL behavior at the call sites. MNEMOS adoption follows Hive in design step 3.

The first vendor tag and the disposable server endpoints for the pre-adoption contract run remain open.

## Review notes (2026-11-29)

A review of stage 1 by a different model family raised these points about behaviour the port reproduces from its sources. They are
kept identical to the sources here and are candidates for a later, deliberate change in both products:
- `binds._plain_json` accepts integers in the range [-2**63, 2**64) as plain JSON (Hive `oracle.py:_plain_json`).
- `dialect.rewrite_limit` recognises `LIMIT <int>` and `LIMIT :n` after placeholder translation (Hive `oracle.py:_rewrite_limit`).
- The generic semicolon splitter treats a statement made only of a block comment as executable (MNEMOS `schema.py:_split_semicolon_statements`).

Fixed in the port: `split_mysql_statements` upper-cased `begin`/`end` keywords in its output; it now preserves the
original text byte for byte, as the MNEMOS splitter does.
