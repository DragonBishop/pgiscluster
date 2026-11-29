# pgiscluster

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/DragonBishop/pgiscluster/blob/main/LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)

Python classes for connecting to and querying a PostGIS database, with credentials resolved dynamically at runtime.

**Status: Alpha.** `HostDBConnector` and `HostAdminDBConnector` connect from a workstation, and `ClusterDBConnector` and `ClusterAdminDBConnector` connect from inside a pod. Their default addresses and credential sources assume specific cluster infrastructure, but all of them are plain, overridable class attributes and methods. This package is a prototype. Its successor, Cluster Connect, will replace it.

## Key features

- Fetches a fresh OpenBao (or Vault) database login on every connection, so rotation is picked up automatically. The admin connectors read the Postgres superuser Secret instead.
- Resolves the database address live from the cluster.
- Query results returned as GeoDataFrames for downstream GIS/analytics work.

## Install

```bash
pip install pgiscluster
```

## Container image

Each published release pushes `ghcr.io/dragonbishop/pgiscluster:<version>` (`.github/workflows/image.yml`). The image holds the package in `/app/.venv`, on `PATH`, and runs as UID 1000.

## Requirements

- Python >= 3.11
- For the host connectors, a `kubectl` context that can:
  - read CustomResourceDefinitions and their custom objects, for address discovery;
  - create tokens for the ServiceAccount `databases-openbao-auth` in `databases` (`HostDBConnector`);
  - read the Secret `postgres-superuser-credentials` in `databases` (`HostAdminDBConnector`).
- A reachable host:port for the database. By default, resolved via a Cilium `CiliumLocalRedirectPolicy` labeled `app.kubernetes.io/name=postgres-cluster`.
- See [Configuration](#configuration) for alternatives to defaults.

## Usage

```python
from pgiscluster import HostDBConnector

connector = HostDBConnector()
df = connector.db_query(
    "queries/nearby.sql", geom_col="geom"
)  # from a .sql file (default)
df = connector.db_query(query="SELECT * FROM my_table", geom_col="geom")  # literal SQL
```

`HostDBConnector` resolves the database host/port at construction, then fetches a fresh username/password pair on every connection attempt.

### Configuration

#### `HostDBConnector`

`HostDBConnector(database="data_science", target_resolver=None)`: `database` is the target database name, defaulting to `"data_science"`.

By default, `HostDBConnector` resolves host/port from the one `CiliumLocalRedirectPolicy` labeled `app.kubernetes.io/name=postgres-cluster`, reading the address from its `spec.redirectFrontend.addressMatcher`. The class attributes `POLICY_KIND` and `POLICY_LABEL` set the kind and label. Each connector builds its own Kubernetes client from the current kubeconfig context and leaves the process-wide default alone, so two connectors never share state. For a different mechanism (a NodePort/LoadBalancer Service, a port-forward, a socat proxy), override `_get_target` in a subclass to reuse the same logic across many instances, or pass `target_resolver`, a zero-argument callable returning `(host, port)`, for a one-off:

```python
connector = HostDBConnector(target_resolver=lambda: ("localhost", 5432))
```

On every new connection it requests a short-lived token for `SERVICE_ACCOUNT` in `SERVICE_ACCOUNT_NAMESPACE` through the kubeconfig, logs in to OpenBao with Kubernetes auth as `AUTH_ROLE`, and reads `database/creds/<DATABASE_ROLE>`. OpenBao is reached at `BAO_URL`, its local redirect on the workstation. `BAO_ADDR` or `VAULT_ADDR` overrides it, and `BAO_CACERT` or `VAULT_CACERT` names its CA file.

| Attribute | Default |
| :--- | :--- |
| `SERVICE_ACCOUNT`, `SERVICE_ACCOUNT_NAMESPACE` | `"databases-openbao-auth"`, `"databases"` |
| `AUTH_ROLE` | `"databases-role"` |
| `DATABASE_ROLE` | `"ds-app-role"` |
| `BAO_URL` | `"https://127.0.0.1:8210"` |

`db_query(query_file=None, *, query=None, geom_col)` runs a SQL query and returns a [GeoDataFrame](https://geopandas.org/), decoding one geometry column per call. Give exactly one of `query_file` (a path to a `.sql` file, the default) or `query` (a literal SQL string). Giving both, or neither, raises `ValueError`.

#### `HostAdminDBConnector`

A `HostDBConnector` subclass that reads the cluster's Postgres **superuser** credential from the Secret `SECRET_NAME` in `SECRET_NAMESPACE` (default `postgres-superuser-credentials` in `databases`), instead of the scoped dynamic login, for schema/DDL changes:

```python
from pgiscluster import HostAdminDBConnector

connector = HostAdminDBConnector()
```

#### `ClusterDBConnector`

For code running inside the cluster, such as Prefect flow-run Jobs. On every new connection it logs in to OpenBao (or Vault) with Kubernetes auth, then generates a fresh database login from `database/creds/<DATABASE_ROLE>`. It needs no kubeconfig and no read access to Secrets.

The class attributes:

| Attribute | Default | Meaning |
| :--- | :--- | :--- |
| `AUTH_ROLE` | `None` (required) | The OpenBao Kubernetes auth role the pod logs in as |
| `DATABASE_ROLE` | `"ds-app-role"` | The database secrets engine role to read |
| `TOKEN_PATH` | `"/var/run/secrets/openbao/token"` | The projected service account token to log in with |
| `HOST`, `PORT` | `"postgres-cluster-rw.databases.svc.cluster.local"`, `5432` | The direct in-cluster read-write Service |
| `POOLER_HOST` | `"postgres-pooler-rw.databases.svc.cluster.local"` | The in-cluster PgBouncer Service |

`AUTH_ROLE` has no default, because each app logs in with its own role. Set it in a subclass:

```python
from pgiscluster import ClusterDBConnector


class EtlDB(ClusterDBConnector):
    AUTH_ROLE = "etl-role"


connector = EtlDB(database="etl", use_pooler=True)
```

Pass `use_pooler=True` for transaction pooling. Add `data-cluster/postgres-client: "true"` to the pod template in the data science cluster. Omit the flag or set `use_pooler=False` to use the direct primary for session-level features such as `LISTEN` and advisory locks. A custom `target_resolver` takes precedence. Host connectors can use that resolver to target a pooler forwarded to a local port.

The server address comes from `BAO_ADDR`, then `VAULT_ADDR`, and its CA file from `BAO_CACERT`, then `VAULT_CACERT`. With no CA file set, the system CAs are used. Postgres TLS follows libpq's own `PGSSLMODE` and `PGSSLROOTCERT` variables.

The pod needs:

- an OpenBao Kubernetes auth role bound to its service account, with a policy that can `read` `database/creds/<DATABASE_ROLE>`;
- a projected token for the audience the auth role checks, mounted at `TOKEN_PATH`;
- a network policy allowing egress to OpenBao on 8200 and to Postgres on 5432.

```yaml
volumes:
  - name: openbao-token
    projected:
      sources:
        - serviceAccountToken:
            audience: openbao
            expirationSeconds: 600
            path: token
containers:
  - volumeMounts:
      - {name: openbao-token, mountPath: /var/run/secrets/openbao, readOnly: true}
```

Each connection creates a new database login with its own lease. Leases are not revoked when connections close, so each one lasts until its TTL ends. Keep the role's TTL short.

#### `ClusterAdminDBConnector`

A `ClusterDBConnector` subclass for schema/DDL changes from inside a pod. It reads the same superuser Secret as `HostAdminDBConnector` (`SECRET_NAME` in `SECRET_NAMESPACE`) through the pod's in-cluster config, so it needs no OpenBao login:

```python
from pgiscluster import ClusterAdminDBConnector

connector = ClusterAdminDBConnector()
```

The pod's ServiceAccount needs `get` on that Secret, through a Role in `SECRET_NAMESPACE` limited by `resourceNames`. The credential is static and unscoped, so grant that to as few ServiceAccounts as you can.

## License

See [MIT LICENSE](https://github.com/DragonBishop/pgiscluster/blob/main/LICENSE).

## Links

- [Source](https://github.com/DragonBishop/pgiscluster)
- [Issues](https://github.com/DragonBishop/pgiscluster/issues)
- [Changelog](https://github.com/DragonBishop/pgiscluster/blob/main/CHANGELOG.md)

`pgiscluster` was originally developed inside the [Data Science Cluster](https://github.com/DragonBishop/data_science_cluster) repo, the reference cluster its defaults are built against. If you want to contribute, open a development branch and then submit a pull request.
