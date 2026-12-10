"""Tests for DBConnector: its engine and db_query."""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import geopandas as gpd
import pandas as pd
import pytest

from pgiscluster import DBConnector


class DriverReached(Exception):
    """Stops a connection or query once it reaches the driver."""


INJECTIONS = {
    "tautology": "' OR '1'='1",
    "stacked query": "x'; DROP TABLE places; --",
    "union": "' UNION SELECT usename, passwd FROM pg_shadow --",
    "comment truncation": "admin'--",
    "dollar quoting": "$$; DROP TABLE places; $$",
    "backslash escape": "\\'; DROP TABLE places; --",
    "placeholder smuggling": "%(name)s",
}


@pytest.fixture
def connector() -> DBConnector:
    """A connector with a fixed endpoint and credential source."""
    return DBConnector(lambda: ("db", 5432), lambda: ("app", "pw"), database="gis")


@pytest.fixture
def read_sql(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock(return_value=pd.DataFrame())
    monkeypatch.setattr(pd, "read_sql", fake)
    return fake


@pytest.fixture
def read_postgis(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock(return_value=gpd.GeoDataFrame())
    monkeypatch.setattr(gpd, "read_postgis", fake)
    return fake


def test_connector_resolves_its_endpoint_at_construction(
    connector: DBConnector,
) -> None:
    """then: host and port hold the endpoint source's result"""
    assert (connector.host, connector.port) == ("db", 5432)


def test_engine_connect_passes_endpoint_and_credentials_to_driver(
    monkeypatch: pytest.MonkeyPatch, connector: DBConnector
) -> None:
    """when: the engine opens a connection
    then: the driver gets user, password, host, port and dbname"""
    driver_connect = MagicMock(side_effect=DriverReached)
    monkeypatch.setattr(connector.engine.dialect, "connect", driver_connect)

    with pytest.raises(DriverReached):
        connector.engine.connect()

    expected = {
        "user": "app",
        "password": "pw",
        "host": "db",
        "port": 5432,
        "dbname": "gis",
    }
    assert driver_connect.call_args.kwargs.items() >= expected.items()


def test_db_query_without_geom_col_calls_read_sql(
    connector: DBConnector, read_sql: MagicMock, read_postgis: MagicMock
) -> None:
    """when: db_query(query=...) is called without geom_col
    then: read_sql gets the query and the engine, and read_postgis is not called"""
    result = connector.db_query(query="SELECT 1")

    assert result is read_sql.return_value
    read_sql.assert_called_once_with("SELECT 1", connector.engine, params=None)
    read_postgis.assert_not_called()


def test_db_query_with_geom_col_calls_read_postgis(
    connector: DBConnector, read_postgis: MagicMock
) -> None:
    """when: db_query(query=..., geom_col=...) is called
    then: read_postgis gets the query, the engine and geom_col"""
    result = connector.db_query(query="SELECT 1", geom_col="geom")

    assert result is read_postgis.return_value
    read_postgis.assert_called_once_with(
        sql="SELECT 1", con=connector.engine, geom_col="geom", params=None
    )


@pytest.fixture
def driver_sql(monkeypatch: pytest.MonkeyPatch, connector: DBConnector) -> MagicMock:
    """Records the SQL text and parameters the readers hand to SQLAlchemy."""
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.exec_driver_sql.side_effect = DriverReached
    monkeypatch.setattr(connector.engine, "connect", lambda: connection)
    return connection.exec_driver_sql


@pytest.mark.parametrize("geom_col", [None, "geom"], ids=["read_sql", "read_postgis"])
@pytest.mark.parametrize("payload", INJECTIONS.values(), ids=INJECTIONS.keys())
def test_db_query_sends_params_apart_from_the_sql_text(
    connector: DBConnector, driver_sql: MagicMock, payload: str, geom_col: str | None
) -> None:
    """given: an injection payload passed in params
    then: the SQL text reaches the driver unchanged and the payload travels
    only as a bound parameter"""
    query = "SELECT * FROM places WHERE name = %(name)s"

    with pytest.raises(DriverReached):
        connector.db_query(query=query, params={"name": payload}, geom_col=geom_col)

    driver_sql.assert_called_once_with(query, {"name": payload})


def test_db_query_sends_sequence_params_for_positional_placeholders(
    connector: DBConnector, driver_sql: MagicMock
) -> None:
    """given: %s placeholders and a tuple of params
    then: the driver gets the tuple as the query's parameters"""
    query = "SELECT * FROM places WHERE name = %s AND kind = %s"

    with pytest.raises(DriverReached):
        connector.db_query(query=query, params=("x' OR '1'='1", "park"))

    driver_sql.assert_called_once_with(query, ("x' OR '1'='1", "park"))


def test_db_query_reads_sql_from_query_file(
    connector: DBConnector, read_sql: MagicMock, tmp_path: Path
) -> None:
    """given: a .sql file
    then: db_query sends the file's contents"""
    query_file = tmp_path / "nearby.sql"
    query_file.write_text("SELECT * FROM places")

    connector.db_query(query_file)

    assert read_sql.call_args.args[0] == "SELECT * FROM places"


@pytest.mark.parametrize(
    "sources",
    [{}, {"query_file": "nearby.sql", "query": "SELECT 1"}],
    ids=["neither", "both"],
)
def test_db_query_raises_unless_exactly_one_source(
    connector: DBConnector, sources: dict[str, str]
) -> None:
    """when: db_query gets neither or both of query_file and query
    then: raises ValueError"""
    with pytest.raises(ValueError, match="exactly one of query_file or query"):
        connector.db_query(**sources)


def test_db_query_with_geom_col_raises_without_geopandas(
    monkeypatch: pytest.MonkeyPatch, connector: DBConnector
) -> None:
    """given: geopandas is not installed
    when: db_query is called with geom_col
    then: raises ImportError naming the geo extra"""
    monkeypatch.setitem(sys.modules, "geopandas", None)

    with pytest.raises(ImportError, match=r"pgiscluster\[geo\]"):
        connector.db_query(query="SELECT 1", geom_col="geom")
