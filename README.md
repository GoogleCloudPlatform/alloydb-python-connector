<p align="center">
    <a href="https://cloud.google.com/alloydb/docs/connect-language-connectors#python-pg8000">
        <img src="https://raw.githubusercontent.com/GoogleCloudPlatform/alloydb-python-connector/main/docs/images/alloydb-python-connector.png" alt="alloydb-python-connector image">
    </a>
</p>

# AlloyDB Python Connector

[![CI][ci-badge]][ci-build]
[![pypi][pypi-badge]][pypi-docs]
[![pypi][pypi-downloads]][pypi-docs]
[![python][python-versions]][pypi-docs]

[ci-badge]: https://github.com/GoogleCloudPlatform/alloydb-python-connector/actions/workflows/tests.yaml/badge.svg?event=push
[ci-build]: https://github.com/GoogleCloudPlatform/alloydb-python-connector/actions/workflows/tests.yaml?query=event%3Apush+branch%3Amain
[pypi-badge]: https://img.shields.io/pypi/v/google-cloud-alloydb-connector
[pypi-docs]: https://pypi.org/project/google-cloud-alloydb-connector
[pypi-downloads]: https://img.shields.io/pypi/dm/google-cloud-alloydb-connector
[python-versions]: https://img.shields.io/pypi/pyversions/google-cloud-alloydb-connector

The AlloyDB Python Connector is the recommended way to connect to AlloyDB from
Python applications. It provides:

- **Secure connections** — TLS 1.3 encryption and identity verification,
  independent of the database protocol
- **Post-quantum key exchange** — hybrid ML-KEM key exchange when Python is
  built with OpenSSL 3.5+ (see
  [Post-Quantum Cryptography](#post-quantum-cryptography))
- **IAM-based authorization** — controls who can connect to your AlloyDB
  instances using Google Cloud IAM
- **No certificate management** — no SSL certificates, firewall rules, or IP
  allowlisting required
- **IAM database authentication** — optional support for
  [automatic IAM DB authentication][iam-db-authn]

[iam-db-authn]: https://cloud.google.com/alloydb/docs/manage-iam-authn

**Supported drivers:** [`pg8000`][pg8000] (sync) · [`psycopg`][psycopg] (sync) · [`asyncpg`][asyncpg] (async)

[pg8000]: https://codeberg.org/tlocke/pg8000
[psycopg]: https://www.psycopg.org/
[asyncpg]: https://magicstack.github.io/asyncpg

## Quickstart

### Sync (pg8000 + SQLAlchemy)

**Install:**
```sh
pip install "google-cloud-alloydb-connector[pg8000]" sqlalchemy
```

**Connect:**
```python
import sqlalchemy
from google.cloud.alloydbconnector import Connector

INSTANCE_URI = "projects/MY_PROJECT/locations/MY_REGION/clusters/MY_CLUSTER/instances/MY_INSTANCE"

with Connector() as connector:
    pool = sqlalchemy.create_engine(
        "postgresql+pg8000://",
        creator=lambda: connector.connect(
            INSTANCE_URI,
            "pg8000",
            user="my-user",
            password="my-password",
            db="my-db",
        ),
    )

    with pool.connect() as conn:
        result = conn.execute(sqlalchemy.text("SELECT NOW()")).fetchone()
        print(result)
```

### Sync (psycopg + SQLAlchemy)

**Install:**
```sh
pip install "google-cloud-alloydb-connector[psycopg]" sqlalchemy
```

**Connect:**
```python
import sqlalchemy
from google.cloud.alloydbconnector import Connector

INSTANCE_URI = "projects/MY_PROJECT/locations/MY_REGION/clusters/MY_CLUSTER/instances/MY_INSTANCE"

with Connector() as connector:
    pool = sqlalchemy.create_engine(
        "postgresql+psycopg://",
        creator=lambda: connector.connect(
            INSTANCE_URI,
            "psycopg",
            user="my-user",
            password="my-password",
            db="my-db",
        ),
    )

    with pool.connect() as conn:
        result = conn.execute(sqlalchemy.text("SELECT NOW()")).fetchone()
        print(result)
```

### Async (asyncpg)

**Install:**
```sh
pip install "google-cloud-alloydb-connector[asyncpg]"
```

**Connect:**

```python
import asyncio
import asyncpg
from google.cloud.alloydbconnector import AsyncConnector

INSTANCE_URI = "projects/MY_PROJECT/locations/MY_REGION/clusters/MY_CLUSTER/instances/MY_INSTANCE"

async def main():
    async with AsyncConnector() as connector:
        pool = await asyncpg.create_pool(
            INSTANCE_URI,
            connect=lambda instance_connection_name, **kwargs: connector.connect(
                instance_connection_name,
                "asyncpg",
                user="my-user",
                password="my-password",
                db="my-db",
            ),
        )

        async with pool.acquire() as conn:
            result = await conn.fetchval("SELECT NOW()")
            print(result)

        await pool.close()

asyncio.run(main())
```

### Async (asyncpg + SQLAlchemy)

**Install:**
```sh
pip install "google-cloud-alloydb-connector[asyncpg]" sqlalchemy
```

**Connect:**
```python
import asyncio
import sqlalchemy
from sqlalchemy.ext.asyncio import create_async_engine
from google.cloud.alloydbconnector import AsyncConnector

INSTANCE_URI = "projects/MY_PROJECT/locations/MY_REGION/clusters/MY_CLUSTER/instances/MY_INSTANCE"

async def main():
    async with AsyncConnector() as connector:
        pool = create_async_engine(
            "postgresql+asyncpg://",
            async_creator=lambda: connector.connect(
                INSTANCE_URI,
                "asyncpg",
                user="my-user",
                password="my-password",
                db="my-db",
            ),
        )

        async with pool.connect() as conn:
            result = await conn.execute(sqlalchemy.text("SELECT NOW()"))
            print(result.fetchone())

        await pool.dispose()

asyncio.run(main())
```

## Prerequisites

1. **Enable the AlloyDB API** in your Google Cloud project:
   [console.cloud.google.com/apis/api/alloydb.googleapis.com][alloydb-api]

2. **Grant IAM permissions:** your principal needs the [AlloyDB Client][client-role] role
   (or equivalent) on the instance.

3. **Set up credentials** using [Application Default Credentials (ADC)][adc]:
   ```sh
   gcloud auth application-default login
   ```

[alloydb-api]: https://console.cloud.google.com/apis/api/alloydb.googleapis.com
[client-role]: https://cloud.google.com/alloydb/docs/auth-proxy/overview#how-authorized
[adc]: https://cloud.google.com/docs/authentication#adc

> **Note:** By default the connector uses private IP. Run your code from an
> environment connected to the VPC that hosts your AlloyDB instance, or see
> [Configuring AlloyDB Connectivity][alloydb-connectivity] for other options.

[alloydb-connectivity]: https://cloud.google.com/alloydb/docs/configure-connectivity

## Configuration

### Connector Lifecycle

Create **one connector per application** and reuse it for the lifetime of the
process. Each connector maintains a background refresh cycle that keeps
connection credentials warm, so creating one per request would waste resources
and cause unnecessary latency.

The recommended approach is a context manager — `close()` is called
automatically, even if an exception is raised:

```python
# Sync
with Connector() as connector:
    ...

# Async
async with AsyncConnector() as connector:
    ...
```

For long-lived applications (e.g. a web server) where the connector outlives
any single block, call `close()` explicitly at shutdown:

```python
# Sync
connector = Connector()
...
connector.close()

# Async
connector = AsyncConnector()
...
await connector.close()
```

### IP Address Type

Connect over private IP (default), public IP, or Private Service Connect (PSC):

```python
# At the Connector level (applies to all connections)
connector = Connector(ip_type="PUBLIC")

# Or per connection
connector.connect(INSTANCE_URI, "pg8000", ..., ip_type="PSC")
```

Valid values: `"PRIVATE"` (default), `"PUBLIC"`, `"PSC"`.

### Write Endpoint (DNS)

Pass `dns_allowed_targets` to connect using an AlloyDB write endpoint DNS name
(whose TXT record holds the target instance URI) in addition to an instance
URI. Write endpoint DNS names only resolve from within the [VPC network][vpc]
of the cluster.

`dns_allowed_targets` lists the instances a DNS name may resolve to, so that a
tampered or misconfigured DNS record cannot redirect connections to an
unintended instance. Each target is an instance URI, a cluster URI (allowing
any instance in the cluster), or a project URI (allowing any instance in the
project):

```text
projects/PROJECT/locations/REGION/clusters/CLUSTER/instances/INSTANCE
projects/PROJECT/locations/REGION/clusters/CLUSTER
projects/PROJECT
```

AlloyDB write endpoint TXT records name the project by its **number** (for
example, `projects/123456789/...`), not its ID. Targets are compared exactly, so
they must also use the project number. Find it with
`gcloud projects describe PROJECT_ID --format='value(projectNumber)'`, or check
the record directly with `dig +short TXT <write-endpoint>` from within the VPC.

When the TXT record points to an instance outside the allowed targets,
`connect()` raises `DnsResolutionError`, and the periodic check leaves existing
connections open. Instance URIs passed directly to `connect()` are not
restricted.

```python
from google.cloud.alloydbconnector import Connector

# AsyncConnector takes the same arguments
connector = Connector(
    dns_allowed_targets=[
        "projects/123456789/locations/us-central1/clusters/my-cluster",
    ],
)

# Pass the write endpoint DNS name in place of the instance URI
connector.connect("my-endpoint.global.alloydb-psa.goog", "pg8000", ...)
```

The connector verifies the server certificate of the instance against the DNS
name. A name that the certificate does not carry, such as a DNS alias of your
own, is rejected.

The connector re-checks the TXT record every 30 seconds (configurable with
`failover_period`, in seconds; `0` disables the check), also with
`refresh_strategy="lazy"`. When the record points to a different instance, the
connector closes the connections made through that name so the connection pool
can reconnect to the new primary. A statement that is running on such a
connection fails. So does the next statement on an idle one, unless the pool
tests a connection before it hands it out, as SQLAlchemy does with
[`pool_pre_ping=True`][pre-ping].

[vpc]: https://cloud.google.com/vpc/docs/vpc
[pre-ping]: https://docs.sqlalchemy.org/en/20/core/pooling.html#disconnect-handling-pessimistic

### IAM Database Authentication

Skip the password and authenticate using your IAM identity instead. First,
[enable IAM auth on your instance][configure-iam-authn] and [create an IAM
database user][add-iam-user].

```python
connector.connect(
    INSTANCE_URI,
    "pg8000",  # or "psycopg" (sync) / "asyncpg" (async)
    user="service-account@my-project.iam",  # omit .gserviceaccount.com suffix
    db="my-db",
    enable_iam_auth=True,
)
```

For IAM user accounts, use the full email address as `user`.

> **Note:** By default, the connector down-scopes database credentials to
> `https://www.googleapis.com/auth/alloydb.login` when supported by the
> credential type (such as service account, Compute Engine, impersonated, or
> Workload Identity credentials). User credentials (for example, from
> `gcloud auth application-default login`) cannot be re-scoped and keep their
> original scopes. If you need a narrower token scoped only to `alloydb.login`,
> pass `db_credentials=` explicitly to `Connector` or `AsyncConnector` (for
> example, impersonated service account credentials scoped to
> `https://www.googleapis.com/auth/alloydb.login`).

[configure-iam-authn]: https://cloud.google.com/alloydb/docs/manage-iam-authn#enable
[add-iam-user]: https://cloud.google.com/alloydb/docs/manage-iam-authn#create-user

### Lazy Refresh (Cloud Run, Cloud Functions)

In serverless environments where CPU may be throttled between requests, use
`refresh_strategy="lazy"` to fetch connection info on demand instead of
running a background refresh cycle:

```python
connector = Connector(refresh_strategy="lazy")
```

### Built-in Telemetry

The connector reports metrics about its own operations (dial counts and
latencies, open connections, certificate refreshes, and bytes transferred) to
the `alloydb.googleapis.com/client/connector` system metric prefix. These
metrics help AlloyDB improve performance and identify client connectivity
problems. They are not yet publicly queryable, but will be in the future.

Telemetry is enabled by default. To turn it off — for example in an
environment where outbound metric export is blocked — set
`enable_builtin_telemetry=False`:

```python
connector = Connector(enable_builtin_telemetry=False)
```

The same option is available on `AsyncConnector`. Note that byte counts are
only reported for the synchronous `Connector`; asyncpg provides no hook for
observing bytes on the wire, so `AsyncConnector` reports every other metric
but contributes no byte counts.

Exporting requires the `monitoring.timeSeries.create` permission (granted by
`roles/monitoring.metricWriter`) on the project that owns the instance. When
the permission is missing, or the export fails for any other reason, the
connector keeps working and reports the failure at debug level — see [Debug
Logging](#debug-logging) — rather than failing the connection.

### Debug Logging

```python
import logging

logging.basicConfig(format="%(asctime)s [%(levelname)s]: %(message)s")
logging.getLogger("google.cloud.alloydbconnector").setLevel(logging.DEBUG)
```

### Post-Quantum Cryptography

The connector negotiates the hybrid post-quantum key exchange
`X25519MLKEM768` automatically when Python's `ssl` module is linked against
OpenSSL 3.5 or later, protecting database traffic against "harvest now,
decrypt later" attacks. The connector needs no configuration for this. Check
which OpenSSL your Python uses with:

```sh
python -c "import ssl; print(ssl.OPENSSL_VERSION)"
```

With an older OpenSSL, the connector uses a classical TLS 1.3 key exchange
instead. This applies to all supported drivers.

## Import Paths

This package supports two equivalent import paths:

```python
from google.cloud.alloydbconnector import Connector  # preferred
from google.cloud.alloydb.connector import Connector  # also supported
```

The first is preferred to avoid namespace collisions with the
[google-cloud-alloydb][alloydb-py-lib] package.

[alloydb-py-lib]: https://github.com/googleapis/google-cloud-python/tree/main/packages/google-cloud-alloydb

## Support Policy

### Major Version Lifecycle

This project uses [semantic versioning](https://semver.org/):

- **Active** — receives all new features and security fixes. New major versions are guaranteed active for a minimum of 1 year.
- **Deprecated** — receives security and critical bug fixes only, for 1 year after deprecation.
- **Unsupported** — any major version deprecated for ≥1 year.

### Supported Python Versions

Follows the [Python Version Support Policy][pyver] used by Google Cloud
Libraries for Python. Changes in supported Python versions are treated as
minor changes and listed in the release notes.

[pyver]: https://cloud.google.com/python/docs/supported-python-versions

### Release Cadence

This project targets a minimum monthly release cadence. If no new features or
fixes have been added, a new PATCH version with the latest dependencies is
released.

### Contributing

We welcome outside contributions. Please see our
[Contributing Guide](CONTRIBUTING.md) for details on how best to contribute.
