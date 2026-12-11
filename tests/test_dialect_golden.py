"""Golden transforms from Hive's test_dialect_characterisation_20261102.py."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from epimone.dialect import (
    _OC,
    mysql_ddl,
    mysql_upsert,
    postgres_ddl,
    to_format,
    to_numbered,
)


class TestToNumbered:
    def test_sequential_numbering(self):
        assert (
            to_numbered("SELECT * FROM t WHERE a=? AND b=? AND c=?")
            == "SELECT * FROM t WHERE a=$1 AND b=$2 AND c=$3"
        )

    def test_preserves_surrounding_sql(self):
        assert (
            to_numbered("INSERT INTO t (a, b) VALUES (?, ?)")
            == "INSERT INTO t (a, b) VALUES ($1, $2)"
        )

    def test_no_placeholders_is_identity(self):
        assert to_numbered("SELECT 1") == "SELECT 1"

    def test_empty_string(self):
        assert to_numbered("") == ""

    def test_adjacent_placeholders(self):
        assert to_numbered("IN (?,?)") == "IN ($1,$2)"

    def test_newlines_and_whitespace_preserved(self):
        sql = "SELECT a,\n  b\nFROM t\nWHERE x = ? AND y = ?"
        assert to_numbered(sql) == "SELECT a,\n  b\nFROM t\nWHERE x = $1 AND y = $2"

    def test_renumbers_per_call(self):
        sql = "SELECT ?, ?"
        assert to_numbered(sql) == to_numbered(sql) == "SELECT $1, $2"

    def test_existing_dollar_numbers_untouched(self):
        assert (
            to_numbered("SELECT $9 FROM t WHERE a=?") == "SELECT $9 FROM t WHERE a=$1"
        )

    def test_question_mark_inside_literal_is_not_a_placeholder(self):
        assert to_numbered("SELECT 'a?b'") == "SELECT 'a?b'"

    def test_question_mark_outside_literal_is_a_placeholder(self):
        assert to_numbered("SELECT 'a?', ?") == "SELECT 'a?', $1"

    def test_escaped_quote_keeps_literal_open(self):
        assert to_numbered("SELECT 'a''?', ?") == "SELECT 'a''?', $1"

    def test_escaped_quote_then_close_then_placeholder(self):
        assert to_numbered("SELECT 'a''''?', ?") == "SELECT 'a''''?', $1"


class TestToFormat:
    def test_single_placeholder(self):
        assert to_format("SELECT * FROM t WHERE a=?") == "SELECT * FROM t WHERE a=%s"

    def test_multiple_placeholders(self):
        assert to_format("SELECT ? , ? , ?") == "SELECT %s , %s , %s"

    def test_literal_percent_is_doubled(self):
        assert to_format("50% of ? rows") == "50%% of %s rows"

    def test_literal_percent_and_placeholder_independently(self):
        assert to_format("a%%b ? %") == "a%%%%b %s %%"

    def test_no_placeholders_only_escapes_percents(self):
        assert to_format("50%") == "50%%"

    def test_no_percents_is_identity_for_placeholders(self):
        assert to_format("SELECT 1") == "SELECT 1"

    def test_empty_string(self):
        assert to_format("") == ""

    def test_output_is_pyformat_safe(self):
        result = to_format("50% of ? rows") % (42,)
        assert result == "50% of 42 rows"


_UPSERT = (
    "INSERT INTO hive_cache (cache_key, result_json) VALUES (?, ?) "
    "ON CONFLICT(cache_key) DO UPDATE SET result_json=excluded.result_json"
)


class TestMySqlUpsert:
    def test_full_rewrite(self):
        assert (
            mysql_upsert(_UPSERT)
            == "INSERT INTO hive_cache (cache_key, result_json) VALUES (?, ?) "
            "ON DUPLICATE KEY UPDATE result_json=VALUES(result_json)"
        )

    def test_multiple_columns_in_set(self):
        sql = "INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a) DO UPDATE SET a=excluded.a, b=excluded.b"
        assert (
            mysql_upsert(sql)
            == "INSERT INTO t (a, b) VALUES (?, ?) ON DUPLICATE KEY UPDATE a=VALUES(a), b=VALUES(b)"
        )

    def test_single_column_set(self):
        sql = "INSERT INTO t (a) VALUES (?) ON CONFLICT(a) DO UPDATE SET a=excluded.a"
        assert (
            mysql_upsert(sql)
            == "INSERT INTO t (a) VALUES (?) ON DUPLICATE KEY UPDATE a=VALUES(a)"
        )

    def test_no_conflict_clause_is_identity(self):
        sql = "INSERT INTO t (a) VALUES (?)"
        assert mysql_upsert(sql) == sql

    def test_set_expressions_keep_arithmetic(self):
        sql = "INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a) DO UPDATE SET c = 1 + excluded.a*2"
        assert (
            mysql_upsert(sql)
            == "INSERT INTO t (a, b) VALUES (?, ?) ON DUPLICATE KEY UPDATE c = 1 + VALUES(a)*2"
        )

    def test_lowercase_keywords_match(self):
        sql = "insert into t (a) values (1) on conflict(a) do update set a=excluded.a"
        assert (
            mysql_upsert(sql)
            == "insert into t (a) values (1) ON DUPLICATE KEY UPDATE a=VALUES(a)"
        )

    def test_composite_conflict_key(self):
        sql = "INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a, b) DO UPDATE SET b=excluded.b"
        assert (
            mysql_upsert(sql)
            == "INSERT INTO t (a, b) VALUES (?, ?) ON DUPLICATE KEY UPDATE b=VALUES(b)"
        )

    def test_only_first_of_two_conflicts_rewritten(self):
        sql = "x ON CONFLICT(a) DO UPDATE SET a=excluded.a y ON CONFLICT(b) DO UPDATE SET b=excluded.b"
        assert (
            mysql_upsert(sql)
            == "x ON DUPLICATE KEY UPDATE a=VALUES(a) y ON CONFLICT(b) DO UPDATE SET b=excluded.b"
        )

    def test_set_list_at_end_of_string(self):
        sql = "INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a) DO UPDATE SET a=excluded.a, b=excluded.b"
        assert (
            mysql_upsert(sql)
            == "INSERT INTO t (a, b) VALUES (?, ?) ON DUPLICATE KEY UPDATE a=VALUES(a), b=VALUES(b)"
        )

    def test_excluded_after_right_paren_is_converted(self):
        sql = "INSERT INTO t (a) VALUES (1) ON CONFLICT(a) DO UPDATE SET a=excluded.a, b='x)y' , c=excluded.c"
        assert "excluded." not in mysql_upsert(sql)

    def test_set_list_without_paren_or_quote_converts_all_columns(self):
        sql = "INSERT INTO t (a) VALUES (1) ON CONFLICT(a) DO UPDATE SET a=excluded.a, c=excluded.c WHERE x=1"
        assert mysql_upsert(sql) == (
            "INSERT INTO t (a) VALUES (1) ON DUPLICATE KEY UPDATE a=VALUES(a), c=VALUES(c) WHERE x=1"
        )

    def test_paren_open_inside_quoted_literal_is_not_a_truncation_boundary(self):
        sql = "INSERT INTO t (a) VALUES (1) ON CONFLICT(a) DO UPDATE SET a=excluded.a, c=excluded.c WHERE x='('"
        assert mysql_upsert(sql) == (
            "INSERT INTO t (a) VALUES (1) ON DUPLICATE KEY UPDATE a=VALUES(a), c=VALUES(c) WHERE x='('"
        )

    def test_dotted_excluded_paths(self):
        assert mysql_upsert("ON CONFLICT(a) DO UPDATE SET a=excluded.b.excluded.c") == (
            "ON DUPLICATE KEY UPDATE a=VALUES(b.excluded.c)"
        )


class TestOcRegex:
    def test_match_shape(self):
        m = _OC.search(
            "INSERT INTO t (a) VALUES (?) ON CONFLICT(a) DO UPDATE SET a=excluded.a"
        )
        assert m is not None
        assert m.group("key") == "a"
        assert m.group("set") == "a=excluded.a"

    def test_no_match_without_do_update(self):
        assert (
            _OC.search("INSERT INTO t (a) VALUES (?) ON CONFLICT(a) DO NOTHING") is None
        )

    def test_no_match_without_conflict(self):
        assert _OC.search("UPDATE t SET a=1 WHERE id=?") is None


_DDL = """PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    score REAL,
    payload TEXT,
    real_name TEXT
);
PRAGMA busy_timeout = 5000;
CREATE INDEX IF NOT EXISTS idx_jobs_name ON jobs(name);
"""


class TestPostgresDdl:
    def test_full_translation(self):
        assert postgres_ddl(_DDL) == (
            "CREATE TABLE IF NOT EXISTS jobs (\n"
            "    id BIGSERIAL PRIMARY KEY,\n"
            "    name text NOT NULL,\n"
            "    score double precision,\n"
            "    payload text,\n"
            "    real_name text\n"
            ");\n"
            "CREATE INDEX IF NOT EXISTS idx_jobs_name ON jobs(name);"
        )

    def test_identity_columns(self):
        assert postgres_ddl("CREATE TABLE t (x INTEGER PRIMARY KEY AUTOINCREMENT)") == (
            "CREATE TABLE t (x BIGSERIAL PRIMARY KEY)"
        )

    def test_identity_without_autoincrement_kept(self):
        assert (
            postgres_ddl("CREATE TABLE t (id INTEGER PRIMARY KEY)")
            == "CREATE TABLE t (id INTEGER PRIMARY KEY)"
        )

    def test_standalone_autoincrement_removed(self):
        assert postgres_ddl("CREATE TABLE t (x AUTOINCREMENT)") == "CREATE TABLE t (x )"

    def test_extra_space_after_standalone_autoincrement(self):
        assert postgres_ddl(
            "CREATE TABLE t (x INTEGER PRIMARY KEY  AUTOINCREMENT)"
        ) == ("CREATE TABLE t (x INTEGER PRIMARY KEY  )")

    def test_types_are_word_bounded(self):
        assert postgres_ddl(
            "CREATE TABLE t (a TEXT, b REAL, c real2, d textx, e REALITY)"
        ) == (
            "CREATE TABLE t (a text, b double precision, c real2, d textx, e REALITY)"
        )

    def test_type_renames_are_case_sensitive(self):
        assert (
            postgres_ddl("CREATE TABLE t (a Text, b Real)")
            == "CREATE TABLE t (a Text, b Real)"
        )

    def test_lowercase_autoincrement_removed(self):
        assert postgres_ddl("create table t (x integer primary key autoincrement)") == (
            "create table t (x BIGSERIAL PRIMARY KEY)"
        )

    def test_autogreatercase_kept(self):
        assert postgres_ddl(
            "CREATE TABLE t (x INTEGER PRIMARY KEY AUTOINCREMENTX)"
        ) == ("CREATE TABLE t (x INTEGER PRIMARY KEY AUTOINCREMENTX)")

    def test_pragmas_are_dropped(self):
        assert (
            postgres_ddl("PRAGMA journal_mode = WAL;\nCREATE TABLE t (a TEXT);")
            == "CREATE TABLE t (a text);"
        )

    def test_pragmas_matched_by_stripped_line(self):
        assert (
            postgres_ddl("  pragma journal_mode = WAL;\nCREATE TABLE t (a TEXT);")
            == "CREATE TABLE t (a text);"
        )
        assert postgres_ddl("PRAGMA journal_mode = WAL;") == ""

    def test_only_pragmas_gives_empty(self):
        assert postgres_ddl("PRAGMA a = 1;\nPRAGMA b = 2;") == ""

    def test_empty_input(self):
        assert postgres_ddl("") == ""

    def test_newline_only_input(self):
        assert postgres_ddl("\n\n") == "\n"

    def test_create_index_if_not_exists_kept(self):
        assert (
            postgres_ddl("CREATE INDEX IF NOT EXISTS i ON t(a);")
            == "CREATE INDEX IF NOT EXISTS i ON t(a);"
        )


class TestMySqlDdl:
    def test_full_translation(self):
        ddl = (
            "PRAGMA journal_mode = WAL;\n"
            "CREATE TABLE IF NOT EXISTS jobs (\n"
            "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
            "    name TEXT NOT NULL,\n"
            "    score REAL,\n"
            "    payload TEXT\n"
            ");\n"
            "CREATE INDEX IF NOT EXISTS idx_jobs_name ON jobs(name);\n"
        )
        assert mysql_ddl(ddl) == (
            "PRAGMA journal_mode = WAL;\n"
            "CREATE TABLE IF NOT EXISTS jobs (\n"
            "    id BIGINT AUTO_INCREMENT PRIMARY KEY,\n"
            "    name text NOT NULL,\n"
            "    score double,\n"
            "    payload text\n"
            ");\n"
            "CREATE INDEX idx_jobs_name ON jobs(name);\n"
        )

    def test_identity_columns(self):
        assert mysql_ddl("CREATE TABLE t (x INTEGER PRIMARY KEY AUTOINCREMENT)") == (
            "CREATE TABLE t (x BIGINT AUTO_INCREMENT PRIMARY KEY)"
        )

    def test_types_are_word_bounded(self):
        assert mysql_ddl("CREATE TABLE t (x REAL, y TEXT, z real2, w textx)") == (
            "CREATE TABLE t (x double, y text, z real2, w textx)"
        )

    def test_type_renames_are_case_sensitive(self):
        assert (
            mysql_ddl("CREATE TABLE t (a Text, b Real)")
            == "CREATE TABLE t (a Text, b Real)"
        )

    def test_lowercase_identity_columns_uppercase_replacement(self):
        assert mysql_ddl(
            "create table if not exists t (a integer primary key autoincrement)"
        ) == ("CREATE TABLE IF NOT EXISTS t (a BIGINT AUTO_INCREMENT PRIMARY KEY)")

    def test_create_index_if_not_exists_stripped(self):
        assert (
            mysql_ddl("CREATE INDEX IF NOT EXISTS i ON t(a);")
            == "CREATE INDEX i ON t(a);"
        )
        assert (
            mysql_ddl("CREATE index if not EXISTS i ON t(a);")
            == "CREATE INDEX i ON t(a);"
        )

    def test_drop_index_if_not_exists_kept(self):
        assert mysql_ddl("DROP INDEX IF EXISTS i;") == "DROP INDEX IF EXISTS i;"

    def test_create_table_if_not_exists_kept(self):
        assert (
            mysql_ddl("CREATE TABLE IF NOT EXISTS t (a TEXT)")
            == "CREATE TABLE IF NOT EXISTS t (a text)"
        )

    def test_extra_space_after_standalone_autoincrement(self):
        assert mysql_ddl("CREATE TABLE t (x INTEGER PRIMARY KEY  AUTOINCREMENT)") == (
            "CREATE TABLE t (x INTEGER PRIMARY KEY  )"
        )

    def test_empty_input(self):
        assert mysql_ddl("") == ""

    def test_pragmas_are_preserved(self):
        assert mysql_ddl("PRAGMA journal_mode = WAL;\nCREATE TABLE t (a TEXT);") == (
            "PRAGMA journal_mode = WAL;\nCREATE TABLE t (a text);"
        )


class TestEndToEndSqliteContract:
    def test_numbered_and_format_placeholders_roundtrip_on_real_sqlite(
        self, tmp_path: Path
    ):
        db = tmp_path / "dialect.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE t (a TEXT, b INTEGER)")
            conn.execute("INSERT INTO t (a, b) VALUES (?, ?)", ("x", 1))
            conn.execute("INSERT INTO t (a, b) VALUES (?, ?)", ("y", 2))

        numbered = to_numbered("SELECT * FROM t WHERE b=? AND a=?")
        fmt = to_format("SELECT * FROM t WHERE b=? AND a=?")
        assert numbered.count("$") == 2 and "$1" in numbered and "$2" in numbered
        assert fmt.count("%s") == 2

        with sqlite3.connect(db) as conn:
            rows = conn.execute(
                "SELECT * FROM t WHERE b=? AND a=?", (2, "y")
            ).fetchall()
        assert rows == [("y", 2)]

    def test_mysql_upsert_then_format_is_the_mysql_backend_pipeline(self):
        sql = "INSERT INTO t (a, b) VALUES (?, ?) ON CONFLICT(a) DO UPDATE SET b=excluded.b"
        got = mysql_upsert(to_format(sql))
        assert (
            got
            == "INSERT INTO t (a, b) VALUES (%s, %s) ON DUPLICATE KEY UPDATE b=VALUES(b)"
        )
        result = got % (1, 2)
        assert (
            result
            == "INSERT INTO t (a, b) VALUES (1, 2) ON DUPLICATE KEY UPDATE b=VALUES(b)"
        )
