"""Tests for RedirectPolicyEndpoint."""

from unittest.mock import MagicMock

import kubernetes as k8s
import pytest

from pgiscluster import RedirectPolicyEndpoint
from tests.conftest import POLICY_ENDPOINT, FakeKube

LABEL = "app.kubernetes.io/name=postgres-cluster"


def test_redirect_policy_endpoint_returns_the_policy_endpoint(kube: FakeKube) -> None:
    """given: exactly one cilium.io/v2 local redirect policy matches the label
    then: returns (ip, port) from its redirectFrontend.addressMatcher"""
    kube.has_policies()

    assert RedirectPolicyEndpoint(MagicMock())() == POLICY_ENDPOINT
    kube.custom_objects_api.list_cluster_custom_object.assert_called_once_with(
        group="cilium.io",
        plural="ciliumlocalredirectpolicies",
        version="v2",
        label_selector=LABEL,
    )


@pytest.mark.parametrize("count", [0, 2], ids=["zero", "multiple"])
def test_redirect_policy_endpoint_raises_unless_exactly_one_policy_matches(
    kube: FakeKube, count: int
) -> None:
    """given: zero or several policies match the label
    then: raises RuntimeError naming the label and the count found"""
    kube.has_policies(count)

    with pytest.raises(RuntimeError, match=rf"{LABEL}, found {count}$"):
        RedirectPolicyEndpoint(MagicMock())()


def test_redirect_policy_endpoint_raises_when_response_is_not_a_dict(
    kube: FakeKube,
) -> None:
    """given: the policy list returns something other than a dict
    then: raises TypeError naming the type"""
    kube.custom_objects_api.list_cluster_custom_object.return_value = []

    with pytest.raises(TypeError, match="got list"):
        RedirectPolicyEndpoint(MagicMock())()


@pytest.mark.integration
def test_cluster_serves_the_redirect_policy_version() -> None:
    """given: the current kubeconfig context points at a cluster running Cilium
    then: the cluster serves the group, plural and version RedirectPolicyEndpoint uses"""
    api_client = k8s.config.new_client_from_config()
    endpoint = RedirectPolicyEndpoint(api_client)

    crd = k8s.client.ApiextensionsV1Api(api_client).read_custom_resource_definition(
        f"{endpoint.plural}.{endpoint.group}"
    )

    served = [version.name for version in crd.spec.versions if version.served]
    assert endpoint.version in served
