"""Shared fixtures that replace the Kubernetes API and the Vault server."""

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock, create_autospec

import kubernetes as k8s
import pytest
import requests

VAULT_URL = "https://vault.example:8200"
LOGIN_URL = f"{VAULT_URL}/v1/auth/kubernetes/login"
CREDS_URL = f"{VAULT_URL}/v1/database/creds/ds-app-role"
POLICY_ENDPOINT = ("169.254.0.5", 5432)


@dataclass
class FakeKube:
    """The mocked Kubernetes loaders and APIs a test can configure and inspect."""

    new_client_from_config: MagicMock
    load_incluster_config: MagicMock
    custom_objects_api: MagicMock
    core_api: MagicMock

    def has_policies(self, count: int = 1) -> None:
        """Makes the policy list return count policies for POLICY_ENDPOINT."""
        ip, port = POLICY_ENDPOINT
        matcher = {"ip": ip, "toPorts": [{"port": str(port), "protocol": "TCP"}]}
        policy = {"spec": {"redirectFrontend": {"addressMatcher": matcher}}}
        self.custom_objects_api.list_cluster_custom_object.return_value = {
            "items": [policy] * count
        }


@pytest.fixture
def kube(monkeypatch: pytest.MonkeyPatch) -> FakeKube:
    """Replaces the Kubernetes config loaders and API classes with mocks."""
    fake = FakeKube(
        new_client_from_config=MagicMock(),
        load_incluster_config=MagicMock(),
        custom_objects_api=create_autospec(k8s.client.CustomObjectsApi).return_value,
        core_api=create_autospec(k8s.client.CoreV1Api).return_value,
    )
    monkeypatch.setattr(
        k8s.config, "new_client_from_config", fake.new_client_from_config
    )
    monkeypatch.setattr(k8s.config, "load_incluster_config", fake.load_incluster_config)
    monkeypatch.setattr(
        k8s.client, "CustomObjectsApi", lambda _: fake.custom_objects_api
    )
    monkeypatch.setattr(k8s.client, "CoreV1Api", lambda _: fake.core_api)
    return fake


@dataclass
class FakeVault:
    """A fake Vault server that records requests and answers from a queue."""

    request: MagicMock
    creds: list[Any] = field(default_factory=list)

    def returns(self, *credentials: dict[str, str]) -> None:
        """Queues one database/creds response body per given data dict."""
        self.creds.extend({"data": data} for data in credentials)

    def returns_a_login(self) -> None:
        """Queues one login for tests that do not inspect its values."""
        self.returns({"username": "v-1", "password": "pw"})

    def calls_to(self, url: str) -> list[Any]:
        """Returns the recorded requests sent to url."""
        return [call for call in self.request.call_args_list if call.args[1] == url]

    def respond(self, method: str, url: str, **kwargs: Any) -> MagicMock:
        """Answers a login with a client token and a creds read with the next body."""
        response = MagicMock(spec=requests.Response)
        login = {"auth": {"client_token": "vault-token"}}
        is_login = url.endswith("/v1/auth/kubernetes/login")
        response.json.return_value = login if is_login else self.creds.pop(0)
        return response


@pytest.fixture
def fake_vault(monkeypatch: pytest.MonkeyPatch) -> FakeVault:
    """Replaces requests.request with a fake Vault server at BAO_ADDR."""
    for variable in ("BAO_ADDR", "VAULT_ADDR", "BAO_CACERT", "VAULT_CACERT"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("BAO_ADDR", VAULT_URL)
    vault = FakeVault(request=MagicMock())
    vault.request.side_effect = vault.respond
    monkeypatch.setattr(requests, "request", vault.request)
    return vault
