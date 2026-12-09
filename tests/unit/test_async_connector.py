# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import ssl
from threading import Event
import time
from typing import Any
from typing import Callable
from typing import Union

import asyncpg
from mock import call
from mock import patch
from mocks import WRITE_ENDPOINT
from mocks import FakeAlloyDBClient
from mocks import FakeAsyncConnection
from mocks import FakeConnectionInfo
from mocks import FakeCredentials
from mocks import FakeCredentialsRequiresScopes
from mocks import FakeDnsResolver
from mocks import FakeInstance
from mocks import FakeTLSServer
import pytest

from google.api_core.exceptions import RetryError
from google.api_core.retry.retry_unary_async import AsyncRetry
from google.cloud.alloydbconnector import AsyncConnector
from google.cloud.alloydbconnector import DefaultResolver
from google.cloud.alloydbconnector import DnsResolver
from google.cloud.alloydbconnector import IPTypes
from google.cloud.alloydbconnector.client import AlloyDBClient
from google.cloud.alloydbconnector.connection_info import ConnectionInfo
from google.cloud.alloydbconnector.connection_info import _ServerNameSSLContext
from google.cloud.alloydbconnector.exceptions import ClosedConnectorError
from google.cloud.alloydbconnector.exceptions import DnsResolutionError
from google.cloud.alloydbconnector.exceptions import IPTypeNotFoundError
from google.cloud.alloydbconnector.instance import RefreshAheadCache
from google.cloud.alloydbconnector.telemetry import DIAL_CACHE_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_TCP_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_TLS_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_USER_ERROR
from google.cloud.alloydbconnector.telemetry import TELEMETRY_SHUTDOWN_TIMEOUT_S
from google.cloud.alloydbconnector.telemetry import NullMetricRecorder
from google.cloud.alloydbconnector.telemetry import TelemetryAttributes
from google.oauth2.credentials import Credentials as OAuth2Credentials

ALLOYDB_API_ENDPOINT = "alloydb.googleapis.com"


class _RecordingMetricRecorder(NullMetricRecorder):
    def __init__(self) -> None:
        self.open_calls = 0
        self.closed_calls = 0
        self.dial_statuses: list[str] = []
        self.latencies: list[float] = []

    def record_dial_count(self, attrs: TelemetryAttributes) -> None:
        self.dial_statuses.append(attrs.dial_status)

    def record_dial_latency(self, latency_ms: float) -> None:
        self.latencies.append(latency_ms)

    def record_open_connection(self, attrs: TelemetryAttributes) -> None:
        self.open_calls += 1

    def record_closed_connection(self, attrs: TelemetryAttributes) -> None:
        self.closed_calls += 1


@pytest.mark.asyncio
async def test_AsyncConnector_init(credentials: FakeCredentials) -> None:
    """
    Test to check whether the __init__ method of AsyncConnector
    properly sets default attributes.
    """
    connector = AsyncConnector(credentials)
    assert connector._quota_project is None
    assert connector._alloydb_api_endpoint == ALLOYDB_API_ENDPOINT
    assert connector._client is None
    assert connector._credentials == credentials
    assert connector._db_credentials == credentials
    assert connector._enable_iam_auth is False
    assert connector._closed is False
    assert connector._enable_builtin_telemetry is True
    await connector.close()


@pytest.mark.asyncio
async def test_AsyncConnector_init_db_credentials(credentials: FakeCredentials) -> None:
    """
    Test to check whether the __init__ method of AsyncConnector
    properly sets db_credentials when specified.
    """
    db_credentials = FakeCredentials()
    connector = AsyncConnector(credentials, db_credentials)
    assert connector._db_credentials == db_credentials
    await connector.close()


@pytest.mark.parametrize(
    "credentials",
    [
        FakeCredentialsRequiresScopes(),
        FakeCredentialsRequiresScopes().with_scopes(
            ["https://www.googleapis.com/auth/cloud-platform"]
        ),
    ],
)
async def test_AsyncConnector_init_scopes(
    credentials: FakeCredentialsRequiresScopes,
) -> None:
    """
    Test to check whether the __init__ method of AsyncConnector
    properly sets the credential's scopes.
    """
    connector = AsyncConnector(credentials)
    assert connector._credentials._scopes == [
        "https://www.googleapis.com/auth/cloud-platform"
    ]
    assert connector._db_credentials != credentials
    assert connector._db_credentials != connector._credentials
    assert connector._db_credentials._scopes == [
        "https://www.googleapis.com/auth/alloydb.login"
    ]
    await connector.close()


async def test_AsyncConnector_init_default_credentials_scopes() -> None:
    """
    Test to check whether the __init__ method of AsyncConnector properly sets
    the scopes for default credentials and db_credentials.
    """
    with patch(
        "google.auth.default",
        side_effect=lambda scopes: (
            FakeCredentialsRequiresScopes().with_scopes(scopes),
            "test-project",
        ),
    ) as mock_default:
        connector = AsyncConnector()
        assert mock_default.call_args_list == [
            call(scopes=["https://www.googleapis.com/auth/cloud-platform"]),
            call(scopes=["https://www.googleapis.com/auth/alloydb.login"]),
        ]
        assert connector._credentials._scopes == [
            "https://www.googleapis.com/auth/cloud-platform"
        ]
        assert connector._db_credentials != connector._credentials
        assert connector._db_credentials._scopes == [
            "https://www.googleapis.com/auth/alloydb.login"
        ]
        await connector.close()


@pytest.mark.parametrize(
    "ip_type, expected",
    [
        (
            "private",
            IPTypes.PRIVATE,
        ),
        (
            "PRIVATE",
            IPTypes.PRIVATE,
        ),
        (
            IPTypes.PRIVATE,
            IPTypes.PRIVATE,
        ),
        (
            "public",
            IPTypes.PUBLIC,
        ),
        (
            "PUBLIC",
            IPTypes.PUBLIC,
        ),
        (
            IPTypes.PUBLIC,
            IPTypes.PUBLIC,
        ),
        (
            "psc",
            IPTypes.PSC,
        ),
        (
            "PSC",
            IPTypes.PSC,
        ),
        (
            IPTypes.PSC,
            IPTypes.PSC,
        ),
    ],
)
async def test_AsyncConnector_init_ip_type(
    ip_type: Union[str, IPTypes], expected: IPTypes, credentials: FakeCredentials
) -> None:
    """
    Test to check whether the __init__ method of AsyncConnector
    properly sets ip_type.
    """
    connector = AsyncConnector(credentials=credentials, ip_type=ip_type)
    assert connector._ip_type == expected
    await connector.close()


async def test_AsyncConnector_init_bad_ip_type(credentials: FakeCredentials) -> None:
    """Test that AsyncConnector errors due to bad ip_type str."""
    bad_ip_type = "BAD-IP-TYPE"
    with pytest.raises(ValueError) as exc_info:
        AsyncConnector(ip_type=bad_ip_type, credentials=credentials)
    assert (
        exc_info.value.args[0]
        == f"Incorrect value for ip_type, got '{bad_ip_type}'. Want one of: 'PUBLIC', 'PRIVATE', 'PSC'."
    )


async def test_AsyncConnector_init_alloydb_api_endpoint_with_http_prefix(
    credentials: FakeCredentials,
) -> None:
    """
    Test to check whether the __init__ method of AsyncConnector properly sets
    alloydb_api_endpoint when its URL has an 'http://' prefix.
    """
    connector = AsyncConnector(
        alloydb_api_endpoint="http://alloydb.googleapis.com", credentials=credentials
    )
    assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"
    await connector.close()


async def test_AsyncConnector_init_alloydb_api_endpoint_with_https_prefix(
    credentials: FakeCredentials,
) -> None:
    """
    Test to check whether the __init__ method of AsyncConnector properly sets
    alloydb_api_endpoint when its URL has an 'https://' prefix.
    """
    connector = AsyncConnector(
        alloydb_api_endpoint="https://alloydb.googleapis.com", credentials=credentials
    )
    assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"
    await connector.close()


@pytest.mark.asyncio
async def test_AsyncConnector_context_manager(
    credentials: FakeCredentials,
) -> None:
    """
    Test to check whether the __init__ method of AsyncConnector
    properly sets defaults as context manager.
    """
    async with AsyncConnector(credentials) as connector:
        assert connector._quota_project is None
        assert connector._alloydb_api_endpoint == ALLOYDB_API_ENDPOINT
        assert connector._client is None
        assert connector._credentials == credentials
        assert connector._db_credentials == credentials
        assert connector._enable_iam_auth is False


TEST_INSTANCE_NAME = "/".join(
    [
        "projects",
        "PROJECT",
        "locations",
        "REGION",
        "clusters",
        "CLUSTER_NAME",
        "instances",
        "INSTANCE_NAME",
    ],
)


@pytest.mark.asyncio
async def test_connect_and_close(credentials: FakeCredentials) -> None:
    """
    Test that connector.connect calls asyncpg.connect and cleans up
    """
    with patch("google.cloud.alloydbconnector.asyncpg.connect") as connect:
        # patch db connection creation
        fake_connection = FakeAsyncConnection()
        connect.return_value = fake_connection

        connector = AsyncConnector(credentials)
        connector._client = FakeAlloyDBClient()
        connection = await connector.connect(
            TEST_INSTANCE_NAME,
            "asyncpg",
            user="test-user",
            password="test-password",
            db="test-db",
        )
        await connector.close()

        # check connection is returned
        assert connection is fake_connection


@pytest.mark.asyncio
async def test_connect_records_open_and_closed_connections(
    credentials: FakeCredentials,
) -> None:
    """
    Test that connector.connect records an open connection and registers a
    termination listener that records the connection as closed.
    """
    with patch("google.cloud.alloydbconnector.asyncpg.connect") as connect:
        fake_connection = FakeAsyncConnection()
        connect.return_value = fake_connection

        connector = AsyncConnector(credentials)
        connector._client = FakeAlloyDBClient()
        mr = _RecordingMetricRecorder()
        connector._metric_recorders[TEST_INSTANCE_NAME] = mr

        await connector.connect(
            TEST_INSTANCE_NAME,
            "asyncpg",
            user="test-user",
            password="test-password",
            db="test-db",
        )
        assert mr.open_calls == 1
        assert mr.closed_calls == 0

        # closing the connection fires the termination listener exactly once
        await fake_connection.close()
        assert mr.closed_calls == 1
        await fake_connection.close()
        assert mr.closed_calls == 1

        await connector.close()


@pytest.mark.parametrize(
    "error,expected_status",
    [
        # The server answered and rejected the connection: a caller mistake,
        # not a network failure.
        (asyncpg.InvalidPasswordError("bad password"), DIAL_USER_ERROR),
        (asyncpg.InvalidCatalogNameError("no such database"), DIAL_USER_ERROR),
        (ssl.SSLError("handshake failed"), DIAL_TLS_ERROR),
        (OSError("connection refused"), DIAL_TCP_ERROR),
        (TimeoutError("timed out"), DIAL_TCP_ERROR),
    ],
)
@pytest.mark.asyncio
async def test_connect_classifies_driver_errors(
    credentials: FakeCredentials, error: Exception, expected_status: str
) -> None:
    """tcp_error must not become a catch-all: the same failure is reported as
    user_error by the synchronous Connector."""
    async with AsyncConnector(credentials) as connector:
        connector._client = FakeAlloyDBClient()
        mr = _RecordingMetricRecorder()
        connector._metric_recorders[TEST_INSTANCE_NAME] = mr

        with patch("google.cloud.alloydbconnector.asyncpg.connect", side_effect=error):
            with pytest.raises(type(error)):
                await connector.connect(
                    TEST_INSTANCE_NAME,
                    "asyncpg",
                    user="test-user",
                    password="test-password",
                    db="test-db",
                )
    assert mr.dial_statuses == [expected_status]
    assert mr.open_calls == 0


@pytest.mark.asyncio
async def test_connect_records_cache_error_for_bad_ssl_context(
    credentials: FakeCredentials,
) -> None:
    """A context that cannot be built is a problem with the cached connection
    info, not with the connection. The synchronous Connector agrees."""
    async with AsyncConnector(credentials) as connector:
        connector._client = FakeAlloyDBClient()
        mr = _RecordingMetricRecorder()
        connector._metric_recorders[TEST_INSTANCE_NAME] = mr

        with patch.object(
            ConnectionInfo,
            "create_ssl_context",
            side_effect=Exception("malformed certificate"),
        ):
            with pytest.raises(Exception, match="malformed certificate"):
                await connector.connect(
                    TEST_INSTANCE_NAME,
                    "asyncpg",
                    user="test-user",
                    password="test-password",
                    db="test-db",
                )
    assert mr.dial_statuses == [DIAL_CACHE_ERROR]


@pytest.mark.asyncio
async def test_close_survives_hanging_telemetry_shutdown(
    credentials: FakeCredentials,
) -> None:
    """Neither the Cloud Monitoring exporter nor its write RPC guarantees it
    returns within the shutdown budget, so close() bounds the wait itself."""

    release = Event()

    class HangingProvider:
        def shutdown(self, timeout_millis: float = 2_000) -> None:
            release.wait(30)

    connector = AsyncConnector(credentials)
    connector._telemetry_providers["p"] = HangingProvider()  # type: ignore[assignment]
    start = time.monotonic()
    try:
        # Shorten the real budget so the test spends no longer proving the
        # wait is bounded.
        with patch(
            "google.cloud.alloydbconnector.telemetry.TELEMETRY_SHUTDOWN_TIMEOUT_S",
            0.2,
        ):
            await connector.close()
        elapsed = time.monotonic() - start

        assert elapsed < TELEMETRY_SHUTDOWN_TIMEOUT_S
        assert connector._closed is True
    finally:
        # Let the abandoned executor thread finish so it does not hold up the
        # event loop's shutdown.
        release.set()


@pytest.mark.asyncio
async def test_connect_iam_authn(credentials: FakeCredentials) -> None:
    """
    Test that connector.connect, with IAM authentication, refreshes credentials.
    """
    async with AsyncConnector(credentials, enable_iam_auth=True) as connector:
        connector._client = FakeAlloyDBClient()

        async def custom_connect(*_: Any, **kwargs: Any) -> FakeAsyncConnection:
            passwd = kwargs.pop("password")
            await passwd()
            return FakeAsyncConnection()

        # patch db connection creation
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", side_effect=custom_connect
        ):
            await connector.connect(
                TEST_INSTANCE_NAME,
                "asyncpg",
                user="test-user",
                password="test-password",
                db="test-db",
            )
        # check DB authentication refreshed the credentials
        assert connector._credentials.token
        assert connector._db_credentials.token


@pytest.mark.asyncio
async def test_connect_db_credentials_iam_authn(credentials: FakeCredentials) -> None:
    """
    Test that connector.connect, with IAM authentication, refreshes only the DB
    credentials when specified.
    """
    db_credentials = FakeCredentials()
    async with AsyncConnector(
        credentials, db_credentials, enable_iam_auth=True
    ) as connector:
        connector._client = FakeAlloyDBClient()

        async def custom_connect(*_: Any, **kwargs: Any) -> FakeAsyncConnection:
            passwd = kwargs.pop("password")
            await passwd()
            return FakeAsyncConnection()

        # patch db connection creation
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", side_effect=custom_connect
        ):
            await connector.connect(
                TEST_INSTANCE_NAME,
                "asyncpg",
                user="test-user",
                password="test-password",
                db="test-db",
            )
        # check DB authentication refreshed only the DB credential's token
        assert not connector._credentials.token
        assert connector._db_credentials.token


@pytest.mark.asyncio
async def test_force_refresh(credentials: FakeCredentials) -> None:
    """
    Test that any failed connection results in a force refresh.
    """
    with patch(
        "google.cloud.alloydbconnector.asyncpg.connect",
        side_effect=Exception("connection failed"),
    ):
        connector = AsyncConnector(credentials)
        connector._client = FakeAlloyDBClient()

        # Prepare cached connection info to avoid the need for two calls
        fake = FakeConnectionInfo()
        connector._cache[TEST_INSTANCE_NAME] = fake

        with pytest.raises(Exception) as exc_info:
            await connector.connect(
                TEST_INSTANCE_NAME,
                "asyncpg",
                user="test-user",
                password="test-password",
                db="test-db",
            )

        # assert custom error message for unsupported driver is present
        assert exc_info.value.args[0] == "connection failed"
        assert fake._force_refresh_called is True

        await connector.close()


@pytest.mark.asyncio
async def test_close_stops_instance(credentials: FakeCredentials) -> None:
    """
    Test that any connected instances are closed when the connector is
    closed.
    """
    connector = AsyncConnector(credentials)
    connector._client = FakeAlloyDBClient()
    # Simulate connection
    fake = FakeConnectionInfo()
    connector._cache[TEST_INSTANCE_NAME] = fake

    await connector.close()

    assert fake._close_called is True


@pytest.mark.asyncio
async def test_context_manager_connect_and_close(
    credentials: FakeCredentials,
) -> None:
    """
    Test that connector.connect calls asyncpg.connect and cleans up using the
    async context manager
    """
    with patch("google.cloud.alloydbconnector.asyncpg.connect") as connect:
        fake_client = FakeAlloyDBClient()
        async with AsyncConnector(credentials) as connector:
            connector._client = fake_client

            # patch db connection creation
            fake_connection = FakeAsyncConnection()
            connect.return_value = fake_connection

            connection = await connector.connect(
                TEST_INSTANCE_NAME,
                "asyncpg",
                user="test-user",
                password="test-password",
                db="test-db",
            )

            # check connection is returned
            assert connection is fake_connection


@pytest.mark.asyncio
async def test_connect_unsupported_driver(
    credentials: FakeCredentials,
) -> None:
    """
    Test that connector.connect errors with unsupported database driver.
    """
    client = FakeAlloyDBClient()
    async with AsyncConnector(credentials) as connector:
        connector._client = client
        # try to connect using unsupported driver, should raise ValueError
        with pytest.raises(ValueError) as exc_info:
            await connector.connect(TEST_INSTANCE_NAME, "bad_driver")
        # assert custom error message for unsupported driver is present
        assert (
            exc_info.value.args[0]
            == "Driver 'bad_driver' is not a supported database driver."
        )


def test_synchronous_init(credentials: FakeCredentials) -> None:
    """
    Test that AsyncConnector can be successfully initialized without an
    event loop running.
    """
    connector = AsyncConnector(credentials)
    assert connector._keys is None


async def test_async_connect_bad_ip_type(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """Test that AyncConnector.connect errors due to bad ip_type str."""
    async with AsyncConnector(credentials=credentials) as connector:
        connector._client = fake_client
        bad_ip_type = "BAD-IP-TYPE"
        with pytest.raises(ValueError) as exc_info:
            await connector.connect(
                "projects/test-project/locations/test-region/clusters/test-cluster/instances/test-instance",
                "asyncpg",
                user="test-user",
                password="test-password",
                db="test-db",
                ip_type=bad_ip_type,
            )
        assert (
            exc_info.value.args[0]
            == f"Incorrect value for ip_type, got '{bad_ip_type}'. Want one of: 'PUBLIC', 'PRIVATE', 'PSC'."
        )


async def test_Connector_remove_cached_bad_instance(
    credentials: FakeCredentials,
) -> None:
    """When a Connector attempts to retrieve connection info for a
    non-existent instance, it should delete the instance from
    the cache and ensure no background refresh happens (which would be
    wasted cycles).
    """
    instance_uri = "projects/test-project/locations/test-region/clusters/test-cluster/instances/bad-test-instance"
    async with AsyncConnector(credentials=credentials) as connector:
        # The timeout of AlloyDB API methods is set to 60s by default.
        # We override it to 1s to shorten the duration of the test.
        connector._client = AlloyDBClient(
            "alloydb.googleapis.com", "test-project", credentials, driver="asyncpg"
        )
        transport = connector._client._client.transport
        transport._wrapped_methods[transport.get_connection_info]._retry = AsyncRetry(
            timeout=1
        )
        transport._wrapped_methods[
            transport.generate_client_certificate
        ]._retry = AsyncRetry(timeout=1)

        with pytest.raises(RetryError):
            await connector.connect(instance_uri, "asyncpg")
        assert instance_uri not in connector._cache


async def test_Connector_remove_cached_no_ip_type(credentials: FakeCredentials) -> None:
    """When a Connector attempts to connect and preferred IP type is not present,
    it should delete the instance from the cache and ensure no background refresh
    happens (which would be wasted cycles).
    """
    instance_uri = "projects/test-project/locations/test-region/clusters/test-cluster/instances/test-instance"
    # set instance to only have Public IP
    fake_client = FakeAlloyDBClient()
    fake_client.instance.ip_addrs = {"PUBLIC": "127.0.0.1"}
    async with AsyncConnector(credentials=credentials) as connector:
        connector._client = fake_client
        # populate cache
        cache = RefreshAheadCache(instance_uri, fake_client, connector._keys)
        connector._cache[instance_uri] = cache
        # test instance does not have Private IP, thus should invalidate cache
        with pytest.raises(IPTypeNotFoundError):
            await connector.connect(instance_uri, "asyncpg", ip_type="private")
        # check that cache has been removed from dict
        assert instance_uri not in connector._cache


async def test_close_sets_connector_as_closed(credentials: FakeCredentials) -> None:
    """
    Test that when connector is closed, it marked as closed.
    """
    async with AsyncConnector(credentials=credentials) as connector:
        assert connector._closed is False
    assert connector._closed is True


async def test_connect_when_closed(credentials: FakeCredentials) -> None:
    """
    Test that connector.connect errors when the connection is closed.
    """
    connector = AsyncConnector(credentials=credentials)
    await connector.close()
    with pytest.raises(ClosedConnectorError) as exc_info:
        await connector.connect("", "")
    assert (
        exc_info.value.args[0]
        == "Connection attempt failed because the connector has already been closed."
    )


def test_async_default_universe_domain() -> None:
    """Test that default universe domain and constructed service endpoint are
    formatted correctly.
    """
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    connector = AsyncConnector(credentials=credentials)
    # test universe domain was not configured
    assert connector._universe_domain is None
    # test property and service endpoint construction
    assert connector.universe_domain == "googleapis.com"
    assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"


def test_async_configured_universe_domain_matches_GDU() -> None:
    """Test that configured universe domain succeeds with matched GDU credentials."""
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    universe_domain = "googleapis.com"
    connector = AsyncConnector(credentials=credentials, universe_domain=universe_domain)
    assert connector._universe_domain == universe_domain
    assert connector.universe_domain == universe_domain
    assert connector._alloydb_api_endpoint == f"alloydb.{universe_domain}"


def test_async_configured_universe_domain_matches_credentials() -> None:
    """Test that configured universe domain succeeds with matching universe
    domain credentials.
    """
    universe_domain = "test-universe.test"
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    credentials._universe_domain = universe_domain
    connector = AsyncConnector(credentials=credentials, universe_domain=universe_domain)
    assert connector._universe_domain == universe_domain
    assert connector.universe_domain == universe_domain
    assert connector._alloydb_api_endpoint == f"alloydb.{universe_domain}"


def test_async_configured_universe_domain_mismatched_credentials() -> None:
    """Test that configured universe domain errors with mismatched universe
    domain credentials.
    """
    universe_domain = "test-universe.test"
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    with pytest.raises(ValueError) as exc_info:
        AsyncConnector(credentials=credentials, universe_domain=universe_domain)
    err_msg = (
        f"The configured universe domain ({universe_domain}) does "
        "not match the universe domain found in the credentials "
        f"({credentials.universe_domain}). If you haven't "
        "configured the universe domain explicitly, `googleapis.com` "
        "is the default."
    )
    assert exc_info.value.args[0] == err_msg


@pytest.mark.parametrize("enable_iam_auth", [False, True])
def test_async_default_universe_domain_mismatched_db_credentials(
    enable_iam_auth: bool,
) -> None:
    """Test that mismatched explicit db_credentials raises ValueError on a
    default universe AsyncConnector, regardless of enable_iam_auth.
    """
    admin_creds = OAuth2Credentials(token="gdu-token", universe_domain="googleapis.com")
    tpc_creds = OAuth2Credentials(token="tpc-token", universe_domain="apis-tpclp.goog")
    with pytest.raises(ValueError) as exc_info:
        AsyncConnector(
            credentials=admin_creds,
            db_credentials=tpc_creds,
            enable_iam_auth=enable_iam_auth,
            refresh_strategy="lazy",
        )
    assert exc_info.value.args[0] == (
        "The configured universe domain (googleapis.com) does "
        "not match the universe domain found in the db_credentials "
        "(apis-tpclp.goog). If you haven't "
        "configured the universe domain explicitly, `googleapis.com` "
        "is the default."
    )


def test_async_configured_universe_domain_mismatched_db_credentials() -> None:
    """Test that GDU db_credentials raises ValueError on a TPC AsyncConnector."""
    universe_domain = "apis-tpclp.goog"
    admin_creds = FakeCredentials()
    admin_creds._universe_domain = universe_domain
    db_creds = FakeCredentials()  # defaults to googleapis.com
    with pytest.raises(ValueError) as exc_info:
        AsyncConnector(
            credentials=admin_creds,
            db_credentials=db_creds,
            universe_domain=universe_domain,
            enable_iam_auth=True,
        )
    assert exc_info.value.args[0] == (
        f"The configured universe domain ({universe_domain}) does "
        "not match the universe domain found in the db_credentials "
        "(googleapis.com). If you haven't "
        "configured the universe domain explicitly, `googleapis.com` "
        "is the default."
    )


def test_async_adc_with_mismatched_db_credentials() -> None:
    """Test that mismatched explicit db_credentials raises ValueError when
    primary credentials come from ADC.
    """
    tpc_db_creds = FakeCredentials()
    tpc_db_creds._universe_domain = "apis-tpclp.goog"
    with patch(
        "google.auth.default",
        return_value=(FakeCredentials(), "test-project"),
    ):
        with pytest.raises(ValueError, match="universe domain"):
            AsyncConnector(db_credentials=tpc_db_creds, enable_iam_auth=True)


def test_async_configured_universe_domain_matching_db_credentials() -> None:
    """Test that matching TPC credentials and db_credentials succeed."""
    universe_domain = "apis-tpclp.goog"
    admin_creds = FakeCredentials()
    admin_creds._universe_domain = universe_domain
    db_creds = FakeCredentials()
    db_creds._universe_domain = universe_domain
    connector = AsyncConnector(
        credentials=admin_creds,
        db_credentials=db_creds,
        universe_domain=universe_domain,
        enable_iam_auth=True,
    )
    assert connector.universe_domain == universe_domain
    assert connector._db_credentials is db_creds


@pytest.mark.parametrize(
    "env_ud, opt_ud, api_endpoint, want_ud, want_endpoint",
    [
        (
            "env-universe.cloud",
            None,
            "alloydb.googleapis.com",
            "env-universe.cloud",
            "alloydb.env-universe.cloud",
        ),
        (
            "env-universe.cloud",
            "option-universe.cloud",
            "alloydb.googleapis.com",
            "option-universe.cloud",
            "alloydb.option-universe.cloud",
        ),
        (
            "sovereign-cloud.de",
            "googleapis.com",
            "alloydb.googleapis.com",
            "googleapis.com",
            "alloydb.googleapis.com",
        ),
        (
            "env-universe.cloud",
            None,
            "https://custom.alloydb.endpoint",
            "env-universe.cloud",
            "custom.alloydb.endpoint",
        ),
        (
            "",
            None,
            "alloydb.googleapis.com",
            "googleapis.com",
            "alloydb.googleapis.com",
        ),
    ],
)
def test_async_universe_domain_resolution_precedence(
    env_ud: str,
    opt_ud: Union[str, None],
    api_endpoint: str,
    want_ud: str,
    want_endpoint: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test universe domain precedence: explicit option -> env var -> default."""
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", env_ud)
    creds = FakeCredentials()
    creds._universe_domain = want_ud
    db_creds = FakeCredentials()
    db_creds._universe_domain = want_ud
    connector = AsyncConnector(
        credentials=creds,
        db_credentials=db_creds,
        universe_domain=opt_ud,
        alloydb_api_endpoint=api_endpoint,
    )
    assert connector.universe_domain == want_ud
    assert connector._alloydb_api_endpoint == want_endpoint


def test_async_universe_domain_env_var_mismatched_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that GOOGLE_CLOUD_UNIVERSE_DOMAIN rejects mismatched credentials."""
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", "env-universe.cloud")
    gdu_creds = FakeCredentials()
    with pytest.raises(ValueError, match="universe domain"):
        AsyncConnector(credentials=gdu_creds)


def test_async_universe_domain_env_var_mismatched_db_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that GOOGLE_CLOUD_UNIVERSE_DOMAIN rejects mismatched db_credentials."""
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", "env-universe.cloud")
    env_creds = FakeCredentials()
    env_creds._universe_domain = "env-universe.cloud"
    gdu_db_creds = FakeCredentials()
    with pytest.raises(ValueError, match="db_credentials"):
        AsyncConnector(credentials=env_creds, db_credentials=gdu_db_creds)


@pytest.mark.parametrize("env_ud", ["sovereign-cloud.de", ""])
async def test_async_connect_passes_universe_domain_to_client(
    env_ud: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that lazy AlloyDBClient init receives the connector's resolved
    universe_domain and overrides GOOGLE_CLOUD_UNIVERSE_DOMAIN.
    """
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", env_ud)
    creds = FakeCredentials()
    async with AsyncConnector(
        credentials=creds,
        universe_domain="googleapis.com",
        refresh_strategy="lazy",
    ) as connector:
        with patch(
            "google.cloud.alloydbconnector.lazy.LazyRefreshCache.connect_info",
            side_effect=RuntimeError("stop after client init"),
        ):
            with pytest.raises(RuntimeError, match="stop after client init"):
                await connector.connect(TEST_INSTANCE_NAME, "asyncpg")
        assert connector._client is not None
        assert connector._client._client.universe_domain == "googleapis.com"


OTHER_INSTANCE_NAME = "/".join(
    [
        "projects",
        "PROJECT",
        "locations",
        "OTHER_REGION",
        "clusters",
        "OTHER_CLUSTER_NAME",
        "instances",
        "OTHER_INSTANCE_NAME",
    ],
)
# Allows the projects of TEST_INSTANCE_NAME and OTHER_INSTANCE_NAME.
TEST_ALLOWED_TARGETS = ("projects/PROJECT",)


class FakeAsyncpgConnection(FakeAsyncConnection):
    """Stands in for an asyncpg connection."""

    def __init__(self) -> None:
        super().__init__()
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        super().terminate()

    def is_closed(self) -> bool:
        return self.terminated


def _dns_connector(credentials: FakeCredentials, **kwargs: Any) -> AsyncConnector:
    """An AsyncConnector whose DNS resolver finds a TXT record holding
    TEST_INSTANCE_NAME for any DNS name."""
    kwargs.setdefault("enable_builtin_telemetry", False)
    kwargs.setdefault("dns_allowed_targets", TEST_ALLOWED_TARGETS)
    connector = AsyncConnector(credentials, resolver=FakeDnsResolver, **kwargs)
    connector._client = FakeAlloyDBClient()
    connector._resolver.records = [TEST_INSTANCE_NAME]
    return connector


def _capturing_connect(calls: list) -> Callable[..., Any]:
    """Stands in for the asyncpg connect helper. Records the IP address, SSL
    context and connection of each call."""

    async def connect(
        ip_address: str, ctx: ssl.SSLContext, **kwargs: Any
    ) -> FakeAsyncpgConnection:
        conn = FakeAsyncpgConnection()
        calls.append((ip_address, ctx, conn))
        return conn

    return connect


async def _eventually(predicate: Callable[[], bool], timeout: float = 5) -> bool:
    """Reports whether predicate becomes true within the timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.001)
    return True


async def test_connect_with_dns_name(credentials: FakeCredentials) -> None:
    """With dns_allowed_targets, connect accepts a DNS name (e.g. a write
    endpoint), connects to the instance its TXT record holds, and has the
    server certificate verified against the DNS name."""
    calls: list = []
    async with _dns_connector(credentials) as connector:
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
        ):
            # equivalent spellings of the DNS name (trailing dot, uppercase)
            for name in [
                WRITE_ENDPOINT,
                WRITE_ENDPOINT + ".",
                "MY-ENDPOINT.Global.AlloyDB-PSA.goog",
            ]:
                await connector.connect(name, "asyncpg", user="u", password="p", db="d")
        # all share one connection info cache, keyed by the instance
        assert list(connector._cache) == [TEST_INSTANCE_NAME]

    assert [ip_address for ip_address, _, _ in calls] == ["127.0.0.1"] * 3
    contexts = [ctx for _, ctx, _ in calls]
    assert isinstance(contexts[0], _ServerNameSSLContext)
    assert contexts[0].server_name == WRITE_ENDPOINT
    # the context is built once for the DNS name
    assert contexts[1] is contexts[0]
    assert contexts[2] is contexts[0]


async def test_connect_with_dns_resolver_accepts_instance_uri(
    credentials: FakeCredentials,
) -> None:
    """An AsyncConnector with dns_allowed_targets still accepts an instance
    URI, without a DNS lookup, and has the server certificate verified against
    the IP address of the instance."""
    calls: list = []
    async with _dns_connector(credentials) as connector:
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
        ):
            await connector.connect(
                TEST_INSTANCE_NAME, "asyncpg", user="u", password="p", db="d"
            )
        assert connector._resolver.lookups == []
        # only connections made through a DNS name are watched
        assert connector._dns_watcher._conns == {}
    ((_, ctx, _),) = calls
    assert type(ctx) is ssl.SSLContext


async def test_asyncpg_verifies_server_certificate_against_dns_name(
    credentials: FakeCredentials,
    fake_instance: FakeInstance,
    tls_server: FakeTLSServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """asyncpg connects to the IP address of the instance, and leaves the TLS
    server name to the event loop, which uses that IP address. When connecting
    through a DNS name, the certificate must still be verified against the
    DNS name."""
    monkeypatch.setattr(
        "google.cloud.alloydbconnector.asyncpg.SERVER_PROXY_PORT", tls_server.port
    )
    async with AsyncConnector(
        credentials,
        resolver=FakeDnsResolver,
        dns_allowed_targets=[f"projects/{fake_instance.project}"],
    ) as connector:
        connector._client = FakeAlloyDBClient(fake_instance)
        connector._resolver.records = [fake_instance.uri()]

        # The fake server closes the connection once the TLS handshake is
        # done, so the handshake succeeds and the connection attempt fails.
        with pytest.raises(Exception) as exc_info:
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d", timeout=5
            )
        assert not isinstance(exc_info.value, ssl.SSLCertVerificationError)
        assert tls_server.server_names == [WRITE_ENDPOINT]
        assert tls_server.handshakes == 1

        # The server certificate is valid for 127.0.0.1, but does not carry
        # this DNS name.
        with pytest.raises(ssl.SSLCertVerificationError):
            await connector.connect(
                "other-endpoint.global.alloydb-psa.goog",
                "asyncpg",
                user="u",
                password="p",
                db="d",
                timeout=5,
            )
        assert tls_server.handshakes == 1


async def test_connect_with_dns_name_requires_dns_resolver(
    credentials: FakeCredentials,
) -> None:
    """Without dns_allowed_targets, a DNS name is rejected like any other
    malformed instance URI."""
    async with AsyncConnector(credentials) as connector:
        connector._client = FakeAlloyDBClient()
        with pytest.raises(ValueError, match="Arg `instance_uri` must have format"):
            await connector.connect(WRITE_ENDPOINT, "asyncpg")


async def test_connect_with_dns_name_lookup_failure(
    credentials: FakeCredentials,
) -> None:
    async with _dns_connector(credentials) as connector:
        connector._resolver.error = OSError("dns down")
        with pytest.raises(DnsResolutionError, match="dns down"):
            await connector.connect(WRITE_ENDPOINT, "asyncpg")
        assert connector._cache == {}


async def test_dns_name_change_terminates_connections(
    credentials: FakeCredentials,
) -> None:
    """When the TXT record of a DNS name points to a different instance, e.g.
    after a switchover, the connections made through the name to the old
    instance are closed, so that connection pools reconnect to the new
    instance."""
    calls: list = []
    async with _dns_connector(credentials, failover_period=0.01) as connector:
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
        ):
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
            )
            # Removing the connection info cache (e.g. after a refresh error)
            # must not detach earlier connections from the DNS name.
            await connector._remove_cached(TEST_INSTANCE_NAME)
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
            )

            connector._resolver.records = [OTHER_INSTANCE_NAME]
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
            )
        (_, _, old_conn), (_, _, old_conn_2), (_, _, new_conn) = calls
        assert await _eventually(lambda: old_conn.terminated)
        assert await _eventually(lambda: old_conn_2.terminated)
        assert not new_conn.terminated


async def test_dns_name_is_not_looked_up_once_its_connections_are_closed(
    credentials: FakeCredentials,
) -> None:
    """A connection that the application has closed needs no more watching.
    With none left, the DNS name is not looked up any more."""
    calls: list = []
    async with _dns_connector(credentials, failover_period=0.01) as connector:
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
        ):
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
            )
        watcher = connector._dns_watcher
        assert WRITE_ENDPOINT in watcher._conns

        ((_, _, conn),) = calls
        conn.terminate()

        assert await _eventually(lambda: watcher._conns == {})
        lookups = len(connector._resolver.lookups)
        await asyncio.sleep(0.05)
        assert len(connector._resolver.lookups) == lookups


async def test_failover_period_of_zero_disables_dns_name_checks(
    credentials: FakeCredentials,
) -> None:
    calls: list = []
    async with _dns_connector(credentials, failover_period=0) as connector:
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
        ):
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
            )
        assert connector._dns_watcher._conns == {}
        assert connector._dns_watcher._task is None


@pytest.mark.parametrize("failover_period", [-1, float("nan")])
async def test_AsyncConnector_init_invalid_failover_period(
    credentials: FakeCredentials, failover_period: float
) -> None:
    with pytest.raises(ValueError) as exc_info:
        AsyncConnector(credentials, failover_period=failover_period)
    assert exc_info.value.args[0] == (
        "Arg `failover_period` must be a non-negative number of seconds, "
        f"got {failover_period}."
    )


async def test_AsyncConnector_init_rejects_resolver_instance(
    credentials: FakeCredentials,
) -> None:
    """The resolver is given as a class. An instance, which is an easy
    mistake to make, is rejected with an explanation."""
    with pytest.raises(TypeError, match="must be a resolver class"):
        AsyncConnector(credentials, resolver=DnsResolver())  # type: ignore[arg-type]


async def test_dns_allowed_targets_selects_resolver(
    credentials: FakeCredentials,
) -> None:
    """Without dns_allowed_targets, AsyncConnector uses DefaultResolver. With
    dns_allowed_targets, it selects DnsResolver automatically and also accepts
    an explicit resolver=DnsResolver."""
    async with AsyncConnector(credentials) as default_conn:
        assert isinstance(default_conn._resolver, DefaultResolver)

    async with AsyncConnector(credentials, resolver=DefaultResolver) as explicit:
        assert isinstance(explicit._resolver, DefaultResolver)

    for kwargs in [
        {"dns_allowed_targets": TEST_ALLOWED_TARGETS},
        {"dns_allowed_targets": iter(TEST_ALLOWED_TARGETS)},
        {"resolver": DnsResolver, "dns_allowed_targets": TEST_ALLOWED_TARGETS},
    ]:
        async with AsyncConnector(credentials, **kwargs) as dns_conn:
            assert isinstance(dns_conn._resolver, DnsResolver)
            assert dns_conn._resolver._allowlist.allows(TEST_INSTANCE_NAME)
            assert not dns_conn._resolver._allowlist.allows(
                "projects/other-project/locations/r/clusters/c/instances/i"
            )


@pytest.mark.parametrize(
    "kwargs, exc_type, match",
    [
        (
            {"resolver": DnsResolver},
            ValueError,
            "requires at least one target in `dns_allowed_targets`",
        ),
        (
            {"dns_allowed_targets": []},
            ValueError,
            "requires at least one target in `dns_allowed_targets`",
        ),
        (
            {"dns_allowed_targets": iter([])},
            ValueError,
            "requires at least one target in `dns_allowed_targets`",
        ),
        (
            {"resolver": DnsResolver, "dns_allowed_targets": []},
            ValueError,
            "requires at least one target in `dns_allowed_targets`",
        ),
        (
            {
                "resolver": DefaultResolver,
                "dns_allowed_targets": TEST_ALLOWED_TARGETS,
            },
            ValueError,
            "can only be used with `DnsResolver`",
        ),
        (
            {"dns_allowed_targets": ["projects/PROJECT", "my-project"]},
            ValueError,
            "Invalid allowed target",
        ),
        (
            {"dns_allowed_targets": ""},
            TypeError,
            "Allowed targets must be an iterable of target URI strings",
        ),
        (
            {"dns_allowed_targets": "projects/PROJECT"},
            TypeError,
            "Allowed targets must be an iterable of target URI strings",
        ),
        (
            {"dns_allowed_targets": [123]},
            TypeError,
            "Each allowed target must be a str",
        ),
        (
            {"dns_allowed_targets": 123},
            TypeError,
            "not iterable",
        ),
    ],
)
async def test_AsyncConnector_init_invalid_dns_allowed_targets(
    credentials: FakeCredentials,
    kwargs: dict[str, Any],
    exc_type: type[Exception],
    match: str,
) -> None:
    with pytest.raises(exc_type, match=match):
        AsyncConnector(credentials, **kwargs)


async def test_connect_with_dns_name_to_disallowed_target_errors(
    credentials: FakeCredentials,
) -> None:
    """When a DNS name's TXT record points to an instance outside the allowed
    targets, connect fails, the watcher keeps connections to the allowed
    instance open, and direct instance URIs remain unrestricted."""
    calls: list = []
    allowed_cluster = "projects/PROJECT/locations/REGION/clusters/CLUSTER_NAME"
    async with _dns_connector(
        credentials,
        failover_period=0.005,
        dns_allowed_targets=[allowed_cluster],
    ) as connector:
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
        ):
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
            )
            connector._resolver.records = [OTHER_INSTANCE_NAME]
            with pytest.raises(
                DnsResolutionError, match="which is not an allowed target"
            ):
                await connector.connect(
                    WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
                )
            assert OTHER_INSTANCE_NAME not in connector._cache
            lookups_before = len(connector._resolver.lookups)
            assert await _eventually(
                lambda: len(connector._resolver.lookups) >= lookups_before + 3
            )
            ((_, _, conn),) = calls
            assert not conn.terminated
            # Direct instance URIs are not restricted by dns_allowed_targets.
            await connector.connect(
                OTHER_INSTANCE_NAME, "asyncpg", user="u", password="p", db="d"
            )
    assert len(calls) == 2


async def test_close_stops_dns_name_checks_and_keeps_connections_open(
    credentials: FakeCredentials,
) -> None:
    calls: list = []
    connector = _dns_connector(credentials, failover_period=0.01)
    with patch(
        "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
    ):
        await connector.connect(
            WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
        )
    task = connector._dns_watcher._task
    assert task is not None and not task.done()

    await connector.close()

    assert task.done()
    ((_, _, conn),) = calls
    assert not conn.terminated


async def test_connect_fails_when_connector_is_closed_during_dns_lookup(
    credentials: FakeCredentials,
) -> None:
    """A connect that is waiting for a DNS lookup while the connector is
    closed fails when the lookup returns. It must not go on to create a
    connection info cache, whose refresh nothing would stop."""
    lookup_started = asyncio.Event()
    finish_lookup = asyncio.Event()
    close_started = asyncio.Event()
    finish_close = asyncio.Event()

    class BlockingDnsResolver(FakeDnsResolver):
        async def _lookup_txt(self, domain_name: str) -> list[str]:
            lookup_started.set()
            await finish_lookup.wait()
            return await super()._lookup_txt(domain_name)

    class SlowToCloseCache(FakeConnectionInfo):
        async def close(self) -> None:
            close_started.set()
            await finish_close.wait()

    calls: list = []
    connector = AsyncConnector(
        credentials,
        resolver=BlockingDnsResolver,
        dns_allowed_targets=TEST_ALLOWED_TARGETS,
    )
    connector._client = FakeAlloyDBClient()
    connector._resolver.records = [TEST_INSTANCE_NAME]
    # the cache of another instance, which holds up close
    connector._cache[OTHER_INSTANCE_NAME] = SlowToCloseCache()
    with patch(
        "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
    ):
        connect = asyncio.create_task(
            connector.connect(WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d")
        )
        await asyncio.wait_for(lookup_started.wait(), timeout=5)
        close = asyncio.create_task(connector.close())
        await asyncio.wait_for(close_started.wait(), timeout=5)

        # the lookup returns while the connector is still being closed
        finish_lookup.set()
        with pytest.raises(ClosedConnectorError) as exc_info:
            await asyncio.wait_for(connect, timeout=5)
    assert exc_info.value.args[0] == (
        "Connection attempt failed because the connector was closed while the "
        "instance was being resolved."
    )
    assert list(connector._cache) == [OTHER_INSTANCE_NAME]
    assert calls == []

    finish_close.set()
    await asyncio.wait_for(close, timeout=5)


async def test_connect_with_dns_name_records_metrics_and_termination(
    credentials: FakeCredentials,
) -> None:
    """AsyncConnector keys metrics by the resolved instance URI, includes DNS
    lookup time in dial latency, skips metrics on failed DNS lookups, and
    records closed connections when DnsWatcher terminates stale ones."""

    class SlowDnsResolver(FakeDnsResolver):
        async def _lookup_txt(self, domain_name: str) -> list[str]:
            await asyncio.sleep(0.1)
            return await super()._lookup_txt(domain_name)

    calls: list = []
    connector = AsyncConnector(
        credentials,
        enable_builtin_telemetry=False,
        resolver=SlowDnsResolver,
        failover_period=0.01,
        dns_allowed_targets=TEST_ALLOWED_TARGETS,
    )
    connector._client = FakeAlloyDBClient()
    connector._resolver.records = [TEST_INSTANCE_NAME]
    connector._enable_builtin_telemetry = True
    mr = _RecordingMetricRecorder()
    connector._metric_recorders[TEST_INSTANCE_NAME] = mr

    async with connector:
        with patch(
            "google.cloud.alloydbconnector.asyncpg.connect", _capturing_connect(calls)
        ):
            await connector.connect(
                WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
            )
            assert mr.dial_statuses == ["success"]
            assert len(mr.latencies) == 1
            assert mr.latencies[0] >= 80
            assert mr.open_calls == 1
            assert mr.closed_calls == 0

            # Switching the TXT record causes DnsWatcher to terminate the old
            # connection, firing the termination listener once.
            connector._resolver.records = [OTHER_INSTANCE_NAME]
            assert await _eventually(lambda: mr.closed_calls == 1)

            # A failed DNS lookup has no resolved instance to report against.
            connector._resolver.error = OSError("dns down")
            with pytest.raises(DnsResolutionError):
                await connector.connect(
                    WRITE_ENDPOINT, "asyncpg", user="u", password="p", db="d"
                )
            assert mr.dial_statuses == ["success"]
