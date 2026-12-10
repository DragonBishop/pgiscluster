"""Tests for the factories that wire components into connectors."""

import pytest

from pgiscluster import (
    ProjectedToken,
    SecretCredentials,
    ServiceAccountToken,
    VaultCredentials,
    cluster_admin_connector,
    cluster_connector,
    host_admin_connector,
    host_connector,
)
from tests.conftest import POLICY_ENDPOINT, FakeKube

DIRECT = ("postgres-cluster-rw.databases.svc.cluster.local", 5432)
POOLED = ("postgres-pooler-rw.databases.svc.cluster.local", 5432)


@pytest.mark.parametrize(
    "factory",
    [host_connector, host_admin_connector, cluster_connector, cluster_admin_connector],
)
def test_factories_use_a_given_endpoint(kube: FakeKube, factory) -> None:
    """given: an endpoint source
    then: the connector uses it without listing policies"""
    connector = factory(endpoint=lambda: ("localhost", 15432))

    assert (connector.host, connector.port) == ("localhost", 15432)
    kube.custom_objects_api.list_cluster_custom_object.assert_not_called()


# --- host_connector and host_admin_connector ---


@pytest.mark.parametrize("factory", [host_connector, host_admin_connector])
def test_host_factories_use_the_redirect_policy_endpoint(
    kube: FakeKube, factory
) -> None:
    """given: one matching local redirect policy
    then: the connector uses its endpoint"""
    kube.has_policies()

    connector = factory()

    assert (connector.host, connector.port) == POLICY_ENDPOINT


def test_host_connector_logs_in_to_vault_through_its_kubeconfig_client(
    kube: FakeKube,
) -> None:
    """then: credentials come from Vault's local redirect as databases-role, with a
    token requested through the one client built from the kubeconfig"""
    kube.has_policies()

    connector = host_connector()

    kube.new_client_from_config.assert_called_once_with()
    assert connector.credentials == VaultCredentials(
        ServiceAccountToken(kube.new_client_from_config.return_value),
        auth_role="databases-role",
        default_url="https://127.0.0.1:8210",
    )


def test_host_admin_connector_reads_the_superuser_secret(kube: FakeKube) -> None:
    """then: credentials come from the superuser Secret through the kubeconfig client"""
    kube.has_policies()

    connector = host_admin_connector()

    assert connector.credentials == SecretCredentials(
        kube.new_client_from_config.return_value
    )


# --- cluster_connector and cluster_admin_connector ---


@pytest.mark.parametrize(
    ("use_pooler", "endpoint"),
    [(False, DIRECT), (True, POOLED)],
    ids=["direct", "pooled"],
)
@pytest.mark.parametrize(
    "factory",
    [cluster_connector, cluster_admin_connector],
    ids=["cluster", "cluster-admin"],
)
def test_cluster_factories_use_the_in_cluster_service(
    kube: FakeKube, factory, use_pooler: bool, endpoint: tuple[str, int]
) -> None:
    """then: the connector uses the direct or pooled read-write Service"""
    connector = factory(use_pooler=use_pooler)

    assert (connector.host, connector.port) == endpoint


def test_cluster_connector_logs_in_to_vault_with_the_projected_token(
    kube: FakeKube,
) -> None:
    """then: credentials come from Vault as databases-role with the projected
    token, without a kubeconfig"""
    connector = cluster_connector()

    assert connector.credentials == VaultCredentials(ProjectedToken(), "databases-role")
    kube.new_client_from_config.assert_not_called()


def test_cluster_connector_logs_in_as_a_given_auth_role() -> None:
    """given: auth_role="etl-role"
    then: credentials come from Vault as etl-role"""
    connector = cluster_connector(auth_role="etl-role")

    assert connector.credentials == VaultCredentials(ProjectedToken(), "etl-role")


def test_cluster_admin_connector_reads_the_superuser_secret_in_cluster(
    kube: FakeKube,
) -> None:
    """then: credentials come from the superuser Secret through the in-cluster
    config, without a kubeconfig"""
    connector = cluster_admin_connector()

    assert isinstance(connector.credentials, SecretCredentials)
    kube.load_incluster_config.assert_called_once()
    kube.new_client_from_config.assert_not_called()
