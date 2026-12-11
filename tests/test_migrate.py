"""Standalone migration goldens from Hive and MNEMOS, plus lexer regressions."""

from pathlib import Path

import pytest

from epimone.migrate import (
    render_migration_sql,
    split_db2_statements,
    split_migration_sql,
    split_mysql_statements,
    split_oracle_statements,
    split_postgres_statements,
    split_statements,
)

FIXTURES = Path(__file__).parent / "fixtures" / "migrations"


# Hive test_mysql_characterisation_20261102.py:TestMyConnectionExecutescript.
# The quoted-semicolon case is an expected failure on Hive's older MySQL path.
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "CREATE TABLE a (x TEXT); CREATE INDEX i ON a(x);;  \n ;",
            ["CREATE TABLE a (x TEXT)", "CREATE INDEX i ON a(x)"],
        ),
        ("CREATE TABLE a (x TEXT)", ["CREATE TABLE a (x TEXT)"]),
        ("   ;  ;", []),
        ("SELECT ? FROM t; UPDATE t SET a=?", ["SELECT ? FROM t", "UPDATE t SET a=?"]),
        ("INSERT INTO t (a) VALUES ('a;b')", ["INSERT INTO t (a) VALUES ('a;b')"]),
    ],
)
def test_hive_executescript_statements(script, expected):
    assert split_statements(script) == expected
    assert split_migration_sql(script, backend="mysql") == expected


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("-- banner; 'ignored\n SELECT 'a;b'; -- tail only;\n", ["SELECT 'a;b'"]),
        (
            "SELECT '-- ;', 'x'';y'; -- stray quote ' ;\nSELECT 2",
            ["SELECT '-- ;', 'x'';y'", "SELECT 2"],
        ),
        (
            'SELECT "a"";b"; SELECT `a;b`; SELECT [a;b]',
            ['SELECT "a"";b"', "SELECT `a;b`", "SELECT [a;b]"],
        ),
        (
            "SELECT /* ';do not split */ 1; /* orphan ; */",
            ["SELECT /* ';do not split */ 1"],
        ),
        ("SELECT a -- inline; preserve the newline\nFROM t", ["SELECT a \nFROM t"]),
        ("-- empty;\r\n -- still empty ;", []),
    ],
)
def test_generic_splitter_ignores_quoted_and_commented_terminators(script, expected):
    assert split_statements(script) == expected


def test_sqlite_trigger_internal_semicolons():
    trigger = "CREATE TRIGGER t AFTER INSERT ON x BEGIN SELECT ';'; SELECT 2; END"
    assert split_migration_sql(trigger + "; SELECT 3;", backend="sqlite") == [
        trigger,
        "SELECT 3",
    ]


def test_postgres_dollar_bodies_and_attached_comments():
    first = "-- banner; still a comment\nDO $a$ BEGIN PERFORM ';'; END $a$"
    second = "SELECT $$-- comment; inside literal$$"
    assert split_postgres_statements(f"{first}; {second}; -- tail only") == [
        first,
        second,
    ]


@pytest.mark.parametrize(
    "first",
    [
        "SELECT 1 /* outer /* inner */ ; ' still commented */",
        r"SELECT E'it\'s; one value'",
        "SELECT column$tag$ FROM t",
    ],
)
def test_postgres_only_splits_at_sql_terminators(first):
    assert split_postgres_statements(first + "; SELECT 2;") == [first, "SELECT 2"]


def test_oracle_directives_and_slash_terminated_blocks():
    script = """WHENEVER SQLERROR EXIT
PROMPT creating table
REM setup
SET DEFINE OFF
CREATE TABLE example(n NUMBER);
DECLARE
  n NUMBER;
BEGIN
  SELECT 1 INTO n FROM dual;
END;
/
SELECT 1 FROM dual
"""
    assert split_oracle_statements(script) == [
        "CREATE TABLE example(n NUMBER)",
        "DECLARE\n  n NUMBER;\nBEGIN\n  SELECT 1 INTO n FROM dual;\nEND;",
        "SELECT 1 FROM dual",
    ]


# MNEMOS tests/test_morpheus_phase_abc_dialects.py, test_db2_migration_syntax.py,
# test_f10_index_hygiene_and_limit_caps.py, test_federation_journal_compaction_sql.py.
@pytest.mark.parametrize(("backend", "count"), [("oracle", 7), ("db2", 8)])
def test_phase_migrations_split_into_complete_statements(backend, count):
    sql = (FIXTURES / backend / "0061d_morpheus_phase_parity.sql").read_text()
    assert len(split_migration_sql(sql, backend=backend)) == count


def test_db2_memory_versions_trigger_is_one_complete_statement():
    sql = (FIXTURES / "db2" / "0048_memory_versions_visibility.sql").read_text()
    statements = split_db2_statements(sql)
    assert len(statements) == 4
    trigger = statements[-1].upper()
    assert trigger.startswith("CREATE TRIGGER")
    assert "BEGIN ATOMIC" in trigger
    assert trigger.rstrip().endswith("END")


@pytest.mark.parametrize("backend", ["db2", "oracle"])
def test_parity_migrations_are_executable_no_ops(backend):
    sql = (FIXTURES / backend / "0067_memory_index_hygiene.sql").read_text()
    assert split_migration_sql(sql, backend=backend) == []


def test_pg_migration_splits_into_three_executable_statements():
    sql = (FIXTURES / "postgres" / "0067_memory_index_hygiene.sql").read_text()
    statements = split_postgres_statements(sql)
    assert len(statements) == 3
    joined = " ".join(" ".join(s.split()) for s in statements)
    assert "CREATE INDEX IF NOT EXISTS idx_memories_updated_id" in joined
    assert "CREATE INDEX IF NOT EXISTS idx_memories_namespace_created" in joined
    assert "DROP INDEX IF EXISTS idx_memories_owner_id" in joined


def test_oracle_narrowed_trigger_splits_into_one_plsql_block():
    sql = (
        FIXTURES / "oracle" / "0068_federation_journal_narrow_trigger.sql"
    ).read_text()
    (trigger,) = split_oracle_statements(sql)
    assert (
        "CREATE OR REPLACE TRIGGER fed_journal_update AFTER UPDATE ON memories FOR EACH ROW"
        in trigger
    )
    assert trigger.rstrip().endswith("END;")
    assert "INSERT INTO federation_changes" in trigger


# MNEMOS tests/test_mysql_trigger_splitter.py.
@pytest.mark.parametrize(
    "body",
    [
        "SET x = CASE WHEN 1 THEN 2 ELSE 3 END; SET y = 4;",
        "SET x = CASE WHEN 1 THEN CASE WHEN 2 THEN 3 END ELSE 4 END; SET y = 4;",
        "CASE x WHEN 1 THEN SET x=2; ELSE SET x=3; END CASE; SET y=4;",
        "BEGIN SET x=CASE WHEN 1 THEN 2 END; END; SET y=4;",
        "SET x='CASE END BEGIN'; /* CASE END */ SET y=4;",
    ],
)
def test_mysql_case_end_does_not_split_trigger(body):
    trigger = (
        "CREATE TRIGGER t AFTER INSERT ON memories FOR EACH ROW BEGIN " + body + " END;"
    )
    assert split_mysql_statements(trigger + " SELECT 1;") == [trigger, "SELECT 1"]


def test_mysql_header_comment_does_not_wrap_the_first_statement():
    sql = (
        "-- migration: 9001_example\n"
        "-- purpose:   header block\n"
        "\n"
        "ALTER TABLE t ADD COLUMN a INT;\n"
        "ALTER TABLE t ADD COLUMN b INT;\n"
    )
    assert split_migration_sql(sql, backend="mysql") == [
        "ALTER TABLE t ADD COLUMN a INT",
        "ALTER TABLE t ADD COLUMN b INT",
    ]


def test_mysql_internal_comments_are_preserved():
    trigger = "CREATE TRIGGER t AFTER INSERT ON memories FOR EACH ROW\nBEGIN\n  -- body note\n  SET @x = 1;\nEND;"
    assert split_migration_sql(trigger, backend="mysql") == [trigger]


def test_mysql_federation_migration_has_three_complete_triggers():
    sql = (FIXTURES / "mysql" / "0062_federation_journal.sql").read_text()
    statements = split_mysql_statements(sql)
    triggers = [s for s in statements if s.startswith("CREATE TRIGGER")]
    assert len(triggers) == 3
    assert all(s.endswith("END IF;\nEND;") for s in triggers)
    assert not any(s.startswith(("END", "ELSE")) for s in statements)


@pytest.mark.parametrize(
    "name", ["0065_api_keys_key_prefix.sql", "0071_federation_replica_health.sql"]
)
def test_mysql_alter_only_migrations_execute_every_alter(name):
    sql = (FIXTURES / "mysql" / name).read_text()
    statements = split_migration_sql(sql, backend="mariadb")
    assert statements
    assert all(s.lstrip().upper().startswith("ALTER TABLE") for s in statements)
    assert all("--" not in s.splitlines()[0] for s in statements)


def test_mysql_transaction_begin_does_not_start_a_routine():
    assert split_migration_sql("BEGIN; SELECT 1; COMMIT;", backend="mysql") == [
        "BEGIN",
        "SELECT 1",
        "COMMIT",
    ]


@pytest.mark.parametrize("backend", ["mysql", "mariadb"])
def test_mysql_arithmetic_double_minus_preserves_statement_boundary(backend):
    assert split_migration_sql("SELECT 4--1; SELECT 2;", backend=backend) == [
        "SELECT 4--1",
        "SELECT 2",
    ]


@pytest.mark.parametrize(
    "begin", ["BEGIN /* write */", "BEGIN -- tx;\nWORK /* note */"]
)
def test_mysql_commented_transaction_begin_does_not_merge_statements(begin):
    assert split_migration_sql(begin + "; SELECT 1; COMMIT;", backend="mysql") == [
        begin,
        "SELECT 1",
        "COMMIT",
    ]


# MNEMOS tests/test_schema_standup.py:test_oracle_and_db2_standup_use_full_migration_sets_and_dim_templates.
@pytest.mark.parametrize(
    ("backend", "line"),
    [
        (
            "oracle",
            "    add_col('embedding',                  'embedding VECTOR({{embedding_dim}}, FLOAT32)');",
        ),
        ("db2", "    embedding VECTOR({{embedding_dim}}, FLOAT32)"),
    ],
)
def test_vector_width_template_from_core_schema(tmp_path, backend, line):
    path = tmp_path / "0001_core_schema.sql"
    path.write_text(line, encoding="utf-8")
    rendered = render_migration_sql(
        path, backend=backend, substitutions={"embedding_dim": 1024}
    )
    assert rendered == line.replace("{{embedding_dim}}", "1024")
    assert "VECTOR(1024, FLOAT32)" in rendered


@pytest.mark.parametrize(
    "name", ["postgres", "oracle", "db2", "mysql", "sqlite", "mariadb"]
)
def test_renderer_selects_backend_native_sql_and_preserves_other_tokens(tmp_path, name):
    paths = {}
    for key in ("postgres", "oracle", "db2", "mysql", "sqlite"):
        path = tmp_path / f"{key}.sql"
        path.write_text(
            "-- " + key + "\nCREATE TABLE t(a {{type}}, b {{other}});", encoding="utf-8"
        )
        paths[key] = path
    canonical = "mysql" if name == "mariadb" else name
    assert render_migration_sql(paths, backend=name, substitutions={"type": "INT"}) == (
        "-- " + canonical + "\nCREATE TABLE t(a INT, b {{other}});"
    )


def test_mysql_splitter_keeps_the_original_keyword_case():
    # MNEMOS copies the statement text through unchanged; lowercase trigger bodies must survive byte for byte
    sql = (
        "create trigger t1 after insert on a for each row\nbegin\n  insert into b values (new.id);\nend;\n"
        "begin;\ncommit;\n"
    )
    assert split_mysql_statements(sql) == [
        "create trigger t1 after insert on a for each row\nbegin\n  insert into b values (new.id);\nend;",
        "begin",
        "commit",
    ]
