# pgiscluster

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/DragonBishop/pgiscluster/blob/main/LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)

pgiscluster connects Python code to a PostGIS database that runs in a Kubernetes cluster. It finds the database endpoint, its host and port, when you create a connector. It fetches a fresh login each time it opens a database connection.

**Status: Alpha.** The defaults match the [Data Science Cluster](https://github.com/DragonBishop/data_science_cluster), the reference cluster this package was built against. Every default is a field on a small component that you can replace. This package is a prototype. Its successor, Cluster Connect, will replace it.

## Key features

- Fetches a fresh Vault or OpenBao database login for each new connection. A rotated password takes effect on the next connection.
- Reads the Postgres superuser Secret for schema changes.
- Finds the database endpoint from a Cilium local redirect policy or an in-cluster Service.
- Returns query results as pandas DataFrames, or as GeoDataFrames with the `geo` extra.
- Builds every connector from small parts that you can swap or write yourself.

## Install

```bash
pip install pgiscluster          # DataFrames
pip install 'pgiscluster[geo]'   # adds geopandas for GeoDataFrames
```

pgiscluster needs Python 3.11 or later.

## Quick start

Pick a factory by where your code runs and what it does.

| Code runs on | Routine queries | Schema changes |
| :--- | :--- | :--- |
| a workstation, through your kubeconfig | `host_connector()` | `host_admin_connector()` |
| a pod inside the cluster | `cluster_connector()` | `cluster_admin_connector()` |

Then create a connector and query it.

```python
import pgiscluster

connector = pgiscluster.host_connector()
df = connector.db_query(query="SELECT id, name FROM places LIMIT 10")
```

Each factory needs some cluster access. Its section under [Factories](#factories) lists what it needs.

## Querying

`db_query(query_file=None, *, query=None, params=None, geom_col=None)` runs one SQL query and returns its rows as a DataFrame. Give exactly one of `query_file` or `query`. Giving both, or neither, raises `ValueError`.

To run SQL from a file, pass its path as the first argument.

```python
df = connector.db_query("queries/nearby.sql")
```

To run a SQL string, pass it as `query`.

```python
df = connector.db_query(query="SELECT count(*) FROM places")
```

### Pass values with `params`

Put every value that comes from outside the query in `params`. That includes user input, pipeline arguments and file contents. In the query, mark each value's place with `%(name)s` and pass a dict.

```python
df = connector.db_query(
    query="SELECT * FROM places WHERE name = %(name)s AND kind = %(kind)s",
    params={"name": name, "kind": "park"},
)
```

Positional `%s` markers take a tuple or list.

```python
df = connector.db_query(query="SELECT * FROM places WHERE id = %s", params=(place_id,))
```

`params` works the same with `query_file` and with `geom_col`.

```python
gdf = connector.db_query("queries/within.sql", params={"km": 5}, geom_col="geom")
```

psycopg sends the values to Postgres separately from the SQL text. Postgres treats each one as data, whatever characters it holds. A name such as `x'; DROP TABLE places; --` is matched as a name.

Never build the query with an f-string, `%` or `.format()`. Each of those puts the value into the SQL text, where Postgres runs it as SQL.

```python
connector.db_query(query=f"SELECT * FROM places WHERE name = '{name}'")  # unsafe
```

Follow these rules when you write a query with `params`.

- Write a literal `%` as `%%`, for example `LIKE 'park%%'`.
- Leave the marker unquoted. Write `%(name)s` and psycopg adds the quoting.
- For a pattern match, put the wildcards in the value, for example `WHERE name ILIKE %(pattern)s` with `{"pattern": f"%{term}%"}`.
- For a list, use `= ANY(%(ids)s)` with a Python list, for example `{"ids": [1, 2, 3]}`.

Markers stand for values only. A table or column name chosen at run time cannot be a parameter. Choose it from a fixed set of names in your code.

```python
COLUMNS = {"name", "kind"}
if column not in COLUMNS:
    raise ValueError(f"unknown column {column}")
df = connector.db_query(query=f"SELECT {column} FROM places")
```

### Get a GeoDataFrame

To get a GeoDataFrame, name the geometry column in `geom_col`. This needs the `geo` extra. Without it, `geom_col` raises `ImportError`.

```python
gdf = connector.db_query(query="SELECT id, geom FROM places", geom_col="geom")
```

### Use the engine directly

`connector.engine` is a plain SQLAlchemy engine. Use it for anything `db_query` does not cover, such as writing a DataFrame back.

```python
df.to_sql("places_copy", connector.engine, if_exists="replace")
```

## How a connection is made

`DBConnector` is built from two zero-argument functions. The first is an endpoint source, which returns the database's `(host, port)`. The second is a credential source, which returns a `(username, password)`. With a local Postgres server and a fixed login, both can be lambdas:

```python
import pgiscluster

connector = pgiscluster.DBConnector(
    lambda: ("localhost", 5432), lambda: ("app", "secret")
)
```

The factories build the same thing with smarter sources. Their endpoint source asks the cluster where the database is, and their credential source asks Vault or a Secret for a login.

The two sources run at different times, and that timing is what keeps rotated passwords working:

1. When you create the connector, it calls the endpoint source once and stores the result in `connector.host` and `connector.port`.
2. It then creates a SQLAlchemy engine, `connector.engine`.
3. Each time the engine opens a database connection, the connector calls the credential source. It passes the driver that login together with the stored host, port and database name.
4. SQLAlchemy keeps open connections in a pool and reuses them. The credential source runs again only when the pool needs another connection.

A password that rotates in Vault therefore reaches the next new connection on its own. The endpoint stays fixed for the connector's lifetime. If the database moves, create a new connector.

## Factories

Each factory takes `database`, which defaults to `"data_science"`, and an optional `endpoint`. Pass an endpoint source there to replace the factory's own lookup.

### `host_connector`

`host_connector(database="data_science", endpoint=None)` runs routine queries from a workstation.

1. It builds one Kubernetes client from the current kubeconfig context.
2. It lists the `ciliumlocalredirectpolicies` objects (`cilium.io/v2`) labeled `app.kubernetes.io/name=postgres-cluster` across the cluster. Exactly one must match. The address comes from its `spec.redirectFrontend.addressMatcher`.
3. For each new connection, it requests a 10-minute token for the ServiceAccount `databases-openbao-auth` in `databases`. It logs in to Vault with that token as the Kubernetes auth role `databases-role`, then reads a new login from `database/creds/ds-app-role`.

Vault is reached at `https://127.0.0.1:8210`, OpenBao's local redirect on the workstation. [Vault address and TLS](#vault-address-and-tls) explains how to change it.

The kubeconfig context needs permission to:

- list `ciliumlocalredirectpolicies.cilium.io` across all namespaces
- create tokens for the ServiceAccount `databases-openbao-auth` in `databases`.

To reach the database another way, such as a port-forward, pass `endpoint`. It replaces step 2. Step 1 still runs, because step 3 uses the client.

```python
connector = pgiscluster.host_connector(endpoint=lambda: ("localhost", 5432))
```

### `host_admin_connector`

`host_admin_connector(database="data_science", endpoint=None)` runs schema changes from a workstation.

1. It builds a Kubernetes client and finds the endpoint the same way as `host_connector`.
2. For each new connection, it reads the username and password from the Secret `postgres-superuser-credentials` in `databases`.

The kubeconfig context needs permission to list the policies and to `get` that Secret.

The superuser credential does not expire and reaches every database. Use this connector for schema changes only.

```python
import pgiscluster

connector = pgiscluster.host_admin_connector()
```

### `cluster_connector`

`cluster_connector(database="data_science", endpoint=None, *, auth_role="databases-role", use_pooler=False)` runs routine queries from a pod, such as a Prefect flow-run Job.

1. It connects to the direct read-write Service, `postgres-cluster-rw.databases.svc.cluster.local:5432`. With `use_pooler=True`, it connects to the PgBouncer Service, `postgres-pooler-rw.databases.svc.cluster.local:5432`.
2. For each new connection, it reads the pod's projected token from `/var/run/secrets/openbao/token`. It logs in to Vault with that token as `auth_role`, then reads a new login from `database/creds/ds-app-role`.

```python
import pgiscluster

connector = pgiscluster.cluster_connector(database="etl")
```

The default role, `databases-role`, accepts the ServiceAccount `databases-openbao-auth` in `databases`. A pod that runs as another ServiceAccount needs its own Vault role. Pass that role as `auth_role`.

```python
connector = pgiscluster.cluster_connector(database="etl", auth_role="etl-role")
```

Pass `use_pooler=True` for transaction pooling. In the Data Science Cluster, also add the label `data-cluster/postgres-client: "true"` to the pod template. Keep the direct Service for session-level features such as `LISTEN` and advisory locks. An `endpoint` takes precedence over `use_pooler`.

```python
connector = pgiscluster.cluster_connector(database="etl", use_pooler=True)
```

The pod needs:

- `BAO_ADDR` or `VAULT_ADDR` set to Vault's address in its environment
- a Vault Kubernetes auth role bound to its ServiceAccount, with a policy that can `read` `database/creds/ds-app-role`
- a projected token for the audience that role checks, mounted at `/var/run/secrets/openbao/token`
- a network policy that allows egress to Vault on port 8200 and to Postgres on port 5432

This pod spec excerpt mounts the token.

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

Each new connection creates a database login with its own lease. Closing a connection leaves its lease in place until the TTL ends. Keep the role's TTL short.

### `cluster_admin_connector`

`cluster_admin_connector(database="data_science", endpoint=None, *, use_pooler=False)` runs schema changes from a pod.

1. It connects to the in-cluster Service the same way as `cluster_connector`.
2. It builds a Kubernetes client from the pod's in-cluster config.
3. For each new connection, it reads the username and password from the Secret `postgres-superuser-credentials` in `databases`.

The pod's ServiceAccount needs `get` on that Secret, through a Role in `databases` limited by `resourceNames`. The credential does not expire and reaches every database, so grant that Role to as few ServiceAccounts as you can.

```python
import pgiscluster

connector = pgiscluster.cluster_admin_connector()
```

## Components

Each factory is a few lines that wire components together. Use the components directly when a factory does not expose the setting you need. Each component is a frozen dataclass. Calling it does its one job, and its fields default to the reference cluster's values.

| Component | Calling it returns | Fields and defaults |
| :--- | :--- | :--- |
| `ServiceEndpoint` | a fixed `(host, port)` | `host=HOST`, `port=5432` |
| `RedirectPolicyEndpoint` | the endpoint in the one matching Cilium local redirect policy | `api_client`, `label="app.kubernetes.io/name=postgres-cluster"`, `group="cilium.io"`, `plural="ciliumlocalredirectpolicies"`, `version="v2"` |
| `ServiceAccountToken` | a new short-lived ServiceAccount token | `api_client`, `name="databases-openbao-auth"`, `namespace="databases"`, `audience="openbao"`, `seconds=600` |
| `ProjectedToken` | the token file projected into a pod | `path="/var/run/secrets/openbao/token"` |
| `VaultCredentials` | a new login from `database/creds/<database_role>` | `token`, `auth_role`, `database_role="ds-app-role"`, `default_url=None` |
| `SecretCredentials` | the decoded username and password in a Secret | `api_client`, `name="postgres-superuser-credentials"`, `namespace="databases"` |

`HOST` and `POOLER_HOST` hold the direct and pooled in-cluster Service names.

Components that call the Kubernetes API take an `ApiClient`. Build one with `kubernetes.config.new_client_from_config()` for the current kubeconfig context. Build one with `incluster_client()` for the pod's in-cluster config.

Every name in this README imports from `pgiscluster` directly.

### Change one setting

Pass the field you want to change and keep the other defaults. This connector reads logins from a different Vault role.

```python
import pgiscluster

credentials = pgiscluster.VaultCredentials(
    pgiscluster.ProjectedToken(), "etl-role", database_role="etl-writer"
)
connector = pgiscluster.DBConnector(
    pgiscluster.ServiceEndpoint(), credentials, database="etl"
)
```

This endpoint source points at the pooler.

```python
import pgiscluster

endpoint = pgiscluster.ServiceEndpoint(pgiscluster.POOLER_HOST)
```

### Write your own endpoint source or credential source

Any zero-argument callable works. An endpoint source returns `(host, port)`. A credential source returns `(username, password)`. Suppose your login lives in environment variables. A plain function can serve it.

```python
import os

import pgiscluster


def env_login() -> tuple[str, str]:
    return (os.environ["PGUSER"], os.environ["PGPASSWORD"])


connector = pgiscluster.DBConnector(pgiscluster.ServiceEndpoint("localhost"), env_login)
```

`pgiscluster.EndpointSource` and `pgiscluster.CredentialSource` are the matching types for annotations.

## Vault address and TLS

`VaultCredentials` takes the first of these that is set and not empty.

1. `BAO_ADDR`
2. `VAULT_ADDR`
3. its `default_url` field. `host_connector` sets it to `https://127.0.0.1:8210`. `cluster_connector` leaves it unset.

Without any of the three, it raises `RuntimeError`.

It verifies the server with the CA file in `BAO_CACERT`, then `VAULT_CACERT`. Without either, it uses the system CAs.

Postgres TLS follows libpq's own `PGSSLMODE` and `PGSSLROOTCERT` variables.

## Troubleshooting

| Error | Cause | Fix |
| :--- | :--- | :--- |
| `RuntimeError: expected exactly one ciliumlocalredirectpolicies matching label ..., found 0` | The kubeconfig context points at another cluster, or the policy is missing. | Switch the context, or pass `endpoint`. |
| `RuntimeError: expected exactly one ciliumlocalredirectpolicies matching label ..., found 2` | Several policies carry the label. | Keep the label on one policy, or build a `RedirectPolicyEndpoint` with another `label`. |
| `kubernetes.client.exceptions.ApiException: (403)` | The kubeconfig context or ServiceAccount lacks a permission. | Grant the access listed under the factory. |
| `RuntimeError: token request for databases-openbao-auth returned no token` | The API server accepted the token request but returned no token. | Check the ServiceAccount and the API server's token settings. |
| `RuntimeError: no service account token at /var/run/secrets/openbao/token. ...` | The projected token volume is not mounted. | Add the volume shown under `cluster_connector`. |
| `RuntimeError: set BAO_ADDR or VAULT_ADDR to the secrets backend's address` | `cluster_connector` has no Vault address. | Set `BAO_ADDR` or `VAULT_ADDR` in the pod's environment. |
| `requests.HTTPError: 403 ...` | Vault rejected the login or the creds read. | Check the auth role's ServiceAccount binding and its policy. |
| `RuntimeError: database/creds/ds-app-role did not return a username and password` | Vault answered without a login. | Check the database role in Vault. |
| `RuntimeError: postgres-superuser-credentials Secret does not hold a username and password` | The Secret lacks a `username` or `password` key. | Check the Secret's keys. |
| `ImportError: geom_col needs geopandas. Install pgiscluster[geo].` | The `geo` extra is missing. | Run `pip install 'pgiscluster[geo]'`. |

## Container image

Each published release pushes `ghcr.io/dragonbishop/pgiscluster:<version>` (`.github/workflows/image.yml`). The image holds the package with the `geo` extra in `/app/.venv`, which is on `PATH`. It runs as UID 1000.

## Development

`uv run pytest` runs the unit tests. Tests marked `integration` need a live cluster through the current kubeconfig context. Pytest deselects them by default. Run them with `uv run pytest -m integration`.

To contribute, open a development branch and then submit a pull request.

## License

See [MIT LICENSE](https://github.com/DragonBishop/pgiscluster/blob/main/LICENSE).

## Links

- [Source](https://github.com/DragonBishop/pgiscluster)
- [Issues](https://github.com/DragonBishop/pgiscluster/issues)
- [Changelog](https://github.com/DragonBishop/pgiscluster/blob/main/CHANGELOG.md)
