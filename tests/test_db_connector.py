"""Tests for DBConnector: its engine and db_query."""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import geopandas as gpd
import pandas as pd
import pytest

from pgiscluster import DBConnector


class ConnectAttempted(Exception):
    """Stops a connection attempt once the driver has been called."""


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
    driver_connect = MagicMock(side_effect=ConnectAttempted)
    monkeypatch.setattr(connector.engine.dialect, "connect", driver_connect)

    with pytest.raises(ConnectAttempted):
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
    read_sql.assert_called_once_with("SELECT 1", connector.engine)
    read_postgis.assert_not_called()


def test_db_query_with_geom_col_calls_read_postgis(
    connector: DBConnector, read_postgis: MagicMock
) -> None:
    """when: db_query(query=..., geom_col=...) is called
    then: read_postgis gets the query, the engine and geom_col"""
    result = connector.db_query(query="SELECT 1", geom_col="geom")

    assert result is read_postgis.return_value
    read_postgis.assert_called_once_with(
        sql="SELECT 1", con=connector.engine, geom_col="geom"
    )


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
