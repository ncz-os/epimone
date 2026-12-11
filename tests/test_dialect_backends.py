"""Cross-backend statements and source fixtures for Hive's MySQL execute path."""

from __future__ import annotations

import sqlite3

import pytest

from epimone.dialect import (
    mysql_ddl,
    mysql_upsert,
    rewrite_limit,
    rewrite_placeholders,
    table_ddl,
    upsert_sql,
)


@pytest.mark.parametrize(
    ("raw", "translated"),
    [
        ("SELECT * FROM t WHERE id=?", "SELECT * FROM t WHERE id=%s"),
        ("SELECT 1", "SELECT 1"),
        (
            "INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a) DO UPDATE SET b=excluded.b",
            "INSERT INTO t (a, b) VALUES (%s, %s) ON DUPLICATE KEY UPDATE b=VALUES(b)",
        ),
        (
            "SELECT a FROM t WHERE note LIKE ? AND pct=?",
            "SELECT a FROM t WHERE note LIKE %s AND pct=%s",
        ),
        ("INSERT INTO t (a, b) VALUES (?, ?)", "INSERT INTO t (a, b) VALUES (%s, %s)"),
        ("INSERT INTO t (a) VALUES (?)", "INSERT INTO t (a) VALUES (%s)"),
    ],
)
def test_mysql_execute_and_executemany_sql(raw, translated):
    # Hive test_mysql_characterisation_20261102.TestMyConnectionExecute / Executemany
    assert mysql_upsert(rewrite_placeholders("mysql", raw)) == translated


def test_mysql_init_schema_sql():
    # Hive TestInitDefaultSchema.test_explicit_schema_string_is_used_verbatim_and_dialect_translated
    schema = "CREATE TABLE a (x TEXT); CREATE INDEX i ON a(x);"
    assert mysql_ddl(schema) == "CREATE TABLE a (x text); CREATE INDEX i ON a(x);"


@pytest.mark.parametrize(
    ("backend", "markers"),
    [
        ("sqlite", "?, ?"),
        ("postgres", "$1, $2"),
        ("mysql", "%s, %s"),
        ("mariadb", "%s, %s"),
        ("db2", "?, ?"),
        ("oracle", ":1, :2"),
    ],
)
def test_qmark_dispatch(backend, markers):
    assert rewrite_placeholders(backend, "SELECT ?, ?") == f"SELECT {markers}"


def test_oracle_qmarks_inside_quotes():
    sql = """SELECT 'a''?b', "?", ?, '"?', "a""?b", ? FROM dual"""
    expected = """SELECT 'a''?b', "?", :1, '"?', "a""?b", :2 FROM dual"""
    assert rewrite_placeholders("oracle", sql) == expected


@pytest.mark.parametrize(
    ("backend", "expected_predicate", "expected_params"),
    [
        ("oracle", "status=:1 FETCH FIRST :2 ROWS ONLY", ("queued", 10)),
        ("db2", "status=? FETCH FIRST 10 ROWS ONLY", ("queued",)),
        ("sqlite", "status=? LIMIT ?", ("queued", 10)),
        ("postgres", "status=$1 LIMIT $2", ("queued", 10)),
        ("mysql", "status=%s LIMIT %s", ("queued", 10)),
        ("mariadb", "status=%s LIMIT %s", ("queued", 10)),
    ],
)
def test_limit_after_placeholder_translation(
    backend, expected_predicate, expected_params
):
    # Hive tests/persistence_contract/test_persistence_contract_dialect.py
    sql = "SELECT id FROM jobs WHERE status=? LIMIT ?"
    translated = rewrite_placeholders(backend, sql)
    assert rewrite_limit(backend, translated, ("queued", 10)) == (
        f"SELECT id FROM jobs WHERE {expected_predicate}",
        expected_params,
    )


@pytest.mark.parametrize("backend", ["oracle", "db2"])
def test_literal_limit(backend):
    assert rewrite_limit(backend, "SELECT 1 limit 10") == (
        "SELECT 1 FETCH FIRST 10 ROWS ONLY",
        (),
    )


def test_db2_bound_limit_requires_a_value():
    with pytest.raises(ValueError, match="requires a bound limit value"):
        rewrite_limit("db2", "SELECT 1 LIMIT ?")


@pytest.mark.parametrize(
    ("backend", "sql"),
    [
        ("db2", "SELECT ? FROM t -- old page LIMIT ?"),
        ("oracle", "SELECT :1 FROM t -- old page LIMIT :1"),
        ("db2", "SELECT ? FROM t /* old page LIMIT ? */"),
        ("oracle", "SELECT :1 FROM t /* old page LIMIT :1 */"),
        ("db2", "SELECT 'old page LIMIT ?', ? FROM t"),
        ("oracle", """SELECT :1 FROM "old page LIMIT :1" """),
    ],
)
def test_limit_ignores_comments_and_quoted_text(backend, sql):
    assert rewrite_limit(backend, sql, (9,)) == (sql, (9,))


@pytest.mark.parametrize(
    ("backend", "limit", "rendered", "params"),
    [("db2", "?", "10", ()), ("oracle", ":1", ":1", (10,))],
)
def test_limit_between_comments(backend, limit, rendered, params):
    before = "SELECT 1 FROM t -- this newline ends the comment\n"
    after = " /* LIMIT 90 */ -- old page LIMIT 50"
    assert rewrite_limit(backend, f"{before}LIMIT {limit}{after}", (10,)) == (
        f"{before}FETCH FIRST {rendered} ROWS ONLY{after}",
        params,
    )


def test_postgres_and_mysql_keep_source_quote_handling():
    assert (
        rewrite_placeholders("postgres", """SELECT "?", '?'""")
        == """SELECT "$1", '?'"""
    )
    assert (
        rewrite_placeholders("mysql", "SELECT '?', '10%', ?")
        == "SELECT '%s', '10%%', %s"
    )


@pytest.mark.parametrize(
    ("backend", "expected"),
    [
        (
            "sqlite",
            "INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a) DO UPDATE SET b=excluded.b",
        ),
        (
            "postgres",
            "INSERT INTO t (a, b) VALUES ($1, $2) ON CONFLICT(a) DO UPDATE SET b=excluded.b",
        ),
        (
            "mysql",
            "INSERT INTO t (a, b) VALUES (%s, %s) ON DUPLICATE KEY UPDATE b=VALUES(b)",
        ),
        (
            "mariadb",
            "INSERT INTO t (a, b) VALUES (%s, %s) ON DUPLICATE KEY UPDATE b=VALUES(b)",
        ),
        (
            "oracle",
            (
                "MERGE INTO t t USING (SELECT :1 a, :2 b FROM dual) s ON (t.a = s.a) "
                "WHEN MATCHED THEN UPDATE SET t.b=s.b WHEN NOT MATCHED THEN INSERT (a, b) VALUES (s.a, s.b)"
            ),
        ),
        (
            "db2",
            (
                "MERGE INTO t t USING (VALUES (?, ?)) s(a, b) ON t.a = s.a "
                "WHEN MATCHED THEN UPDATE SET b=s.b WHEN NOT MATCHED THEN INSERT (a, b) VALUES (s.a, s.b)"
            ),
        ),
    ],
)
def test_upsert(backend, expected):
    assert upsert_sql(backend, "t", ["a", "b"], ["a"], ["b"]) == expected


@pytest.mark.parametrize(
    ("backend", "expected"),
    [
        (
            "sqlite",
            "IF NOT EXISTS t (k VARCHAR(64), amount BIGINT, rate DOUBLE PRECISION)",
        ),
        (
            "postgres",
            "IF NOT EXISTS t (k VARCHAR(64), amount BIGINT, rate DOUBLE PRECISION)",
        ),
        ("mysql", "IF NOT EXISTS t (k VARCHAR(64), amount BIGINT, rate DOUBLE)"),
        ("mariadb", "IF NOT EXISTS t (k VARCHAR(64), amount BIGINT, rate DOUBLE)"),
        ("oracle", "t (k VARCHAR2(64), amount NUMBER(19), rate BINARY_DOUBLE)"),
        ("db2", "t (k VARCHAR(64), amount BIGINT, rate DOUBLE)"),
    ],
)
def test_portable_table_ddl(backend, expected):
    assert (
        table_ddl(backend, "t", "k VARCHAR(64), amount {wide}, rate {real}")
        == "CREATE TABLE " + expected
    )


@pytest.mark.parametrize(
    ("backend", "prefix", "varchar", "real"),
    [
        ("sqlite", "CREATE TABLE IF NOT EXISTS", "VARCHAR", "DOUBLE PRECISION"),
        ("postgres", "CREATE TABLE IF NOT EXISTS", "VARCHAR", "DOUBLE PRECISION"),
        ("mysql", "CREATE TABLE IF NOT EXISTS", "VARCHAR", "DOUBLE"),
        ("mariadb", "CREATE TABLE IF NOT EXISTS", "VARCHAR", "DOUBLE"),
        ("db2", "CREATE TABLE", "VARCHAR", "DOUBLE"),
        ("oracle", "CREATE TABLE", "VARCHAR2", "BINARY_DOUBLE"),
    ],
)
def test_hive_spend_table_ddl(backend, prefix, varchar, real):
    # Actual input and output of Hive spend.py:table_ddl, including whitespace.
    columns = """
        job_id VARCHAR(64) PRIMARY KEY, model VARCHAR(128) NOT NULL,
        authorized_at {real} NOT NULL
    """
    assert table_ddl(backend, "hive_spend_codex_auth", columns) == (
        f"{prefix} hive_spend_codex_auth (\n"
        f"        job_id {varchar}(64) PRIMARY KEY, model {varchar}(128) NOT NULL,\n"
        f"        authorized_at {real} NOT NULL\n"
        "    )"
    )


@pytest.mark.parametrize(
    ("backend", "expected_type", "expected_wide"),
    [("oracle", "VARCHAR2", "NUMBER(19)"), ("sqlite", "VARCHAR", "BIGINT")],
)
def test_table_ddl_preserves_quoted_defaults_and_comments(
    backend, expected_type, expected_wide
):
    columns = (
        "status VARCHAR(64) DEFAULT 'VARCHAR(64)', payload TEXT DEFAULT '{}', "
        "body TEXT DEFAULT '{wide}', \"{real}\" TEXT DEFAULT 'it''s {real}', "
        "/* {wide} VARCHAR(9) */ -- {real} VARCHAR(3)\n"
        "amount {wide}"
    )
    expected = (
        f"status {expected_type}(64) DEFAULT 'VARCHAR(64)', payload TEXT DEFAULT '{{}}', "
        "body TEXT DEFAULT '{wide}', \"{real}\" TEXT DEFAULT 'it''s {real}', "
        "/* {wide} VARCHAR(9) */ -- {real} VARCHAR(3)\n"
        f"amount {expected_wide}"
    )
    assert table_ddl(backend, "t", columns).endswith(f"t ({expected})")


@pytest.mark.parametrize(
    ("table", "cols", "keys", "updates"),
    [
        ("t a", ["a", "b"], ["a"], ["b"]),
        ("t", [], ["a"], ["b"]),
        ("t", "ab", ["a"], ["b"]),
        ("t", ["a", "A", "b"], ["a"], ["b"]),
        ("t", ["a", "b"], ["a"], ["c"]),
        ("t", ["a", "b"], ["a"], ["a"]),
        ("t", ["a", "b+1"], ["a"], ["b+1"]),
        ("t", ["a", "b"], [], ["b"]),
        ("t", ["a", "b"], ["a"], []),
    ],
)
def test_upsert_rejects_unsupported_shape(table, cols, keys, updates):
    with pytest.raises(ValueError):
        upsert_sql("db2", table, cols, keys, updates)


def test_sqlite_compound_key_upsert():
    ddl = table_ddl(
        "sqlite", "t", "a {wide}, b {wide}, val VARCHAR(8), PRIMARY KEY (a, b)"
    )
    sql = upsert_sql("sqlite", "t", ["a", "b", "val"], ["a", "b"], ["val"])
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(ddl)
        connection.executemany(sql, [(2, 1, "old"), (1, 2, "other"), (2, 1, "new")])
        assert connection.execute("SELECT * FROM t ORDER BY a").fetchall() == [
            (1, 2, "other"),
            (2, 1, "new"),
        ]
    finally:
        connection.close()
