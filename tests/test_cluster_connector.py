"""Tests for ClusterDBConnector in src/pgiscluster/connector.py"""

import base64
from pathlib import Path

import pytest
from kubernetes.client import V1Secret

from pgiscluster import ClusterAdminDBConnector, ClusterDBConnector
from tests.conftest import LOGIN_URL, FakeKube, FakeVault

# --- ClusterDBConnector._get_target ---


def test_cluster_get_target_returns_in_cluster_service(kube: FakeKube) -> None:
    """when: a ClusterDBConnector is built without a target_resolver
    then: it targets the in-cluster read-write Service, without loading a kubeconfig"""
    connector = ClusterDBConnector()

    assert (connector.host, connector.port) == (
        "postgres-cluster-rw.databases.svc.cluster.local",
        5432,
    )
    kube.new_client_from_config.assert_not_called()


def test_cluster_connector_can_select_pooler() -> None:
    connector = ClusterDBConnector(use_pooler=True)
    assert (connector.host, connector.port) == (
        "postgres-pooler-rw.databases.svc.cluster.local",
        5432,
    )


def test_custom_target_resolver_takes_precedence_over_pooler() -> None:
    connector = ClusterDBConnector(
        target_resolver=lambda: ("custom-db", 15432), use_pooler=True
    )
    assert (connector.host, connector.port) == ("custom-db", 15432)


def test_admin_connector_defaults_to_direct_service() -> None:
    connector = ClusterAdminDBConnector()
    assert (connector.host, connector.port) == (
        "postgres-cluster-rw.databases.svc.cluster.local",
        5432,
    )


# --- ClusterDBConnector._get_credentials ---


def test_get_credentials_logs_in_with_the_projected_token_as_auth_role(
    fake_vault: FakeVault, tmp_path: Path
) -> None:
    """given: AUTH_ROLE and a projected token file at TOKEN_PATH
    then: logs in to Vault as AUTH_ROLE, sending that file's contents"""
    token_file = tmp_path / "token"
    token_file.write_text("projected-jwt")
    connector = ClusterDBConnector()
    connector.AUTH_ROLE = "etl-role"
    connector.TOKEN_PATH = str(token_file)
    fake_vault.returns_a_login()

    assert connector._get_credentials() == ("v-1", "pw")
    (login,) = fake_vault.calls_to(LOGIN_URL)
    assert login.kwargs["json"] == {"role": "etl-role", "jwt": "projected-jwt"}


def test_get_credentials_raises_when_auth_role_unset(fake_vault: FakeVault) -> None:
    """given: AUTH_ROLE is left at its default
    then: raises RuntimeError naming AUTH_ROLE, before contacting Vault"""
    connector = ClusterDBConnector()

    with pytest.raises(RuntimeError, match="AUTH_ROLE"):
        connector._get_credentials()
    fake_vault.request.assert_not_called()


# --- ClusterAdminDBConnector._get_credentials ---


def test_admin_get_credentials_reads_the_superuser_secret_in_cluster(
    kube: FakeKube,
) -> None:
    """given: the superuser Secret holds base64 username and password
    then: reads it through the pod's in-cluster config and returns the decoded
    pair, without a kubeconfig"""
    kube.core_api.read_namespaced_secret.return_value = V1Secret(
        data={
            "username": base64.b64encode(b"postgres").decode(),
            "password": base64.b64encode(b"su-pw").decode(),
        }
    )

    assert ClusterAdminDBConnector()._get_credentials() == ("postgres", "su-pw")
    kube.core_api.read_namespaced_secret.assert_called_once_with(
        "postgres-superuser-credentials", "databases"
    )
    kube.load_incluster_config.assert_called_once()
    kube.new_client_from_config.assert_not_called()
