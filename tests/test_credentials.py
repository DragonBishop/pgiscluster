"""Tests for the tokens and credential sources."""

import base64
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
from kubernetes.client import (
    AuthenticationV1TokenRequest,
    V1Secret,
    V1TokenRequestSpec,
    V1TokenRequestStatus,
)

from pgiscluster import (
    ProjectedToken,
    SecretCredentials,
    ServiceAccountToken,
    VaultCredentials,
)
from tests.conftest import CREDS_URL, LOGIN_URL, VAULT_URL, FakeKube, FakeVault


def make_secret(username: str | None, password: str | None) -> V1Secret:
    """Builds a Secret with base64-encoded data, leaving out any key given as None."""
    data: dict[str, bytes | str] = {
        key: base64.b64encode(value.encode()).decode()
        for key, value in (("username", username), ("password", password))
        if value is not None
    }
    return V1Secret(data=data)


@pytest.fixture
def credentials() -> VaultCredentials:
    """Vault credentials for etl-role that send a fixed token."""
    return VaultCredentials(lambda: "kube-jwt", "etl-role")


# --- ServiceAccountToken ---


def test_service_account_token_requests_a_token_for_the_service_account(
    kube: FakeKube,
) -> None:
    """given: the API server issues a token
    then: returns it, requested for the ServiceAccount, audience and lifetime"""
    kube.core_api.create_namespaced_service_account_token.return_value = (
        AuthenticationV1TokenRequest(
            spec=V1TokenRequestSpec(audiences=["openbao"]),
            status=V1TokenRequestStatus(
                token="kube-jwt", expiration_timestamp=datetime(2026, 1, 1, tzinfo=UTC)
            ),
        )
    )

    assert ServiceAccountToken(MagicMock())() == "kube-jwt"
    name, namespace, request = (
        kube.core_api.create_namespaced_service_account_token.call_args.args
    )
    assert (name, namespace) == ("databases-openbao-auth", "databases")
    assert request.spec.audiences == ["openbao"]
    assert request.spec.expiration_seconds == 600


def test_service_account_token_raises_when_response_has_no_token(
    kube: FakeKube,
) -> None:
    """given: the TokenRequest response has no status
    then: raises RuntimeError naming the ServiceAccount"""
    kube.core_api.create_namespaced_service_account_token.return_value = (
        AuthenticationV1TokenRequest(spec=V1TokenRequestSpec(audiences=["openbao"]))
    )

    with pytest.raises(RuntimeError, match="databases-openbao-auth returned no token"):
        ServiceAccountToken(MagicMock())()


# --- ProjectedToken ---


def test_projected_token_returns_the_file_contents_stripped(tmp_path: Path) -> None:
    """given: a token file ending in a newline
    then: returns its contents without the newline"""
    token_file = tmp_path / "token"
    token_file.write_text("projected-jwt\n")

    assert ProjectedToken(str(token_file))() == "projected-jwt"


def test_projected_token_raises_when_file_missing(tmp_path: Path) -> None:
    """given: no file at path, as when the projected volume is not mounted
    then: raises RuntimeError naming the path"""
    missing = str(tmp_path / "token")

    with pytest.raises(RuntimeError, match=missing):
        ProjectedToken(missing)()


# --- VaultCredentials ---


def test_vault_credentials_returns_the_generated_login(
    fake_vault: FakeVault, credentials: VaultCredentials
) -> None:
    """given: database/creds/ds-app-role returns a username and password
    then: returns that (username, password)"""
    fake_vault.returns({"username": "v-etl", "password": "pw"})

    assert credentials() == ("v-etl", "pw")


def test_vault_credentials_logs_in_with_the_token_as_auth_role(
    fake_vault: FakeVault, credentials: VaultCredentials
) -> None:
    """then: logs in with Kubernetes auth as auth_role, sending the token"""
    fake_vault.returns_a_login()

    credentials()

    (login,) = fake_vault.calls_to(LOGIN_URL)
    assert login.args[0] == "POST"
    assert login.kwargs["json"] == {"role": "etl-role", "jwt": "kube-jwt"}


def test_vault_credentials_reads_creds_with_the_login_token(
    fake_vault: FakeVault, credentials: VaultCredentials
) -> None:
    """then: reads database/creds/ds-app-role with the client token from the login"""
    fake_vault.returns_a_login()

    credentials()

    (read,) = fake_vault.calls_to(CREDS_URL)
    assert read.args[0] == "GET"
    assert read.kwargs["headers"] == {"X-Vault-Token": "vault-token"}


def test_vault_credentials_fetches_fresh_each_call(
    fake_vault: FakeVault, credentials: VaultCredentials
) -> None:
    """given: Vault returns a different login on each read
    then: each call logs in and reads again, returning that call's values"""
    fake_vault.returns(
        {"username": "v-1", "password": "pw-1"},
        {"username": "v-2", "password": "pw-2"},
    )

    assert credentials() == ("v-1", "pw-1")
    assert credentials() == ("v-2", "pw-2")
    assert len(fake_vault.calls_to(LOGIN_URL)) == 2


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"username": "v-1"}},
        {"data": {"password": "pw"}},
        {},
    ],
    ids=["no-password", "no-username", "no-data"],
)
def test_vault_credentials_raises_without_a_username_and_password(
    fake_vault: FakeVault, credentials: VaultCredentials, body: dict
) -> None:
    """given: the creds response lacks data, a username or a password
    then: raises RuntimeError naming the path"""
    fake_vault.creds.append(body)

    with pytest.raises(
        RuntimeError,
        match="database/creds/ds-app-role did not return a username and password",
    ):
        credentials()


def test_vault_credentials_raises_on_http_error(
    fake_vault: FakeVault, credentials: VaultCredentials
) -> None:
    """given: Vault rejects the login
    then: raises requests.HTTPError"""
    rejected = MagicMock(spec=requests.Response)
    rejected.raise_for_status.side_effect = requests.HTTPError("403 Forbidden")
    fake_vault.request.side_effect = None
    fake_vault.request.return_value = rejected

    with pytest.raises(requests.HTTPError, match="403"):
        credentials()


@pytest.mark.parametrize(
    ("environment", "url", "verify"),
    [
        pytest.param(
            {"BAO_ADDR": "https://bao:8200", "VAULT_ADDR": "https://vault:8200"},
            "https://bao:8200",
            True,
            id="bao-addr-wins",
        ),
        pytest.param(
            {"VAULT_ADDR": "https://vault:8200", "VAULT_CACERT": "/vault/ca.crt"},
            "https://vault:8200",
            "/vault/ca.crt",
            id="vault-fallback",
        ),
        pytest.param(
            {"BAO_ADDR": "", "VAULT_ADDR": "https://vault:8200"},
            "https://vault:8200",
            True,
            id="empty-bao-addr-skipped",
        ),
        pytest.param(
            {
                "BAO_ADDR": "https://bao:8200",
                "BAO_CACERT": "/bao/ca.crt",
                "VAULT_CACERT": "/vault/ca.crt",
            },
            "https://bao:8200",
            "/bao/ca.crt",
            id="bao-cacert-wins",
        ),
        pytest.param({}, "https://default:8200", True, id="default-url"),
    ],
)
def test_vault_credentials_finds_the_server_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    fake_vault: FakeVault,
    environment: dict[str, str],
    url: str,
    verify: str | bool,
) -> None:
    """given: BAO_* and VAULT_* address and CA variables, and a default_url
    then: uses BAO_* first, then VAULT_*, then default_url, and verifies with the
    system CAs when no CA file is named"""
    monkeypatch.delenv("BAO_ADDR")
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)
    fake_vault.returns_a_login()

    VaultCredentials(lambda: "jwt", "etl-role", default_url="https://default:8200")()

    login = fake_vault.request.call_args_list[0]
    assert login.args[1] == f"{url}/v1/auth/kubernetes/login"
    assert login.kwargs["verify"] == verify


def test_vault_credentials_raises_when_no_address_set(
    monkeypatch: pytest.MonkeyPatch,
    fake_vault: FakeVault,
    credentials: VaultCredentials,
) -> None:
    """given: neither BAO_ADDR nor VAULT_ADDR is set, and no default_url
    then: raises RuntimeError naming both, before sending a request"""
    monkeypatch.delenv("BAO_ADDR")

    with pytest.raises(RuntimeError, match="BAO_ADDR or VAULT_ADDR"):
        credentials()
    fake_vault.request.assert_not_called()


def test_vault_credentials_trims_a_trailing_slash_from_the_address(
    monkeypatch: pytest.MonkeyPatch,
    fake_vault: FakeVault,
    credentials: VaultCredentials,
) -> None:
    """given: BAO_ADDR ends in a slash
    then: the request URLs do not double it"""
    monkeypatch.setenv("BAO_ADDR", f"{VAULT_URL}/")
    fake_vault.returns_a_login()

    credentials()

    assert len(fake_vault.calls_to(LOGIN_URL)) == 1


# --- SecretCredentials ---


def test_secret_credentials_returns_the_decoded_pair(kube: FakeKube) -> None:
    """given: the superuser Secret holds base64 username and password
    then: returns the decoded (username, password)"""
    kube.core_api.read_namespaced_secret.return_value = make_secret("postgres", "pw")

    assert SecretCredentials(MagicMock())() == ("postgres", "pw")
    kube.core_api.read_namespaced_secret.assert_called_once_with(
        "postgres-superuser-credentials", "databases"
    )


@pytest.mark.parametrize(
    "secret",
    [make_secret("postgres", None), make_secret(None, "pw"), V1Secret(data=None)],
    ids=["no-password", "no-username", "no-data"],
)
def test_secret_credentials_raises_without_a_username_and_password(
    kube: FakeKube, secret: V1Secret
) -> None:
    """given: the Secret lacks data, a username or a password
    then: raises RuntimeError naming the Secret"""
    kube.core_api.read_namespaced_secret.return_value = secret

    with pytest.raises(
        RuntimeError,
        match="postgres-superuser-credentials Secret does not hold a username",
    ):
        SecretCredentials(MagicMock())()
