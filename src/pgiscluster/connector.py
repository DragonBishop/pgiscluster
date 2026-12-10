"""Connectors that resolve a PostGIS address and fresh credentials at runtime.

Each connector answers two questions, where is the database and who logs in,
through two methods its subclasses fill in:

    _get_target         -> (host, port), resolved once at construction
    _get_credentials    -> (username, password), fetched on every new connection

                        _get_target                  _get_credentials
    HostDBConnector     RedirectPolicyEndpoint       OpenBao database/creds
    HostAdminDBConnector     (inherited)             SecretCredentials
    ClusterDBConnector  ServiceEndpoint              OpenBao database/creds
    ClusterAdminDBConnector  (inherited)             SecretCredentials, in-cluster
"""

import base64
import os
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

import geopandas as gpd
import hvac
import kubernetes as k8s
import pandas as pd
import sqlalchemy as sql
from sqlalchemy import event

CREDENTIAL_KEYS = ("username", "password")
HOST = "postgres-cluster-rw.databases.svc.cluster.local"
POOLER_HOST = "postgres-pooler-rw.databases.svc.cluster.local"


def _first_env(*names: str) -> str | None:
    """Returns the value of the first of the given environment variables that is set."""
    return next((os.environ[name] for name in names if name in os.environ), None)


def _logged_in_client(
    auth_role: str, jwt: str, default_url: str | None = None
) -> hvac.Client:
    """Returns a client logged in to OpenBao or Vault with Kubernetes auth as auth_role.

    The server address comes from BAO_ADDR, then VAULT_ADDR, then default_url,
    and its CA file from BAO_CACERT, then VAULT_CACERT."""
    url = _first_env("BAO_ADDR", "VAULT_ADDR") or default_url
    if url is None:
        raise RuntimeError(
            "set BAO_ADDR or VAULT_ADDR to the secrets backend's address"
        )
    ca_cert = _first_env("BAO_CACERT", "VAULT_CACERT")
    client = hvac.Client(url=url, verify=ca_cert or True)
    client.auth.kubernetes.login(role=auth_role, jwt=jwt)
    return client


def _generated_credentials(client: hvac.Client, database_role: str) -> tuple[str, str]:
    """Returns a newly generated (username, password) for database_role."""
    response = client.secrets.database.generate_credentials(name=database_role)
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict):
        raise TypeError(f"expected a data mapping from database/creds/{database_role}")
    return _username_password(data, f"database/creds/{database_role} response")


def _username_password(data: Mapping[str, Any], source: str) -> tuple[Any, Any]:
    """Returns data's username and password, raising if either is missing."""
    missing_keys = [key for key in CREDENTIAL_KEYS if key not in data]
    if missing_keys:
        raise RuntimeError(f"{source} missing key(s): {', '.join(missing_keys)}")
    return (data["username"], data["password"])


class DBConnector(ABC):
    """Connects to a PostgreSQL database and queries it.

    The engine's URL holds no address or login. Both are filled in each time
    SQLAlchemy opens a new connection, so a rotated password reaches the next
    connection without rebuilding the engine."""

    def __init__(
        self,
        database: str = "data_science",
        target_resolver: Callable[[], tuple[str, int]] | None = None,
    ) -> None:
        self.database = database
        self.host, self.port = (target_resolver or self._get_target)()
        self.engine = self._create_engine()

    @abstractmethod
    def _get_target(self) -> tuple[str, int]:
        """Returns the (host, port) to connect to."""
        raise NotImplementedError

    @abstractmethod
    def _get_credentials(self) -> tuple[str, str]:
        """Returns a fresh (username, password) pair."""
        raise NotImplementedError

    def _create_engine(self) -> sql.Engine:
        """Returns an engine that fills in the address and login per connection."""
        engine = sql.create_engine("postgresql+psycopg://")

        @event.listens_for(engine, "do_connect")
        def _inject_credentials(dialect, conn_rec, cargs, cparams) -> None:
            username, password = self._get_credentials()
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
        geom_col: str | None = None,
    ) -> pd.DataFrame | gpd.GeoDataFrame:
        """Runs a SQL query against the database, returning a DataFrame.

        Give exactly one of query_file (a path to a .sql file) or query (a
        literal SQL string). Give geom_col to decode that geometry column and
        get a GeoDataFrame. Leave it out to get a plain DataFrame.
        """
        if query is not None and query_file is None:
            sql_text = query
        elif query_file is not None and query is None:
            sql_text = Path(query_file).read_text()
        else:
            raise ValueError("give exactly one of query_file or query")
        if geom_col is None:
            return pd.read_sql(sql_text, self.engine)
        return gpd.read_postgis(sql=sql_text, con=self.engine, geom_col=geom_col)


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


def incluster_client() -> k8s.client.ApiClient:
    """Returns a new client for the pod's in-cluster config.

    The process-wide default configuration stays untouched."""
    configuration = k8s.client.Configuration()
    k8s.config.load_incluster_config(client_configuration=configuration)
    return k8s.client.ApiClient(configuration)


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


class HostDBConnector(DBConnector):
    """Connects to the database from outside the cluster, through the current
    kubeconfig context, using short-lived credentials from OpenBao.

    Requests a ServiceAccountToken through the kubeconfig, logs in to
    OpenBao with Kubernetes auth as AUTH_ROLE through its local redirect at
    BAO_URL, then reads database/creds/DATABASE_ROLE. BAO_ADDR or VAULT_ADDR
    overrides BAO_URL, and BAO_CACERT or VAULT_CACERT names OpenBao's CA file."""

    BAO_URL: str = "https://127.0.0.1:8210"
    AUTH_ROLE: str = "databases-role"
    DATABASE_ROLE: str = "ds-app-role"

    @cached_property
    def _api_client(self) -> k8s.client.ApiClient:
        """Returns this connector's own client for the current kubeconfig context,
        leaving the process-wide default configuration untouched."""
        return k8s.config.new_client_from_config()

    def _get_target(self) -> tuple[str, int]:
        """Returns the endpoint of the cluster's Cilium local redirect policy."""
        return RedirectPolicyEndpoint(self._api_client)()

    def _get_credentials(self) -> tuple[str, str]:
        """Returns a fresh (username, password) pair from OpenBao."""
        token = ServiceAccountToken(self._api_client)()
        client = _logged_in_client(self.AUTH_ROLE, token, self.BAO_URL)
        return _generated_credentials(client, self.DATABASE_ROLE)


class HostAdminDBConnector(HostDBConnector):
    """Connects to the database from outside the cluster using the Postgres
    superuser credential, for schema/DDL changes rather than routine queries.

    Unlike HostDBConnector's dynamic lease, this credential is static
    (doesn't expire or rotate) and unscoped to a single database — it's the
    same credential CloudNativePG itself uses for cluster bootstrap and
    reconciliation. Use deliberately, not as a default."""

    def _get_credentials(self) -> tuple[str, str]:
        """Returns the (username, password) pair decoded from the superuser Secret."""
        return SecretCredentials(self._api_client)()


class ClusterDBConnector(DBConnector):
    """Connects to the database from inside a pod, using short-lived
    credentials generated by OpenBao or Vault on every new connection.

    Logs in with Kubernetes auth as AUTH_ROLE, sending the projected service
    account token at TOKEN_PATH, then reads database/creds/DATABASE_ROLE.
    The server address comes from BAO_ADDR, then VAULT_ADDR, and its CA file
    from BAO_CACERT, then VAULT_CACERT. Leases are not revoked; each ends at
    its TTL."""

    DATABASE_ROLE: str = "ds-app-role"
    AUTH_ROLE: str | None = None
    TOKEN_PATH: str = "/var/run/secrets/openbao/token"

    def __init__(
        self,
        database: str = "data_science",
        target_resolver: Callable[[], tuple[str, int]] | None = None,
        *,
        use_pooler: bool = False,
    ) -> None:
        """Selects the direct or pooled Service, unless a resolver is supplied."""
        self._use_pooler = use_pooler
        super().__init__(database, target_resolver)

    def _get_target(self) -> tuple[str, int]:
        """Returns the selected in-cluster read-write Service endpoint."""
        return ServiceEndpoint(POOLER_HOST if self._use_pooler else HOST)()

    def _get_credentials(self) -> tuple[str, str]:
        """Returns a fresh (username, password) pair from the secrets backend."""
        return _generated_credentials(self._logged_in_client(), self.DATABASE_ROLE)

    def _logged_in_client(self) -> hvac.Client:
        """Returns a client logged in to the backend as AUTH_ROLE."""
        if self.AUTH_ROLE is None:
            raise RuntimeError(
                "set AUTH_ROLE to the Kubernetes auth role this pod logs in as"
            )
        return _logged_in_client(self.AUTH_ROLE, ProjectedToken(self.TOKEN_PATH)())


class ClusterAdminDBConnector(ClusterDBConnector):
    """Connects to the database from inside a pod using the Postgres superuser
    credential, for schema/DDL changes rather than routine queries.

    Reads the same Secret as HostAdminDBConnector through the pod's in-cluster
    config, so the pod's ServiceAccount needs get on that Secret. The credential
    doesn't expire and isn't scoped to one database. Use deliberately, not as a
    default."""

    @cached_property
    def _api_client(self) -> k8s.client.ApiClient:
        """Returns this connector's own client for the pod's in-cluster config."""
        return incluster_client()

    def _get_credentials(self) -> tuple[str, str]:
        """Returns the (username, password) pair decoded from the superuser Secret."""
        return SecretCredentials(self._api_client)()
