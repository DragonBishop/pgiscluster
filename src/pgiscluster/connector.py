"""Connectors that resolve a PostGIS endpoint and fresh credentials at runtime.

A DBConnector takes two callables. Its endpoint source returns (host, port) once,
at construction. Its credential source returns (username, password) each time
the engine opens a new connection. The factories wire the built-in components:

    factory                  endpoint source         credential source
    host_connector           RedirectPolicyEndpoint  VaultCredentials(ServiceAccountToken)
    host_admin_connector     RedirectPolicyEndpoint  SecretCredentials
    cluster_connector        ServiceEndpoint         VaultCredentials(ProjectedToken)
    cluster_admin_connector  ServiceEndpoint         SecretCredentials
"""

import base64
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import kubernetes as k8s
import pandas as pd
import requests
import sqlalchemy as sql
from sqlalchemy import event

HOST = "postgres-cluster-rw.databases.svc.cluster.local"
POOLER_HOST = "postgres-pooler-rw.databases.svc.cluster.local"

EndpointSource = Callable[[], tuple[str, int]]
CredentialSource = Callable[[], tuple[str, str]]
Params = Mapping[str, Any] | Sequence[Any]


class DBConnector:
    """Connects to a PostgreSQL database and queries it.

    Each time the engine opens a connection, the connector hands the driver the
    endpoint and a fresh login. A rotated password reaches the next connection
    on the same engine."""

    def __init__(
        self,
        endpoint: EndpointSource,
        credentials: CredentialSource,
        database: str = "data_science",
    ) -> None:
        self.database = database
        self.credentials = credentials
        self.host, self.port = endpoint()
        self.engine = self._create_engine()

    def _create_engine(self) -> sql.Engine:
        """Returns an engine that fills in the endpoint and login per connection."""
        engine = sql.create_engine("postgresql+psycopg://")

        @event.listens_for(engine, "do_connect")
        def _inject_credentials(dialect, conn_rec, cargs, cparams) -> None:
            username, password = self.credentials()
            cparams.update(
                user=username,
                password=password,
                host=self.host,
                port=self.port,
                dbname=self.database,
            )

        return engine

    def db_query(
        self,
        query_file: str | Path | None = None,
        *,
        query: str | None = None,
        params: Params | None = None,
        geom_col: str | None = None,
    ) -> pd.DataFrame:
        """Runs a SQL query and returns the rows as a DataFrame.

        Give exactly one of query_file (a path to a .sql file) or query (a SQL
        string). Put each value in params and mark its place in the query with
        %(name)s for a dict or %s for a sequence. The driver sends the values
        separately from the SQL text. Give geom_col to decode that geometry
        column into a GeoDataFrame, which needs the geo extra.
        """
        if query is not None and query_file is None:
            sql_text = query
        elif query_file is not None and query is None:
            sql_text = Path(query_file).read_text()
        else:
            raise ValueError("give exactly one of query_file or query")
        if geom_col is None:
            return pd.read_sql(sql_text, self.engine, params=params)
        return _read_postgis(sql_text, self.engine, params, geom_col)


def _read_postgis(
    sql_text: str, engine: sql.Engine, params: Params | None, geom_col: str
) -> pd.DataFrame:
    """Returns the query's rows as a GeoDataFrame with geom_col decoded."""
    try:
        import geopandas as gpd  # optional extra
    except ImportError as error:
        raise ImportError(
            "geom_col needs geopandas. Install pgiscluster[geo]."
        ) from error
    return gpd.read_postgis(sql=sql_text, con=engine, geom_col=geom_col, params=params)


def incluster_client() -> k8s.client.ApiClient:
    """Returns a new client for the pod's in-cluster config.

    The process-wide default configuration stays untouched."""
    configuration = k8s.client.Configuration()
    k8s.config.load_incluster_config(client_configuration=configuration)
    return k8s.client.ApiClient(configuration)


@dataclass(frozen=True)
class ServiceEndpoint:
    """Returns a fixed (host, port), by default the direct in-cluster Service."""

    host: str = HOST
    port: int = 5432

    def __call__(self) -> tuple[str, int]:
        return (self.host, self.port)


@dataclass(frozen=True)
class RedirectPolicyEndpoint:
    """Returns the endpoint of the one Cilium local redirect policy matching label.

    The endpoint is the policy's redirectFrontend ip and first port."""

    api_client: k8s.client.ApiClient
    label: str = "app.kubernetes.io/name=postgres-cluster"
    group: str = "cilium.io"
    plural: str = "ciliumlocalredirectpolicies"
    version: str = "v2"

    def __call__(self) -> tuple[str, int]:
        raw_result = k8s.client.CustomObjectsApi(
            self.api_client
        ).list_cluster_custom_object(
            group=self.group,
            plural=self.plural,
            version=self.version,
            label_selector=self.label,
        )
        if not isinstance(raw_result, dict):
            raise TypeError(
                "expected a dict from list_cluster_custom_object, "
                f"got {type(raw_result).__name__}"
            )
        policies = raw_result["items"]
        if len(policies) != 1:
            raise RuntimeError(
                f"expected exactly one {self.plural} matching label {self.label}, "
                f"found {len(policies)}"
            )
        address_matcher = policies[0]["spec"]["redirectFrontend"]["addressMatcher"]
        return (address_matcher["ip"], int(address_matcher["toPorts"][0]["port"]))


@dataclass(frozen=True)
class ServiceAccountToken:
    """Returns a new short-lived token for a ServiceAccount, through api_client."""

    api_client: k8s.client.ApiClient
    name: str = "databases-openbao-auth"
    namespace: str = "databases"
    audience: str = "openbao"
    seconds: int = 600

    def __call__(self) -> str:
        request = k8s.client.AuthenticationV1TokenRequest(
            spec=k8s.client.V1TokenRequestSpec(
                audiences=[self.audience], expiration_seconds=self.seconds
            )
        )
        response = k8s.client.CoreV1Api(
            self.api_client
        ).create_namespaced_service_account_token(self.name, self.namespace, request)
        if response.status is None or response.status.token is None:
            raise RuntimeError(f"token request for {self.name} returned no token")
        return response.status.token


@dataclass(frozen=True)
class ProjectedToken:
    """Returns the service account token projected into the pod at path."""

    path: str = "/var/run/secrets/openbao/token"

    def __call__(self) -> str:
        try:
            return Path(self.path).read_text().strip()
        except FileNotFoundError as error:
            raise RuntimeError(
                f"no service account token at {self.path}. "
                "Mount a projected token there or pass its path."
            ) from error


@dataclass(frozen=True)
class VaultCredentials:
    """Returns a new database login generated by Vault or OpenBao.

    Each call logs in with Kubernetes auth as auth_role, sending the JWT from
    token, then reads database/creds/database_role. The server address comes
    from BAO_ADDR, then VAULT_ADDR, then default_url. The CA file comes from
    BAO_CACERT, then VAULT_CACERT. Leases are left to expire at their TTL."""

    token: Callable[[], str]
    auth_role: str
    database_role: str = "ds-app-role"
    default_url: str | None = None

    def __call__(self) -> tuple[str, str]:
        jwt = self.token()
        url, verify = self._server()
        login = _vault_request(
            "POST",
            f"{url}/v1/auth/kubernetes/login",
            verify,
            json={"role": self.auth_role, "jwt": jwt},
        )
        source = f"database/creds/{self.database_role}"
        response = _vault_request(
            "GET",
            f"{url}/v1/{source}",
            verify,
            headers={"X-Vault-Token": login["auth"]["client_token"]},
        )
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict) or not {"username", "password"} <= data.keys():
            raise RuntimeError(f"{source} did not return a username and password")
        return (data["username"], data["password"])

    def _server(self) -> tuple[str, str | bool]:
        """Returns the base URL and the CA file to verify it, or True for system CAs."""
        env = os.environ.get
        url = env("BAO_ADDR") or env("VAULT_ADDR") or self.default_url
        if not url:
            raise RuntimeError(
                "set BAO_ADDR or VAULT_ADDR to the secrets backend's address"
            )
        return (url.rstrip("/"), env("BAO_CACERT") or env("VAULT_CACERT") or True)


def _vault_request(method: str, url: str, verify: str | bool, **kwargs: Any) -> Any:
    """Sends one Vault API request and returns its JSON body.

    An error status raises requests.HTTPError."""
    response = requests.request(method, url, verify=verify, timeout=30, **kwargs)
    response.raise_for_status()
    return response.json()


@dataclass(frozen=True)
class SecretCredentials:
    """Returns the decoded username and password in a Kubernetes Secret.

    The default is the Postgres superuser Secret. That credential does not
    expire and reaches every database. Use it for schema changes only."""

    api_client: k8s.client.ApiClient
    name: str = "postgres-superuser-credentials"
    namespace: str = "databases"

    def __call__(self) -> tuple[str, str]:
        secret = k8s.client.CoreV1Api(self.api_client).read_namespaced_secret(
            self.name, self.namespace
        )
        data = secret.data or {}
        if not {"username", "password"} <= data.keys():
            raise RuntimeError(
                f"{self.name} Secret does not hold a username and password"
            )
        username, password = (
            base64.b64decode(data[key]).decode() for key in ("username", "password")
        )
        return (username, password)


def host_connector(
    database: str = "data_science", endpoint: EndpointSource | None = None
) -> DBConnector:
    """Returns a connector for a workstation that logs in through Vault.

    The current kubeconfig context finds the database and requests the token
    for each Vault login. Vault defaults to its local redirect."""
    api_client = k8s.config.new_client_from_config()
    credentials = VaultCredentials(
        ServiceAccountToken(api_client),
        auth_role="databases-role",
        default_url="https://127.0.0.1:8210",
    )
    return DBConnector(
        endpoint or RedirectPolicyEndpoint(api_client), credentials, database
    )


def host_admin_connector(
    database: str = "data_science", endpoint: EndpointSource | None = None
) -> DBConnector:
    """Returns a connector for a workstation that logs in as the Postgres superuser."""
    api_client = k8s.config.new_client_from_config()
    return DBConnector(
        endpoint or RedirectPolicyEndpoint(api_client),
        SecretCredentials(api_client),
        database,
    )


def cluster_connector(
    database: str = "data_science",
    endpoint: EndpointSource | None = None,
    *,
    auth_role: str = "databases-role",
    use_pooler: bool = False,
) -> DBConnector:
    """Returns a connector for a pod that logs in through Vault as auth_role.

    The pod's projected token authenticates each Vault login."""
    credentials = VaultCredentials(ProjectedToken(), auth_role)
    return DBConnector(endpoint or _service_endpoint(use_pooler), credentials, database)


def cluster_admin_connector(
    database: str = "data_science",
    endpoint: EndpointSource | None = None,
    *,
    use_pooler: bool = False,
) -> DBConnector:
    """Returns a connector for a pod that logs in as the Postgres superuser.

    The pod's in-cluster config reads the superuser Secret."""
    return DBConnector(
        endpoint or _service_endpoint(use_pooler),
        SecretCredentials(incluster_client()),
        database,
    )


def _service_endpoint(use_pooler: bool) -> ServiceEndpoint:
    """Returns the in-cluster read-write Service, direct or pooled."""
    return ServiceEndpoint(POOLER_HOST if use_pooler else HOST)
