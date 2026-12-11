from types import ModuleType

import pytest

from epimone import backends


@pytest.mark.parametrize(
    ("name", "expected", "module"),
    [
        (" SQLITE ", "sqlite", "aiosqlite"),
        ("postgresql", "postgres", "asyncpg"),
        ("oracle", "oracle", "oracledb"),
        ("db2", "db2", "ibm_db_dbi"),
        ("mysql", "mysql", "aiomysql"),
        ("MariaDB", "mysql", "aiomysql"),
    ],
)
def test_lazy_driver_selection(monkeypatch, name, expected, module):
    calls = []
    driver = ModuleType(module)

    def load(requested):
        calls.append(requested)
        return driver

    monkeypatch.setattr(backends, "import_module", load)
    assert backends.normalize_backend(name) == expected
    assert not calls
    assert backends.require_driver(name) is driver
    assert calls == [module]


@pytest.mark.parametrize(
    ("name", "install"),
    [
        ("sqlite", "aiosqlite"),
        ("postgres", "epimone[postgres]"),
        ("oracle", "epimone[oracle]"),
        ("db2", "epimone[db2]"),
        ("mysql", "epimone[mysql]"),
        ("mariadb", "epimone[mysql]"),
    ],
)
def test_missing_driver_names_install_target(monkeypatch, name, install):
    error = ModuleNotFoundError("driver missing")

    def fail(_):
        raise error

    monkeypatch.setattr(backends, "import_module", fail)
    with pytest.raises(backends.DriverUnavailableError) as caught:
        backends.require_driver(name)
    assert install in str(caught.value)
    assert caught.value.__cause__ is error


# Endpoint values from Hive TestConnectionDsnParsing. Session settings stay in Hive.
@pytest.mark.parametrize(
    ("dsn", "host", "port", "user", "password", "db"),
    [
        (
            "mysql://user:" "pass@db.example.com:3307/hive",
            "db.example.com",
            3307,
            "user",
            "pass",
            "hive",
        ),
        ("mysql://db.example.com/", "db.example.com", 3306, "root", "", None),
        ("", "127.0.0.1", 3306, "root", "", None),
        ("mysql://us%40er:" "p%40ss@h/db", "h", 3306, "us@er", "p@ss", "db"),
        ("mariadb://u:" "p@db.example.com/db", "db.example.com", 3306, "u", "p", "db"),
    ],
)
def test_mysql_connection_endpoints(dsn, host, port, user, password, db):
    assert backends.parse_dsn("mysql", dsn) == {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "db": db,
    }


def test_oracle_native_and_url():
    assert backends.parse_dsn("oracle", "LOCAL_ALIAS") == {"dsn": "LOCAL_ALIAS"}
    assert backends.parse_dsn(
        "oracle", "oracle+oracledb://u:" "p%40ss@[::1]:1522/dev"
    ) == {
        "user": "u",
        "password": "p@ss",
        "dsn": "[::1]:1522/dev",
    }


def test_db2_catalog_and_url():
    assert backends.parse_dsn("db2", "CATALOG") == {
        "dsn": "DSN=CATALOG;",
        "user": "",
        "password": "",
    }
    parts = backends.parse_db2_dsn("db2://u:" "p%40ss@db.example.com/sales")
    assert (
        backends.db2_dsn_string(parts)
        == "DATABASE=sales;HOSTNAME=db.example.com;PORT=50000;PROTOCOL=TCPIP;UID=u;PWD=p@ss;"
    )
    with pytest.raises(ValueError, match="database"):
        backends.parse_db2_dsn("db2://db.example.com/")
    assert (
        backends.parse_db2_dsn("db2://db.example.com/", default_database="DEMO")[
            "DATABASE"
        ]
        == "DEMO"
    )


@pytest.mark.parametrize("dsn", ["db2://u:" "p%3Bpwd%3Dx@db/sales", "alias;UID=other"])
def test_db2_attribute_delimiters_are_rejected(dsn):
    with pytest.raises(ValueError, match="attribute"):
        backends.parse_dsn("db2", dsn)


@pytest.mark.parametrize(
    ("dsn", "kwargs"),
    [
        (":memory:", {"database": ":memory:"}),
        ("sqlite:///:memory:", {"database": ":memory:"}),
        ("sqlite:////var/db/a%20b", {"database": "/var/db/a b"}),
        ("sqlite:///test.db", {"database": "test.db"}),
        (
            "file:testdb?mode=memory&cache=shared",
            {"database": "file:testdb?mode=memory&cache=shared", "uri": True},
        ),
    ],
)
def test_sqlite_paths_and_uris(dsn, kwargs):
    assert backends.parse_dsn("sqlite", dsn) == kwargs


def test_postgres_dsn_retains_driver_options():
    uri = "postgresql://db.example.com/test?application_name=suite"
    assert backends.parse_dsn("postgres", uri) == {"dsn": uri}


def test_unknown_backend_and_wrong_scheme_fail():
    with pytest.raises(ValueError, match="Unknown backend"):
        backends.require_driver("nonesuch")
    with pytest.raises(ValueError, match="mysql"):
        backends.parse_mysql_dsn("postgres://localhost/db")


def test_oracle_easy_connect_plus_transport():
    dsn = "tcps://db.example.com:1522/service"
    assert backends.parse_oracle_dsn(dsn) == {"dsn": dsn}


def test_sqlite_url_options_reach_the_driver(tmp_path):
    import sqlite3
    from contextlib import closing

    path = tmp_path / "data.db"
    path.touch()
    kwargs = backends.parse_dsn("sqlite", f"sqlite:///{path}?mode=ro")
    with (
        closing(sqlite3.connect(**kwargs)) as conn,
        pytest.raises(sqlite3.OperationalError, match="readonly"),
    ):
        conn.execute("CREATE TABLE blocked (id integer)")
    assert list(tmp_path.iterdir()) == [path]
