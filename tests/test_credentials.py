"""Tests for the tokens and credential sources."""

import base64
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from kubernetes.client import (
    AuthenticationV1TokenRequest,
    V1Secret,
    V1TokenRequestSpec,
    V1TokenRequestStatus,
)

from pgiscluster import ProjectedToken, SecretCredentials, ServiceAccountToken
from tests.conftest import FakeKube


def make_secret(username: str | None, password: str | None) -> V1Secret:
    """Builds a Secret with base64-encoded data, leaving out any key given as None."""
    data: dict[str, bytes | str] = {
        key: base64.b64encode(value.encode()).decode()
        for key, value in (("username", username), ("password", password))
        if value is not None
    }
    return V1Secret(data=data)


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
