"""Tests for the host connector classes in src/pgiscluster/connector.py"""

import base64
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import geopandas as gpd
import pandas as pd
import pytest
from kubernetes.client import (
    AuthenticationV1TokenRequest,
    V1Secret,
    V1TokenRequestSpec,
    V1TokenRequestStatus,
)

from pgiscluster import HostAdminDBConnector, HostDBConnector
from tests.conftest import FakeKube, FakeVault


def static_target() -> tuple[str, int]:
    return ("db", 5432)


def given_openbao_login(kube: FakeKube, fake_vault: FakeVault) -> None:
    kube.core_api.create_namespaced_service_account_token.return_value = (
        AuthenticationV1TokenRequest(
            spec=V1TokenRequestSpec(audiences=["openbao"]),
            status=V1TokenRequestStatus(
                token="kube-jwt", expiration_timestamp=datetime(2026, 1, 1, tzinfo=UTC)
            ),
        )
    )
    fake_vault.returns({"username": "v-app", "password": "pw"})


# --- HostDBConnector ---


def test_host_connector_uses_its_own_kubeconfig_client(
    kube: FakeKube, fake_vault: FakeVault
) -> None:
    """when: a HostDBConnector resolves its target and requests its token
    then: both go through one ApiClient built from the kubeconfig"""
    kube.has_policies()
    given_openbao_login(kube, fake_vault)

    HostDBConnector()._get_credentials()

    kube.new_client_from_config.assert_called_once_with()


def test_host_get_credentials_loads_kubeconfig_with_target_resolver(
    kube: FakeKube, fake_vault: FakeVault
) -> None:
    """given: a target_resolver, so the Cilium lookup never runs
    when: _get_credentials is called
    then: the kubeconfig is still loaded for the token request"""
    given_openbao_login(kube, fake_vault)

    HostDBConnector(target_resolver=static_target)._get_credentials()

    kube.new_client_from_config.assert_called_once_with()


def test_host_get_credentials_logs_in_at_the_local_redirect_as_databases_role(
    kube: FakeKube, fake_vault: FakeVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    """given: neither BAO_ADDR nor VAULT_ADDR is set
    then: logs in to Vault's local redirect as databases-role with the
    ServiceAccount token"""
    monkeypatch.delenv("BAO_ADDR")
    given_openbao_login(kube, fake_vault)

    HostDBConnector(target_resolver=static_target)._get_credentials()

    login = fake_vault.request.call_args_list[0]
    assert login.args[1] == "https://127.0.0.1:8210/v1/auth/kubernetes/login"
    assert login.kwargs["json"] == {"role": "databases-role", "jwt": "kube-jwt"}


# --- HostAdminDBConnector ---


def test_admin_get_credentials_returns_the_superuser_secret(kube: FakeKube) -> None:
    """given: the superuser Secret holds base64 username and password
    then: returns the decoded (username, password) tuple"""
    kube.core_api.read_namespaced_secret.return_value = V1Secret(
        data={
            "username": base64.b64encode(b"postgres").decode(),
            "password": base64.b64encode(b"pw").decode(),
        }
    )

    credentials = HostAdminDBConnector(target_resolver=static_target)._get_credentials()

    assert credentials == ("postgres", "pw")
    kube.core_api.read_namespaced_secret.assert_called_once_with(
        "postgres-superuser-credentials", "databases"
    )


# --- DBConnector._create_engine ---


def test_create_engine_do_connect_event_populates_cparams(
    kube: FakeKube, fake_vault: FakeVault
) -> None:
    """given: a connector with known host and port, and an OpenBao login
    when: the engine's do_connect event fires
    then: user, password, host, port and dbname are filled in from those sources"""
    given_openbao_login(kube, fake_vault)
    connector = HostDBConnector(database="gis", target_resolver=static_target)
    cparams: dict = {}

    connector.engine.dialect.dispatch.do_connect(
        connector.engine.dialect, None, [], cparams
    )

    assert cparams == {
        "user": "v-app",
        "password": "pw",
        "host": "db",
        "port": 5432,
        "dbname": "gis",
    }


# --- DBConnector.db_query ---


@pytest.fixture
def read_postgis(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock(return_value=gpd.GeoDataFrame())
    monkeypatch.setattr(gpd, "read_postgis", fake)
    return fake


def test_db_query_calls_read_postgis_with_given_args(
    kube: FakeKube, read_postgis: MagicMock
) -> None:
    """when: db_query(query=..., geom_col=...) is called
    then: read_postgis gets that query, the engine and that geom_col"""
    connector = HostDBConnector(target_resolver=static_target)

    result = connector.db_query(query="SELECT 1", geom_col="geom")

    assert result is read_postgis.return_value
    read_postgis.assert_called_once_with(
        sql="SELECT 1", con=connector.engine, geom_col="geom"
    )


@pytest.fixture
def read_sql(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock(return_value=pd.DataFrame())
    monkeypatch.setattr(pd, "read_sql", fake)
    return fake


def test_db_query_without_geom_col_calls_read_sql(
    kube: FakeKube, read_sql: MagicMock, read_postgis: MagicMock
) -> None:
    """when: db_query(query=...) is called without geom_col
    then: read_sql gets that query and the engine, and read_postgis is not called"""
    connector = HostDBConnector(target_resolver=static_target)

    result = connector.db_query(query="SELECT 1")

    assert result is read_sql.return_value
    read_sql.assert_called_once_with("SELECT 1", connector.engine)
    read_postgis.assert_not_called()


def test_db_query_reads_sql_from_query_file(
    kube: FakeKube, read_postgis: MagicMock, tmp_path: Path
) -> None:
    """given: a .sql file
    when: db_query(path, geom_col=...) is called
    then: read_postgis gets the file's contents"""
    query_file = tmp_path / "nearby.sql"
    query_file.write_text("SELECT * FROM places")

    HostDBConnector(target_resolver=static_target).db_query(query_file, geom_col="geom")

    assert read_postgis.call_args.kwargs["sql"] == "SELECT * FROM places"


@pytest.mark.parametrize(
    "sources",
    [{}, {"query_file": "nearby.sql", "query": "SELECT 1"}],
    ids=["neither", "both"],
)
def test_db_query_raises_unless_exactly_one_source(
    kube: FakeKube, sources: dict[str, str]
) -> None:
    """when: db_query is called with neither or both of query_file and query
    then: raises ValueError"""
    connector = HostDBConnector(target_resolver=static_target)

    with pytest.raises(ValueError, match="exactly one of query_file or query"):
        connector.db_query(**sources, geom_col="geom")
