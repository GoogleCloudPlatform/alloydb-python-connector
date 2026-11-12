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

import ssl
from threading import Event
import time
from typing import Any
from typing import Union

import asyncpg
from mock import call
from mock import patch
from mocks import FakeAlloyDBClient
from mocks import FakeAsyncConnection
from mocks import FakeConnectionInfo
from mocks import FakeCredentials
from mocks import FakeCredentialsRequiresScopes
import pytest

from google.api_core.exceptions import RetryError
from google.api_core.retry.retry_unary_async import AsyncRetry
from google.cloud.alloydbconnector import AsyncConnector
from google.cloud.alloydbconnector import IPTypes
from google.cloud.alloydbconnector.client import AlloyDBClient
from google.cloud.alloydbconnector.connection_info import ConnectionInfo
from google.cloud.alloydbconnector.exceptions import ClosedConnectorError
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

    def record_dial_count(self, attrs: TelemetryAttributes) -> None:
        self.dial_statuses.append(attrs.dial_status)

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
