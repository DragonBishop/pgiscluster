"""Connect to a PostGIS database with an endpoint and credentials resolved at runtime."""

from pgiscluster.connector import (
    HOST,
    POOLER_HOST,
    CredentialSource,
    DBConnector,
    EndpointSource,
    ProjectedToken,
    RedirectPolicyEndpoint,
    SecretCredentials,
    ServiceAccountToken,
    ServiceEndpoint,
    VaultCredentials,
    cluster_admin_connector,
    cluster_connector,
    host_admin_connector,
    host_connector,
    incluster_client,
)

__version__ = "0.6.0"

__all__ = [
    "HOST",
    "POOLER_HOST",
    "CredentialSource",
    "DBConnector",
    "EndpointSource",
    "ProjectedToken",
    "RedirectPolicyEndpoint",
    "SecretCredentials",
    "ServiceAccountToken",
    "ServiceEndpoint",
    "VaultCredentials",
    "cluster_admin_connector",
    "cluster_connector",
    "host_admin_connector",
    "host_connector",
    "incluster_client",
]
