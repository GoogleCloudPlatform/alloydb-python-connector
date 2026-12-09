# Copyright 2023 Google LLC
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
from contextlib import contextmanager
import socket
import ssl
import struct
import threading
from threading import Event
from threading import Thread
import time
import tracemalloc
from typing import Any
from typing import Callable
from typing import Iterable
from typing import Iterator
from typing import Optional
from typing import Union

from mock import MagicMock
from mock import call
from mock import patch
from mocks import WRITE_ENDPOINT
from mocks import FakeAlloyDBClient
from mocks import FakeCredentials
from mocks import FakeCredentialsRequiresScopes
from mocks import FakeDnsResolver
from mocks import FakeTLSServer
from mocks import write_static_info
import pytest

from google.api_core.exceptions import RetryError
from google.api_core.retry.retry_unary import Retry
from google.auth.exceptions import DefaultCredentialsError
import google.cloud.alloydb_connectors_v1.proto.resources_pb2 as connectorspb
from google.cloud.alloydbconnector import Connector
from google.cloud.alloydbconnector import DefaultResolver
from google.cloud.alloydbconnector import DnsResolver
from google.cloud.alloydbconnector import IPTypes
from google.cloud.alloydbconnector.client import AlloyDBClient
from google.cloud.alloydbconnector.connection_info import ConnectionInfo
from google.cloud.alloydbconnector.connector import _MDX_RECV_CHUNK_SIZE
from google.cloud.alloydbconnector.connector import MAX_MDX_RESPONSE_BYTES
from google.cloud.alloydbconnector.connector import _dial_phase
from google.cloud.alloydbconnector.connector import _shutdown_socket
from google.cloud.alloydbconnector.connector import _tag_dial_phase
from google.cloud.alloydbconnector.exceptions import ClosedConnectorError
from google.cloud.alloydbconnector.exceptions import DnsResolutionError
from google.cloud.alloydbconnector.exceptions import IPTypeNotFoundError
from google.cloud.alloydbconnector.instance import RefreshAheadCache
from google.cloud.alloydbconnector.instrumented_socket import InstrumentedSocket
from google.cloud.alloydbconnector.psycopg import _proxy as _psycopg_proxy
from google.cloud.alloydbconnector.static import StaticConnectionInfoCache
from google.cloud.alloydbconnector.telemetry import DIAL_CACHE_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_MDX_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_SUCCESS
from google.cloud.alloydbconnector.telemetry import DIAL_TCP_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_TLS_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_USER_ERROR
from google.cloud.alloydbconnector.telemetry import SHUTDOWN_TIMEOUT_MS
from google.cloud.alloydbconnector.telemetry import NullMetricRecorder
from google.cloud.alloydbconnector.telemetry import TelemetryAttributes
from google.cloud.alloydbconnector.utils import generate_keys
from google.oauth2.credentials import Credentials as OAuth2Credentials


def test_Connector_init(credentials: FakeCredentials) -> None:
    """
    Test to check whether the __init__ method of Connector
    properly sets default attributes.
    """
    connector = Connector(credentials)
    assert connector._quota_project is None
    assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"
    assert connector._client is None
    assert connector._credentials == credentials
    assert connector._db_credentials == credentials
    assert connector._closed is False
    assert connector._enable_builtin_telemetry is True
    connector.close()


def test_Connector_init_db_credentials(credentials: FakeCredentials) -> None:
    """
    Test to check whether the __init__ method of Connector
    properly sets db_credentials when specified.
    """
    db_credentials = FakeCredentials()
    connector = Connector(credentials, db_credentials)
    assert connector._db_credentials == db_credentials
    connector.close()


@pytest.mark.parametrize(
    "credentials",
    [
        FakeCredentialsRequiresScopes(),
        FakeCredentialsRequiresScopes().with_scopes(
            ["https://www.googleapis.com/auth/cloud-platform"]
        ),
    ],
)
def test_Connector_init_scopes(credentials: FakeCredentialsRequiresScopes) -> None:
    """
    Test to check whether the __init__ method of Connector
    properly sets the credential's scopes.
    """
    connector = Connector(credentials)
    assert connector._credentials._scopes == [
        "https://www.googleapis.com/auth/cloud-platform"
    ]
    assert connector._db_credentials != credentials
    assert connector._db_credentials != connector._credentials
    assert connector._db_credentials._scopes == [
        "https://www.googleapis.com/auth/alloydb.login"
    ]
    connector.close()


def test_Connector_init_default_credentials_scopes() -> None:
    """
    Test to check whether the __init__ method of Connector properly sets the
    scopes for default credentials and db_credentials.
    """
    with patch(
        "google.cloud.alloydbconnector.connector.default",
        side_effect=lambda scopes: (
            FakeCredentialsRequiresScopes().with_scopes(scopes),
            "test-project",
        ),
    ) as mock_default:
        connector = Connector()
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
        connector.close()


def test_Connector_init_bad_ip_type(credentials: FakeCredentials) -> None:
    """Test that Connector errors due to bad ip_type str."""
    bad_ip_type = "BAD-IP-TYPE"
    with pytest.raises(ValueError) as exc_info:
        Connector(ip_type=bad_ip_type, credentials=credentials)
    assert (
        exc_info.value.args[0]
        == f"Incorrect value for ip_type, got '{bad_ip_type}'. Want one of: 'PUBLIC', 'PRIVATE', 'PSC'."
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ip_type": "BAD-IP-TYPE"},
        {"refresh_strategy": "BAD-STRATEGY"},
        {"universe_domain": "does-not-match.example"},
    ],
)
def test_Connector_init_value_error_does_not_leak_thread(
    credentials: FakeCredentials, kwargs: dict[str, Any]
) -> None:
    """Test that a Connector.__init__ raising ValueError leaves no new threads
    running and creates no event loop."""
    threads_before = set(threading.enumerate())
    with patch(
        "google.cloud.alloydbconnector.connector.asyncio.new_event_loop",
        wraps=asyncio.new_event_loop,
    ) as mock_new_loop:
        with pytest.raises(ValueError):
            Connector(credentials=credentials, **kwargs)
    assert set(threading.enumerate()) - threads_before == set()
    mock_new_loop.assert_not_called()


def test_Connector_init_mismatched_db_credentials_does_not_leak_thread(
    credentials: FakeCredentials,
) -> None:
    """Test that mismatched db_credentials universe domain leaves no new
    threads running."""
    db_credentials = FakeCredentials()
    db_credentials._universe_domain = "does-not-match.example"
    threads_before = set(threading.enumerate())
    with pytest.raises(ValueError):
        Connector(credentials=credentials, db_credentials=db_credentials)
    assert set(threading.enumerate()) - threads_before == set()


def test_Connector_init_default_credentials_error_does_not_leak_thread() -> None:
    """Test that failing ADC lookup in Connector.__init__ leaves no new
    threads running."""
    threads_before = set(threading.enumerate())
    with patch(
        "google.cloud.alloydbconnector.connector.default",
        side_effect=DefaultCredentialsError("no credentials"),
    ):
        with pytest.raises(DefaultCredentialsError):
            Connector()
    assert set(threading.enumerate()) - threads_before == set()


def test_Connector_init_post_thread_start_failure_cleans_up_loop_and_thread(
    credentials: FakeCredentials,
) -> None:
    """Test that a failure after the background thread starts stops and joins
    the thread and closes the event loop."""
    created_loops: list[asyncio.AbstractEventLoop] = []
    real_new_event_loop = asyncio.new_event_loop

    def tracking_new_event_loop() -> asyncio.AbstractEventLoop:
        loop = real_new_event_loop()
        created_loops.append(loop)
        return loop

    threads_before = set(threading.enumerate())
    with (
        patch(
            "google.cloud.alloydbconnector.connector.asyncio.new_event_loop",
            side_effect=tracking_new_event_loop,
        ),
        patch(
            "google.cloud.alloydbconnector.connector.generate_keys",
            new=MagicMock(side_effect=RuntimeError("keygen failed")),
        ),
    ):
        with pytest.raises(RuntimeError, match="keygen failed"):
            Connector(credentials=credentials)
    assert set(threading.enumerate()) - threads_before == set()
    assert len(created_loops) == 1
    assert created_loops[0].is_running() is False
    assert created_loops[0].is_closed() is True


def test_Connector_init_thread_start_failure_closes_loop(
    credentials: FakeCredentials,
) -> None:
    """Test that a failure starting the background thread closes the created
    event loop."""
    created_loops: list[asyncio.AbstractEventLoop] = []
    real_new_event_loop = asyncio.new_event_loop

    def tracking_new_event_loop() -> asyncio.AbstractEventLoop:
        loop = real_new_event_loop()
        created_loops.append(loop)
        return loop

    threads_before = set(threading.enumerate())
    with (
        patch(
            "google.cloud.alloydbconnector.connector.asyncio.new_event_loop",
            side_effect=tracking_new_event_loop,
        ),
        patch.object(
            Thread, "start", side_effect=RuntimeError("can't start new thread")
        ),
    ):
        with pytest.raises(RuntimeError, match="can't start new thread"):
            Connector(credentials=credentials)
    assert set(threading.enumerate()) - threads_before == set()
    assert len(created_loops) == 1
    assert created_loops[0].is_closed() is True


def test_Connector_init_loop_start_timeout_cleans_up_loop_and_thread(
    credentials: FakeCredentials,
) -> None:
    """Test that timing out waiting for the background event loop to start
    raises TimeoutError, stops the thread, and closes the event loop."""
    created_loops: list[asyncio.AbstractEventLoop] = []
    real_new_event_loop = asyncio.new_event_loop

    def tracking_new_event_loop() -> asyncio.AbstractEventLoop:
        loop = real_new_event_loop()
        created_loops.append(loop)
        return loop

    fake_event = MagicMock()
    fake_event.set = lambda: None
    fake_event.wait.return_value = False
    threads_before = set(threading.enumerate())
    with (
        patch(
            "google.cloud.alloydbconnector.connector.asyncio.new_event_loop",
            side_effect=tracking_new_event_loop,
        ),
        patch(
            "google.cloud.alloydbconnector.connector.Event",
            return_value=fake_event,
        ),
    ):
        with pytest.raises(
            TimeoutError,
            match="Timed out waiting for background event loop to start.",
        ):
            Connector(credentials=credentials)
    assert set(threading.enumerate()) - threads_before == set()
    assert len(created_loops) == 1
    assert created_loops[0].is_running() is False
    assert created_loops[0].is_closed() is True
    fake_event.wait.assert_called_once()
    assert fake_event.wait.call_args.kwargs["timeout"] > 0


def test_Connector_init_loop_start_timeout_does_not_close_loop_if_thread_alive(
    credentials: FakeCredentials,
) -> None:
    """Test that a loop-start timeout raises TimeoutError without hanging or
    closing the loop if the background thread does not exit in time."""
    created_loops: list[asyncio.AbstractEventLoop] = []
    created_threads: list[Thread] = []
    release = Event()
    real_new_event_loop = asyncio.new_event_loop

    def tracking_new_event_loop() -> asyncio.AbstractEventLoop:
        loop = real_new_event_loop()
        loop.run_forever = release.wait  # type: ignore[method-assign]
        created_loops.append(loop)
        return loop

    def tracking_thread(*args: Any, **kwargs: Any) -> Thread:
        thread = Thread(*args, **kwargs)
        created_threads.append(thread)
        return thread

    try:
        with (
            patch(
                "google.cloud.alloydbconnector.connector.asyncio.new_event_loop",
                side_effect=tracking_new_event_loop,
            ),
            patch(
                "google.cloud.alloydbconnector.connector.Thread",
                side_effect=tracking_thread,
            ),
            patch(
                "google.cloud.alloydbconnector.connector._LOOP_START_TIMEOUT",
                0.01,
            ),
        ):
            with pytest.raises(
                TimeoutError,
                match="Timed out waiting for background event loop to start.",
            ):
                Connector(credentials=credentials)
        assert len(created_loops) == 1
        assert created_loops[0].is_closed() is False
    finally:
        release.set()
        for thread in created_threads:
            thread.join(timeout=5)
        for loop in created_loops:
            loop.close()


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
def test_Connector_init_ip_type(
    ip_type: Union[str, IPTypes], expected: IPTypes, credentials: FakeCredentials
) -> None:
    """
    Test to check whether the __init__ method of Connector
    properly sets ip_type.
    """
    connector = Connector(credentials=credentials, ip_type=ip_type)
    assert connector._ip_type == expected
    connector.close()


def test_Connector_init_alloydb_api_endpoint_with_http_prefix(
    credentials: FakeCredentials,
) -> None:
    """
    Test to check whether the __init__ method of Connector properly sets
    alloydb_api_endpoint when its URL has an 'http://' prefix.
    """
    connector = Connector(
        alloydb_api_endpoint="http://alloydb.googleapis.com", credentials=credentials
    )
    assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"
    connector.close()


def test_Connector_init_alloydb_api_endpoint_with_https_prefix(
    credentials: FakeCredentials,
) -> None:
    """
    Test to check whether the __init__ method of Connector properly sets
    alloydb_api_endpoint when its URL has an 'https://' prefix.
    """
    connector = Connector(
        alloydb_api_endpoint="https://alloydb.googleapis.com", credentials=credentials
    )
    assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"
    connector.close()


def test_Connector_context_manager(credentials: FakeCredentials) -> None:
    """
    Test to check whether the __init__ method of Connector
    properly sets defaults as context manager.
    """
    with Connector(credentials) as connector:
        assert connector._quota_project is None
        assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"
        assert connector._client is None
        assert connector._credentials == credentials
        assert connector._db_credentials == credentials


def test_Connector_close(credentials: FakeCredentials) -> None:
    """
    Test that Connector's close method stops event loop and
    background thread, and sets the connector as closed.
    """
    with Connector(credentials) as connector:
        loop: asyncio.AbstractEventLoop = connector._loop
        thread: Thread = connector._thread
        assert loop.is_running() is True
        assert thread.is_alive() is True
        assert connector._closed is False
    assert loop.is_running() is False
    assert thread.is_alive() is False
    assert connector._closed is True


@pytest.mark.usefixtures("proxy_server")
def test_connect(credentials: FakeCredentials, fake_client: FakeAlloyDBClient) -> None:
    """
    Test that connector.connect returns connection object and refreshes
    credentials.
    """
    client = fake_client
    with Connector(credentials) as connector:
        connector._client = client
        # patch db connection creation
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            connection = connector.connect(
                "projects/test-project/locations/test-region/clusters/test-cluster/instances/test-instance",
                "pg8000",
                user="test-user",
                password="test-password",
                db="test-db",
            )
        # check connection is returned
        assert connection is True
        # check DB authentication refreshed the credentials
        assert connector._credentials.token
        assert connector._db_credentials.token


@pytest.mark.usefixtures("proxy_server")
def test_connect_db_credentials(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """
    Test that connector.connect refreshes only the DB credentials when
    specified.
    """
    client = fake_client
    db_credentials = FakeCredentials()
    with Connector(credentials, db_credentials) as connector:
        connector._client = client
        # patch db connection creation
        with patch("google.cloud.alloydbconnector.pg8000.connect"):
            connector.connect(
                "projects/test-project/locations/test-region/clusters/test-cluster/instances/test-instance",
                "pg8000",
                user="test-user",
                password="test-password",
                db="test-db",
            )
        # check DB authentication refreshed only the DB credential's token
        assert not connector._credentials.token
        assert connector._db_credentials.token


def test_connect_bad_ip_type(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """Test that Connector.connect errors due to bad ip_type str."""
    with Connector(credentials=credentials) as connector:
        connector._client = fake_client
        bad_ip_type = "BAD-IP-TYPE"
        with pytest.raises(ValueError) as exc_info:
            connector.connect(
                "projects/test-project/locations/test-region/clusters/test-cluster/instances/test-instance",
                "pg8000",
                user="test-user",
                password="test-password",
                db="test-db",
                ip_type=bad_ip_type,
            )
        assert (
            exc_info.value.args[0]
            == f"Incorrect value for ip_type, got '{bad_ip_type}'. Want one of: 'PUBLIC', 'PRIVATE', 'PSC'."
        )


@pytest.mark.usefixtures("proxy_server")
def test_connect_psycopg(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """
    Test that connector.connect returns a connection object when using psycopg.
    """
    with Connector(credentials) as connector:
        connector._client = fake_client
        with patch("google.cloud.alloydbconnector.psycopg.connect") as mock_connect:
            mock_connect.return_value = True
            connection = connector.connect(
                "projects/test-project/locations/test-region/clusters/test-cluster/instances/test-instance",
                "psycopg",
                user="test-user",
                password="test-password",
                db="test-db",
            )
        assert connection is True


def test_connect_unsupported_driver(credentials: FakeCredentials) -> None:
    """
    Test that connector.connect errors with unsupported database driver.
    """
    client = FakeAlloyDBClient()
    with Connector(credentials) as connector:
        connector._client = client
        # try to connect using unsupported driver, should raise ValueError
        with pytest.raises(ValueError) as exc_info:
            connector.connect(
                "projects/test-project/locations/test-region/clusters/test-cluster/instances/test-instance",
                "bad_driver",
            )
        # assert custom error message for unsupported driver is present
        assert (
            exc_info.value.args[0]
            == "Driver 'bad_driver' is not a supported database driver."
        )


def test_Connector_close_called_multiple_times(credentials: FakeCredentials) -> None:
    """Test that Connector.close can be called multiple times."""
    # open and close Connector object
    connector = Connector(credentials=credentials)
    # verify background thread exists
    assert connector._thread
    connector.close()
    # check that connector thread is no longer running
    assert connector._thread.is_alive() is False
    # call connector.close a second time
    connector.close()


def test_Connector_remove_cached_bad_instance(
    credentials: FakeCredentials,
) -> None:
    """When a Connector attempts to retrieve connection info for a
    non-existent instance, it should delete the instance from
    the cache and ensure no background refresh happens (which would be
    wasted cycles).
    """
    instance_uri = "projects/test-project/locations/test-region/clusters/test-cluster/instances/bad-test-instance"
    with Connector(credentials) as connector:
        # The timeout of AlloyDB API methods is set to 60s by default.
        # We override it to 1s to shorten the duration of the test.
        connector._client = AlloyDBClient(
            "alloydb.googleapis.com", "test-project", credentials, driver="pg8000"
        )
        transport = connector._client._client.transport
        transport._wrapped_methods[transport.get_connection_info]._retry = Retry(
            timeout=1
        )
        transport._wrapped_methods[
            transport.generate_client_certificate
        ]._retry = Retry(timeout=1)

        with pytest.raises(RetryError):
            connector.connect(instance_uri, "pg8000")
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
    with Connector(credentials=credentials) as connector:
        connector._client = fake_client
        connector._keys = asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                generate_keys(), asyncio.get_running_loop()
            ),
            loop=asyncio.get_running_loop(),
        )
        cache = RefreshAheadCache(instance_uri, fake_client, connector._keys)
        connector._cache[instance_uri] = cache
        # test instance does not have Private IP, thus should invalidate cache
        with pytest.raises(IPTypeNotFoundError):
            await connector.connect_async(instance_uri, "pg8000", ip_type="private")
        # check that cache has been removed from dict
        assert instance_uri not in connector._cache


@pytest.mark.usefixtures("proxy_server")
def test_Connector_static_connection_info(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """
    Test that Connector.__init__() can specify a static connection info to
    connect to an instance.
    """
    static_info = write_static_info(fake_client.instance)
    with Connector(credentials=credentials, static_conn_info=static_info) as connector:
        connector._client = fake_client
        # patch db connection creation
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            connection = connector.connect(
                fake_client.instance.uri(),
                "pg8000",
                user="test-user",
                password="test-password",
                db="test-db",
            )
        # check connection is returned
        assert connection is True
        # check that cache is not set
        assert fake_client.instance.uri() not in connector._cache


def test_connect_when_closed(credentials: FakeCredentials) -> None:
    """
    Test that connector.connect errors when the connection is closed.
    """
    connector = Connector(credentials=credentials)
    connector.close()
    with pytest.raises(ClosedConnectorError) as exc_info:
        connector.connect("", "")
    assert (
        exc_info.value.args[0]
        == "Connection attempt failed because the connector has already been closed."
    )


def test_default_universe_domain() -> None:
    """Test that default universe domain and constructed service endpoint are
    formatted correctly.
    """
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    with Connector(credentials=credentials) as connector:
        # test universe domain was not configured
        assert connector._universe_domain is None
        # test property and service endpoint construction
        assert connector.universe_domain == "googleapis.com"
        assert connector._alloydb_api_endpoint == "alloydb.googleapis.com"


def test_configured_universe_domain_matches_GDU() -> None:
    """Test that configured universe domain succeeds with matched GDU credentials."""
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    universe_domain = "googleapis.com"
    with Connector(
        credentials=credentials, universe_domain=universe_domain
    ) as connector:
        # test universe domain was configured
        assert connector._universe_domain == universe_domain
        # test property and service endpoint construction
        assert connector.universe_domain == universe_domain
        assert connector._alloydb_api_endpoint == f"alloydb.{universe_domain}"


def test_configured_universe_domain_matches_credentials() -> None:
    """Test that configured universe domain succeeds with matching universe
    domain credentials.
    """
    universe_domain = "test-universe.test"
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    # set fake credentials to be configured for the universe domain
    credentials._universe_domain = universe_domain
    with Connector(
        credentials=credentials, universe_domain=universe_domain
    ) as connector:
        # test universe domain was configured
        assert connector._universe_domain == universe_domain
        # test property and service endpoint construction
        assert connector.universe_domain == universe_domain
        assert connector._alloydb_api_endpoint == f"alloydb.{universe_domain}"


def test_configured_universe_domain_mismatched_credentials() -> None:
    """Test that configured universe domain errors with mismatched universe
    domain credentials.
    """
    universe_domain = "test-universe.test"
    credentials = FakeCredentials()
    credentials.token = "test-token"
    credentials.expiry = None
    # credentials have GDU domain ("googleapis.com")
    with pytest.raises(ValueError) as exc_info:
        Connector(credentials=credentials, universe_domain=universe_domain)
    err_msg = (
        f"The configured universe domain ({universe_domain}) does "
        "not match the universe domain found in the credentials "
        f"({credentials.universe_domain}). If you haven't "
        "configured the universe domain explicitly, `googleapis.com` "
        "is the default."
    )
    assert exc_info.value.args[0] == err_msg


@pytest.mark.parametrize("enable_iam_auth", [False, True])
def test_default_universe_domain_mismatched_db_credentials(
    enable_iam_auth: bool,
) -> None:
    """Test that mismatched explicit db_credentials raises ValueError on a
    default universe Connector, regardless of enable_iam_auth.
    """
    admin_creds = OAuth2Credentials(token="gdu-token", universe_domain="googleapis.com")
    tpc_creds = OAuth2Credentials(token="tpc-token", universe_domain="apis-tpclp.goog")
    with pytest.raises(ValueError) as exc_info:
        Connector(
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


def test_configured_universe_domain_mismatched_db_credentials() -> None:
    """Test that GDU db_credentials raises ValueError on a TPC Connector."""
    universe_domain = "apis-tpclp.goog"
    admin_creds = FakeCredentials()
    admin_creds._universe_domain = universe_domain
    db_creds = FakeCredentials()  # defaults to googleapis.com
    with pytest.raises(ValueError) as exc_info:
        Connector(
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


def test_adc_with_mismatched_db_credentials() -> None:
    """Test that mismatched explicit db_credentials raises ValueError when
    primary credentials come from ADC.
    """
    tpc_db_creds = FakeCredentials()
    tpc_db_creds._universe_domain = "apis-tpclp.goog"
    with patch(
        "google.cloud.alloydbconnector.connector.default",
        return_value=(FakeCredentials(), "test-project"),
    ):
        with pytest.raises(ValueError, match="universe domain"):
            Connector(db_credentials=tpc_db_creds, enable_iam_auth=True)


def test_configured_universe_domain_matching_db_credentials() -> None:
    """Test that matching TPC credentials and db_credentials succeed."""
    universe_domain = "apis-tpclp.goog"
    admin_creds = FakeCredentials()
    admin_creds._universe_domain = universe_domain
    db_creds = FakeCredentials()
    db_creds._universe_domain = universe_domain
    with Connector(
        credentials=admin_creds,
        db_credentials=db_creds,
        universe_domain=universe_domain,
        enable_iam_auth=True,
    ) as connector:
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
def test_universe_domain_resolution_precedence(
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
    with Connector(
        credentials=creds,
        db_credentials=db_creds,
        universe_domain=opt_ud,
        alloydb_api_endpoint=api_endpoint,
    ) as connector:
        assert connector.universe_domain == want_ud
        assert connector._alloydb_api_endpoint == want_endpoint


def test_universe_domain_env_var_mismatched_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that GOOGLE_CLOUD_UNIVERSE_DOMAIN rejects mismatched credentials."""
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", "env-universe.cloud")
    gdu_creds = FakeCredentials()
    with pytest.raises(ValueError, match="universe domain"):
        Connector(credentials=gdu_creds)


def test_universe_domain_env_var_mismatched_db_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that GOOGLE_CLOUD_UNIVERSE_DOMAIN rejects mismatched db_credentials."""
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", "env-universe.cloud")
    env_creds = FakeCredentials()
    env_creds._universe_domain = "env-universe.cloud"
    gdu_db_creds = FakeCredentials()
    with pytest.raises(ValueError, match="db_credentials"):
        Connector(credentials=env_creds, db_credentials=gdu_db_creds)


@pytest.mark.parametrize("env_ud", ["sovereign-cloud.de", ""])
def test_connect_passes_universe_domain_to_client(
    env_ud: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that lazy AlloyDBClient init receives the connector's resolved
    universe_domain and overrides GOOGLE_CLOUD_UNIVERSE_DOMAIN.
    """
    monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", env_ud)
    creds = FakeCredentials()
    with Connector(
        credentials=creds,
        universe_domain="googleapis.com",
        refresh_strategy="lazy",
    ) as connector:
        with patch(
            "google.cloud.alloydbconnector.lazy.LazyRefreshCache.connect_info",
            side_effect=RuntimeError("stop after client init"),
        ):
            with pytest.raises(RuntimeError, match="stop after client init"):
                connector.connect(
                    "projects/p/locations/r/clusters/c/instances/i",
                    "pg8000",
                )
        assert connector._client is not None
        assert connector._client._client.universe_domain == "googleapis.com"


@pytest.mark.usefixtures("proxy_server")
def test_static_connection_info_dial_error_is_not_masked(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """
    Test that a failed dial against static connection info surfaces its own
    error. The static path never stores its cache, so removing the cache on
    failure must tolerate a miss rather than raising KeyError over the top of
    the real error.
    """
    static_info = write_static_info(fake_client.instance)
    with Connector(credentials=credentials, static_conn_info=static_info) as connector:
        connector._client = fake_client
        with patch.object(
            StaticConnectionInfoCache, "connect_info", side_effect=Exception("boom")
        ):
            with pytest.raises(Exception, match="boom"):
                connector.connect(fake_client.instance.uri(), "pg8000")


def test_metadata_exchange_closes_socket_on_failure(
    credentials: FakeCredentials,
) -> None:
    """
    Test that a failed metadata exchange closes the socket. The exchange runs
    on an established TLS socket that nothing else holds a reference to, so
    leaving it open on the error path leaks the connection until the garbage
    collector gets to it.
    """
    instance_uri = (
        "projects/test-project/locations/test-region"
        "/clusters/test-cluster/instances/test-instance"
    )
    sock = MagicMock()
    ctx = MagicMock()
    ctx.wrap_socket.return_value = sock
    with Connector(credentials) as connector:
        with patch("socket.create_connection", return_value=MagicMock()):
            with patch.object(
                Connector, "_metadata_exchange", side_effect=OSError("connection reset")
            ):
                with pytest.raises(OSError, match="connection reset"):
                    connector.metadata_exchange(instance_uri, "127.0.0.1", ctx, False)
    sock.close.assert_called_once()


INSTANCE_URI = (
    "projects/test-project/locations/test-region"
    "/clusters/test-cluster/instances/test-instance"
)


class _RecordingMetricRecorder(NullMetricRecorder):
    """Captures what the connector reports for a dial attempt."""

    def __init__(self) -> None:
        self.dial_statuses: list[str] = []
        self.latencies: list[float] = []
        self.open_calls = 0
        self.closed_calls = 0

    def record_dial_count(self, attrs: TelemetryAttributes) -> None:
        self.dial_statuses.append(attrs.dial_status)

    def record_dial_latency(self, latency_ms: float) -> None:
        self.latencies.append(latency_ms)

    def record_open_connection(self, attrs: TelemetryAttributes) -> None:
        self.open_calls += 1

    def record_closed_connection(self, attrs: TelemetryAttributes) -> None:
        self.closed_calls += 1


def _connector_with_recorder(
    credentials: FakeCredentials, client: FakeAlloyDBClient
) -> tuple[Connector, _RecordingMetricRecorder]:
    # Telemetry is on so the driver gets an InstrumentedSocket; the recorder
    # below is injected directly, so no exporter is ever built.
    connector = Connector(credentials, enable_builtin_telemetry=True)
    connector._client = client
    mr = _RecordingMetricRecorder()
    connector._metric_recorders[INSTANCE_URI] = mr
    return connector, mr


@pytest.mark.usefixtures("proxy_server")
def test_connect_records_successful_dial(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A successful dial reports success exactly once, with a latency and an
    open connection."""
    connector, mr = _connector_with_recorder(credentials, fake_client)
    with connector:
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            connector.connect(INSTANCE_URI, "pg8000", user="u", password="p", db="d")
    assert mr.dial_statuses == [DIAL_SUCCESS]
    assert len(mr.latencies) == 1
    assert mr.open_calls == 1


@pytest.mark.parametrize(
    "error,expected_status",
    [
        (ConnectionRefusedError(111, "nope"), DIAL_TCP_ERROR),
        (ssl.SSLError("bad handshake"), DIAL_TLS_ERROR),
        (RuntimeError("short read"), DIAL_MDX_ERROR),
    ],
)
def test_connect_records_dial_error_status(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
    error: Exception,
    expected_status: str,
) -> None:
    """Each phase metadata_exchange tags reports its own status, once. The
    tag travels on the exception itself, so it has to survive the hop back
    from the executor thread that ran the dial."""
    _tag_dial_phase(error, expected_status)
    connector, mr = _connector_with_recorder(credentials, fake_client)
    with connector:
        with patch.object(Connector, "metadata_exchange", side_effect=error):
            with pytest.raises(type(error)):
                connector.connect(
                    INSTANCE_URI, "pg8000", user="u", password="p", db="d"
                )
    assert mr.dial_statuses == [expected_status]
    assert mr.open_calls == 0


def test_connect_records_user_error_for_bad_ip_type(
    credentials: FakeCredentials,
) -> None:
    """Requesting an IP type the instance lacks is a caller mistake, not a
    failure to fetch connection info."""
    # Use a dedicated client: the fake_client fixture wraps a session-scoped
    # instance that other tests share.
    fake_client = FakeAlloyDBClient()
    fake_client.instance.ip_addrs = {"PUBLIC": "127.0.0.1"}
    connector, mr = _connector_with_recorder(credentials, fake_client)
    with connector:
        with pytest.raises(IPTypeNotFoundError):
            connector.connect(
                INSTANCE_URI,
                "pg8000",
                user="u",
                password="p",
                db="d",
                ip_type="PRIVATE",
            )
    assert mr.dial_statuses == [DIAL_USER_ERROR]
    # a failed dial must also invalidate the cache
    assert INSTANCE_URI not in connector._cache


@pytest.mark.parametrize(
    "error",
    [
        socket.timeout("timed out"),
        OSError("connection reset"),
        struct.error("unpack requires a buffer of 4 bytes"),
    ],
)
def test_metadata_exchange_tags_errors_past_the_handshake(
    credentials: FakeCredentials, error: Exception
) -> None:
    """Any failure past the TLS handshake belongs to the metadata exchange.
    Leaving it untagged would record it as a cache error instead."""
    with Connector(credentials) as connector:
        with patch("socket.create_connection", return_value=MagicMock()):
            ctx = MagicMock()
            ctx.wrap_socket.return_value = MagicMock()
            with patch.object(Connector, "_metadata_exchange", side_effect=error):
                with pytest.raises(type(error)) as exc_info:
                    connector.metadata_exchange(INSTANCE_URI, "127.0.0.1", ctx, False)
    assert _dial_phase(exc_info.value, default="") == DIAL_MDX_ERROR


def test_connect_records_cache_error(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    connector, mr = _connector_with_recorder(credentials, fake_client)
    with connector:
        with patch.object(
            RefreshAheadCache, "connect_info", side_effect=Exception("api down")
        ):
            with pytest.raises(Exception, match="api down"):
                connector.connect(
                    INSTANCE_URI, "pg8000", user="u", password="p", db="d"
                )
    assert mr.dial_statuses == [DIAL_CACHE_ERROR]


def test_close_survives_hanging_telemetry_shutdown(
    credentials: FakeCredentials,
) -> None:
    """Neither the Cloud Monitoring exporter nor its write RPC guarantees it
    returns within the shutdown budget, so the telemetry shutdown bounds its
    own wait, well inside close()'s own 3s budget."""
    started = Event()
    release = Event()

    class HangingProvider:
        """Stands in for a provider whose final export never returns."""

        def shutdown(self, timeout_millis: float = SHUTDOWN_TIMEOUT_MS) -> None:
            started.set()
            release.wait(30)

    connector = Connector(credentials)
    connector._telemetry_providers["p"] = HangingProvider()  # type: ignore[assignment]
    start = time.monotonic()
    try:
        # The real budget leaves room for a final export; shorten it here so
        # the test spends no longer proving the wait is bounded.
        with patch(
            "google.cloud.alloydbconnector.telemetry.TELEMETRY_SHUTDOWN_TIMEOUT_S",
            0.2,
        ):
            connector.close()
        elapsed = time.monotonic() - start

        assert started.is_set()
        assert elapsed < 3
        assert connector._closed is True
        assert connector._loop.is_running() is False
        assert connector._thread.is_alive() is False
    finally:
        # Let the abandoned executor thread finish so it does not hold up
        # interpreter shutdown.
        release.set()


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_telemetry_enabled_writes_metrics(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end with telemetry on: the dial is written to Cloud Monitoring
    under the instance's project, and the client is released on close."""
    writes: list = []
    client = MagicMock()
    client.common_project_path.return_value = "projects/test-project"
    client.create_service_time_series.side_effect = lambda req, **kw: writes.append(req)
    monkeypatch.setattr(
        "google.cloud.monitoring_v3.MetricServiceClient", lambda **kwargs: client
    )

    with Connector(credentials, enable_builtin_telemetry=True) as connector:
        connector._client = fake_client
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            connector.connect(INSTANCE_URI, "pg8000", user="u", password="p", db="d")

    (request,) = writes
    assert request.name == "projects/test-project"
    metric_types = {ts.metric.type for ts in request.time_series}
    assert "alloydb.googleapis.com/client/connector/dial_count" in metric_types
    assert "alloydb.googleapis.com/client/connector/open_connections" in metric_types
    assert {ts.resource.labels["instance_id"] for ts in request.time_series} == {
        "test-instance"
    }
    # The gRPC channel opened in __init__ is released.
    assert client.close.called


@pytest.mark.usefixtures("proxy_server")
def test_failed_driver_connect_does_not_leave_open_connections_negative(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """Both pg8000 and psycopg close the socket when their startup sequence
    fails. Recording that close without a matching open would drive
    open_connections negative, once per failed connect."""
    connector, mr = _connector_with_recorder(credentials, fake_client)

    def failing_connect(sock: object, **kwargs: object) -> None:
        # What pg8000 and psycopg both do when startup fails.
        sock.close()  # type: ignore[attr-defined]
        raise Exception("password authentication failed")

    with connector:
        with patch("google.cloud.alloydbconnector.pg8000.connect", failing_connect):
            with pytest.raises(Exception, match="password authentication failed"):
                connector.connect(
                    INSTANCE_URI, "pg8000", user="u", password="p", db="d"
                )

    assert mr.dial_statuses == [DIAL_USER_ERROR]
    assert mr.open_calls == 0
    assert mr.closed_calls == 0


@pytest.mark.usefixtures("proxy_server")
def test_connection_close_is_recorded(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A socket the driver took ownership of reports its close, so
    open_connections returns to zero."""
    connector, mr = _connector_with_recorder(credentials, fake_client)
    sockets: list = []

    def capturing_connect(sock: object, **kwargs: object) -> object:
        sockets.append(sock)
        return object()

    with connector:
        with patch("google.cloud.alloydbconnector.pg8000.connect", capturing_connect):
            connector.connect(INSTANCE_URI, "pg8000", user="u", password="p", db="d")
        assert mr.open_calls == 1
        assert mr.closed_calls == 0

        sockets[0].close()
        assert mr.closed_calls == 1


def test_metadata_exchange_tags_tcp_errors(
    credentials: FakeCredentials,
) -> None:
    """A failure to reach the server is tagged as the TCP phase. Tagging
    rather than wrapping leaves the error callers see untouched: it is still
    a ConnectionRefusedError, and it still carries its errno."""
    with Connector(credentials) as connector:
        with patch(
            "socket.create_connection", side_effect=ConnectionRefusedError(111, "nope")
        ):
            with pytest.raises(ConnectionRefusedError) as exc_info:
                connector.metadata_exchange(
                    INSTANCE_URI, "127.0.0.1", MagicMock(), False
                )
    assert _dial_phase(exc_info.value, default="") == DIAL_TCP_ERROR
    assert exc_info.value.errno == 111


def test_metadata_exchange_tags_tls_errors(
    credentials: FakeCredentials,
) -> None:
    """A handshake failure is tagged as the TLS phase and stays an SSLError."""
    with Connector(credentials) as connector:
        with patch("socket.create_connection", return_value=MagicMock()):
            ctx = MagicMock()
            ctx.wrap_socket.side_effect = ssl.SSLError("bad handshake")
            with pytest.raises(ssl.SSLError) as exc_info:
                connector.metadata_exchange(INSTANCE_URI, "127.0.0.1", ctx, False)
    assert _dial_phase(exc_info.value, default="") == DIAL_TLS_ERROR


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.usefixtures("proxy_server")
def test_socket_is_instrumented_only_when_telemetry_is_on(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient, enabled: bool
) -> None:
    """InstrumentedSocket sits between the driver and its socket for the life
    of the connection. A caller who opted out should get the socket the driver
    would have had without this feature."""
    with Connector(credentials, enable_builtin_telemetry=enabled) as connector:
        connector._client = fake_client
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            connector.connect(INSTANCE_URI, "pg8000", user="u", password="p", db="d")
    (sock, *_), _ = mock_connect.call_args
    assert isinstance(sock, InstrumentedSocket) is enabled


def test_connect_records_cancelled_dial_against_its_phase(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A cancellation is not an Exception, so no except-branch sees it. It
    must still be counted, against the phase it interrupted, not with an
    empty status."""
    connector, mr = _connector_with_recorder(credentials, fake_client)
    entered = Event()

    async def hanging_connect_info(self: RefreshAheadCache) -> None:
        entered.set()
        await asyncio.sleep(30)

    with connector:
        with patch.object(RefreshAheadCache, "connect_info", hanging_connect_info):
            future = asyncio.run_coroutine_threadsafe(
                connector.connect_async(
                    INSTANCE_URI, "pg8000", user="u", password="p", db="d"
                ),
                connector._loop,
            )
            assert entered.wait(5)
            future.cancel()
            deadline = time.monotonic() + 5
            while not mr.dial_statuses and time.monotonic() < deadline:
                time.sleep(0.01)
    assert mr.dial_statuses == [DIAL_CACHE_ERROR]


class _RaisingMetricRecorder(_RecordingMetricRecorder):
    """A recorder whose dial metrics fail to record."""

    def record_dial_count(self, attrs: TelemetryAttributes) -> None:
        raise RuntimeError("recorder broke")

    def record_dial_latency(self, latency_ms: float) -> None:
        raise RuntimeError("recorder broke")


@pytest.mark.usefixtures("proxy_server")
def test_failing_recorder_does_not_fail_a_successful_dial(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    connector, _ = _connector_with_recorder(credentials, fake_client)
    connector._metric_recorders[INSTANCE_URI] = _RaisingMetricRecorder()
    with connector:
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            assert connector.connect(
                INSTANCE_URI, "pg8000", user="u", password="p", db="d"
            )


def test_failing_recorder_does_not_replace_the_dial_error(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    connector, _ = _connector_with_recorder(credentials, fake_client)
    connector._metric_recorders[INSTANCE_URI] = _RaisingMetricRecorder()
    with connector:
        with patch.object(
            RefreshAheadCache, "connect_info", side_effect=Exception("api down")
        ):
            with pytest.raises(Exception, match="api down"):
                connector.connect(
                    INSTANCE_URI, "pg8000", user="u", password="p", db="d"
                )


def test_metric_recorder_accepts_any_static_conn_info_key(
    credentials: FakeCredentials,
) -> None:
    """Static connection info is keyed by whatever URI the caller supplies.
    Telemetry falls back to a no-op recorder rather than rejecting it."""
    with Connector(credentials) as connector:
        mr = connector._metric_recorder("my-instance")
    assert isinstance(mr, NullMetricRecorder)


class _FakeMdxSocket:
    """In-memory socket double that yields scripted chunks and records recv sizes."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.recv_sizes: list[int] = []
        self.sent = bytearray()
        self.timeouts: list[Optional[float]] = []
        self.blocking: Optional[bool] = None
        self.closed = False

    def settimeout(self, timeout: Optional[float]) -> None:
        self.timeouts.append(timeout)

    def setblocking(self, flag: bool) -> None:
        self.blocking = flag

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def recv(self, bufsize: int) -> bytes:
        self.recv_sizes.append(bufsize)
        if not self._chunks:
            return b""
        chunk = self._chunks[0]
        if len(chunk) <= bufsize:
            self._chunks.pop(0)
            return chunk
        self._chunks[0] = chunk[bufsize:]
        return chunk[:bufsize]

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "oversized_len",
    [
        MAX_MDX_RESPONSE_BYTES + 1,
        0xFFFFFFFF,
    ],
)
def test_metadata_exchange_rejects_oversized_response_length(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
    oversized_len: int,
) -> None:
    """A response length above MAX_MDX_RESPONSE_BYTES is rejected before any
    payload recv() call is made."""
    sock = _FakeMdxSocket([struct.pack(">I", oversized_len)])
    with Connector(credentials) as connector:
        connector._client = fake_client
        with pytest.raises(
            ValueError,
            match=(
                f"Metadata exchange response length {oversized_len} exceeds "
                f"maximum allowed size of {MAX_MDX_RESPONSE_BYTES} bytes."
            ),
        ):
            connector._metadata_exchange(sock, INSTANCE_URI, False)  # type: ignore[arg-type]
    # Only the 4-byte length header was read; no payload recv was attempted.
    assert sock.recv_sizes == [4]


def test_metadata_exchange_rejects_zero_response_length(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
) -> None:
    """A zero-length response header is rejected before reading any payload."""
    sock = _FakeMdxSocket([struct.pack(">I", 0)])
    with Connector(credentials) as connector:
        connector._client = fake_client
        with pytest.raises(
            ValueError,
            match="Metadata exchange response length must be greater than 0.",
        ):
            connector._metadata_exchange(sock, INSTANCE_URI, False)  # type: ignore[arg-type]
    assert sock.recv_sizes == [4]


def test_metadata_exchange_oversized_header_does_not_allocate_and_closes_socket(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
) -> None:
    """Sending a 0xFFFFFFFF length header over a real socket must fail fast
    without allocating a 4 GiB receive buffer, close the socket, and tag the
    error as a metadata-exchange failure."""
    client_sock, peer_sock = socket.socketpair()

    def malicious_peer() -> None:
        try:
            peer_sock.settimeout(5)
            peer_sock.recv(4096)
            peer_sock.sendall(b"\xff\xff\xff\xff")
        finally:
            peer_sock.close()

    peer_thread = Thread(target=malicious_peer, daemon=True)
    peer_thread.start()
    ctx = MagicMock()
    ctx.wrap_socket.return_value = client_sock

    tracemalloc.start()
    try:
        with Connector(credentials) as connector:
            connector._client = fake_client
            with patch("socket.create_connection", return_value=MagicMock()):
                with pytest.raises(
                    ValueError,
                    match="exceeds maximum allowed size",
                ) as exc_info:
                    connector.metadata_exchange(INSTANCE_URI, "127.0.0.1", ctx, False)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        peer_thread.join(timeout=5)
        client_sock.close()

    assert peak_bytes < 1024 * 1024
    assert _dial_phase(exc_info.value, default="") == DIAL_MDX_ERROR
    assert client_sock.fileno() == -1


def test_metadata_exchange_exact_max_response_size_reads_in_bounded_chunks(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
) -> None:
    """A valid response of exactly MAX_MDX_RESPONSE_BYTES succeeds, reads in
    chunks bounded by _MDX_RECV_CHUNK_SIZE, restores blocking mode, and leaves
    subsequent database protocol bytes untouched."""
    # response_code=OK takes 2 bytes; field 2 tag + 2-byte varint length take 3 bytes.
    payload = connectorspb.MetadataExchangeResponse(
        response_code=connectorspb.MetadataExchangeResponse.OK,
        error="a" * (MAX_MDX_RESPONSE_BYTES - 5),
    ).SerializeToString()
    assert len(payload) == MAX_MDX_RESPONSE_BYTES

    trailing = b"postgres-startup-bytes"
    sock = _FakeMdxSocket([struct.pack(">I", len(payload)) + payload + trailing])
    with Connector(credentials) as connector:
        connector._client = fake_client
        returned = connector._metadata_exchange(sock, INSTANCE_URI, False)  # type: ignore[arg-type]

    assert returned is sock
    assert sock.blocking is True
    assert sock.recv_sizes[0] == 4
    assert len(sock.recv_sizes) > 2
    assert all(size <= _MDX_RECV_CHUNK_SIZE for size in sock.recv_sizes[1:])
    assert sock.recv(len(trailing)) == trailing


def test_metadata_exchange_handles_fragmented_short_reads(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
) -> None:
    """Both the 4-byte length header and payload reassemble properly when
    arriving as single-byte reads."""
    payload = connectorspb.MetadataExchangeResponse(
        response_code=connectorspb.MetadataExchangeResponse.OK
    ).SerializeToString()
    frame = struct.pack(">I", len(payload)) + payload
    sock = _FakeMdxSocket([bytes([b]) for b in frame])
    with Connector(credentials) as connector:
        connector._client = fake_client
        returned = connector._metadata_exchange(sock, INSTANCE_URI, False)  # type: ignore[arg-type]
    assert returned is sock
    assert sock.blocking is True


def test_metadata_exchange_eof_while_reading_length(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
) -> None:
    """Premature EOF during the 4-byte length header raises RuntimeError."""
    sock = _FakeMdxSocket([b"\x00\x00"])
    with Connector(credentials) as connector:
        connector._client = fake_client
        with pytest.raises(
            RuntimeError,
            match="Connection closed while getting metadata exchange length!",
        ):
            connector._metadata_exchange(sock, INSTANCE_URI, False)  # type: ignore[arg-type]


def test_metadata_exchange_eof_while_reading_payload(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
) -> None:
    """Premature EOF while reading the payload raises RuntimeError and never
    requests more than _MDX_RECV_CHUNK_SIZE bytes per recv()."""
    sock = _FakeMdxSocket([struct.pack(">I", MAX_MDX_RESPONSE_BYTES), b"partial"])
    with Connector(credentials) as connector:
        connector._client = fake_client
        with pytest.raises(
            RuntimeError,
            match="Connection closed while performing metadata exchange!",
        ):
            connector._metadata_exchange(sock, INSTANCE_URI, False)  # type: ignore[arg-type]
    assert all(size <= _MDX_RECV_CHUNK_SIZE for size in sock.recv_sizes[1:])


def test_metadata_exchange_error_response(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
) -> None:
    """A non-OK MetadataExchangeResponse raises ValueError with the server error."""
    payload = connectorspb.MetadataExchangeResponse(
        response_code=connectorspb.MetadataExchangeResponse.ERROR,
        error="IAM check failed",
    ).SerializeToString()
    sock = _FakeMdxSocket([struct.pack(">I", len(payload)) + payload])
    with Connector(credentials) as connector:
        connector._client = fake_client
        with pytest.raises(
            ValueError,
            match="Metadata Exchange request has failed with error: IAM check failed",
        ):
            connector._metadata_exchange(sock, INSTANCE_URI, False)  # type: ignore[arg-type]


INSTANCE_URI_2 = (
    "projects/test-project/locations/test-region-2"
    "/clusters/test-cluster-2/instances/test-instance-2"
)
# Allows the instances of FakeAlloyDBClient.
TEST_ALLOWED_TARGETS = ("projects/test-project",)


def _dns_connector(
    credentials: FakeCredentials,
    client: FakeAlloyDBClient,
    **kwargs: Any,
) -> Connector:
    """A Connector whose DNS resolver finds a TXT record holding INSTANCE_URI
    for any DNS name."""
    kwargs.setdefault("enable_builtin_telemetry", False)
    kwargs.setdefault("dns_allowed_targets", TEST_ALLOWED_TARGETS)
    connector = Connector(credentials, resolver=FakeDnsResolver, **kwargs)
    connector._client = client
    connector._resolver.records = [INSTANCE_URI]
    return connector


def _capturing_connect(sockets: list) -> Callable[..., object]:
    """Stands in for a database driver, which keeps the socket it is given for
    the life of the connection."""

    def connect(sock: object, **kwargs: object) -> object:
        sockets.append(sock)
        return object()

    return connect


def _eventually(predicate: Callable[[], bool], timeout: float = 5) -> bool:
    """Reports whether predicate becomes true within the timeout."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.001)
    return True


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_dns_name(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """With dns_allowed_targets, connect accepts a DNS name (e.g. a write
    endpoint), connects to the instance its TXT record holds, and verifies the
    server certificate against the DNS name."""
    sockets: list = []
    with _dns_connector(credentials, fake_client) as connector:
        with patch(
            "google.cloud.alloydbconnector.pg8000.connect", _capturing_connect(sockets)
        ):
            # equivalent spellings of the DNS name (trailing dot, uppercase)
            for name in [
                WRITE_ENDPOINT,
                WRITE_ENDPOINT + ".",
                "MY-ENDPOINT.Global.AlloyDB-PSA.goog",
            ]:
                connector.connect(name, "pg8000", user="u", password="p", db="d")
        # all share one connection info cache, keyed by the instance
        assert list(connector._cache) == [INSTANCE_URI]
    assert [sock.server_hostname for sock in sockets] == [WRITE_ENDPOINT] * 3
    for sock in sockets:
        sock.close()


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_dns_resolver_accepts_instance_uri(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A Connector with dns_allowed_targets still accepts an instance URI,
    without a DNS lookup, and verifies the server certificate against the IP
    address of the instance."""
    sockets: list = []
    with _dns_connector(credentials, fake_client) as connector:
        with patch(
            "google.cloud.alloydbconnector.pg8000.connect", _capturing_connect(sockets)
        ):
            connector.connect(INSTANCE_URI, "pg8000", user="u", password="p", db="d")
        assert connector._resolver.lookups == []
        # only connections made through a DNS name are watched
        assert connector._dns_watcher._conns == {}
    assert sockets[0].server_hostname == "127.0.0.1"
    sockets[0].close()


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_dns_name_requires_matching_certificate(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """The server certificate does not carry this DNS name, so the TLS
    handshake must fail even though the certificate is valid for the IP
    address being connected to."""
    with _dns_connector(credentials, fake_client) as connector:
        with pytest.raises(ssl.SSLCertVerificationError):
            connector.connect(
                "other-endpoint.global.alloydb-psa.goog",
                "pg8000",
                user="u",
                password="p",
                db="d",
            )


def test_connect_with_dns_name_requires_dns_resolver(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """Without dns_allowed_targets, a DNS name is rejected like any other
    malformed instance URI."""
    with Connector(credentials) as connector:
        connector._client = fake_client
        with pytest.raises(ValueError, match="Arg `instance_uri` must have format"):
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")


def test_connect_with_dns_name_lookup_failure(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    with _dns_connector(credentials, fake_client) as connector:
        connector._resolver.error = OSError("dns down")
        with pytest.raises(DnsResolutionError, match="dns down"):
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
        assert connector._cache == {}


def test_connect_with_dns_resolver_rejects_invalid_name(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    with _dns_connector(credentials, fake_client) as connector:
        with pytest.raises(ValueError, match="or be a valid DNS domain name"):
            connector.connect("not a domain", "pg8000", user="u", password="p", db="d")


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_dns_name_records_metrics_for_the_instance(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """Metrics are keyed by the instance, however the caller addressed it. A
    DNS name that fails to resolve has no instance to report against."""
    connector = _dns_connector(credentials, fake_client)
    connector._enable_builtin_telemetry = True
    mr = _RecordingMetricRecorder()
    connector._metric_recorders[INSTANCE_URI] = mr
    with connector:
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
        assert mr.dial_statuses == [DIAL_SUCCESS]
        assert len(mr.latencies) == 1

        connector._resolver.error = OSError("dns down")
        with pytest.raises(DnsResolutionError):
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
        assert mr.dial_statuses == [DIAL_SUCCESS]


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_dns_name_latency_includes_dns_lookup(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """Like the Go connector, dial latency includes the time taken to resolve
    the DNS name."""

    class SlowDnsResolver(FakeDnsResolver):
        async def _lookup_txt(self, domain_name: str) -> list[str]:
            await asyncio.sleep(0.2)
            return await super()._lookup_txt(domain_name)

    connector = Connector(
        credentials,
        resolver=SlowDnsResolver,
        dns_allowed_targets=TEST_ALLOWED_TARGETS,
    )
    connector._client = fake_client
    connector._resolver.records = [INSTANCE_URI]
    connector._enable_builtin_telemetry = True
    mr = _RecordingMetricRecorder()
    connector._metric_recorders[INSTANCE_URI] = mr
    with connector:
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            # Fetch the connection info first, so that the DNS lookup is the
            # only slow part of the second dial.
            connector.connect(INSTANCE_URI, "pg8000", user="u", password="p", db="d")
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
    _, latency_ms = mr.latencies
    assert latency_ms >= 150


@contextmanager
def _recording_shutdowns() -> Iterator[list]:
    """Records the sockets whose TCP connection is shut down."""
    shut_down: list = []
    tcp_shutdown = socket.socket.shutdown

    def shutdown(self: socket.socket, how: int) -> None:
        shut_down.append(self)
        tcp_shutdown(self, how)

    with patch.object(socket.socket, "shutdown", shutdown):
        yield shut_down


@pytest.mark.usefixtures("proxy_server")
def test_dns_name_change_closes_connections(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """When the TXT record of a DNS name points to a different instance, e.g.
    after a switchover, the connections made through the name to the old
    instance are ended, so that connection pools reconnect to the new
    instance."""
    sockets: list = []
    with _recording_shutdowns() as shut_down:
        with _dns_connector(
            credentials, fake_client, failover_period=0.01
        ) as connector:
            with patch(
                "google.cloud.alloydbconnector.pg8000.connect",
                _capturing_connect(sockets),
            ):
                connector.connect(
                    WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
                )
                # Removing the connection info cache (e.g. after a refresh
                # error) must not detach earlier connections from the DNS
                # name.
                asyncio.run_coroutine_threadsafe(
                    connector._remove_cached(INSTANCE_URI), connector._loop
                ).result()
                connector.connect(
                    WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
                )

                connector._resolver.records = [INSTANCE_URI_2]
                connector.connect(
                    WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
                )

            old_sock, old_sock_2, new_sock = sockets
            assert _eventually(
                lambda: old_sock in shut_down and old_sock_2 in shut_down
            )
            assert new_sock not in shut_down
            # The driver owns the sockets and may be using them on another
            # thread, so their connections are shut down and the sockets are
            # left for the driver to close.
            assert old_sock.fileno() != -1
            assert old_sock_2.fileno() != -1
            # only the connection to the new instance is still watched
            tracked = connector._dns_watcher._conns[WRITE_ENDPOINT]
            assert [ref() for ref, _ in tracked] == [new_sock]
    for sock in sockets:
        sock.close()


@pytest.mark.usefixtures("proxy_server")
def test_dns_name_change_records_closed_connection(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A connection ended because its DNS name moved is recorded as closed
    right away, so that open_connections does not keep counting it while the
    driver has yet to close the socket."""
    sockets: list = []
    connector = _dns_connector(credentials, fake_client, failover_period=0.01)
    connector._enable_builtin_telemetry = True
    mr = _RecordingMetricRecorder()
    connector._metric_recorders[INSTANCE_URI] = mr
    with connector:
        with patch(
            "google.cloud.alloydbconnector.pg8000.connect", _capturing_connect(sockets)
        ):
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
        (sock,) = sockets
        assert isinstance(sock, InstrumentedSocket)
        assert mr.open_calls == 1
        assert mr.closed_calls == 0

        connector._resolver.records = [INSTANCE_URI_2]

        assert _eventually(lambda: mr.closed_calls == 1)
        # the driver closing the socket later is not recorded a second time
        sock.close()
        assert mr.closed_calls == 1
        assert sock.fileno() == -1


@pytest.mark.usefixtures("proxy_server")
def test_dns_name_is_not_looked_up_once_its_connections_are_closed(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A connection that the driver has closed needs no more watching. With
    none left, the DNS name is not looked up any more."""
    sockets: list = []
    with _dns_connector(credentials, fake_client, failover_period=0.01) as connector:
        with patch(
            "google.cloud.alloydbconnector.pg8000.connect", _capturing_connect(sockets)
        ):
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
        watcher = connector._dns_watcher
        assert WRITE_ENDPOINT in watcher._conns

        sockets[0].close()

        assert _eventually(lambda: watcher._conns == {})
        lookups = len(connector._resolver.lookups)
        time.sleep(0.05)
        assert len(connector._resolver.lookups) == lookups


@pytest.mark.usefixtures("proxy_server")
def test_failover_period_of_zero_disables_dns_name_checks(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    sockets: list = []
    with _dns_connector(credentials, fake_client, failover_period=0) as connector:
        with patch(
            "google.cloud.alloydbconnector.pg8000.connect", _capturing_connect(sockets)
        ):
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
        assert connector._dns_watcher._conns == {}
        assert connector._dns_watcher._task is None
    sockets[0].close()


@pytest.mark.parametrize("failover_period", [-1, float("nan")])
def test_Connector_init_invalid_failover_period(
    credentials: FakeCredentials, failover_period: float
) -> None:
    threads = threading.active_count()
    with pytest.raises(ValueError) as exc_info:
        Connector(credentials, failover_period=failover_period)
    assert exc_info.value.args[0] == (
        "Arg `failover_period` must be a non-negative number of seconds, "
        f"got {failover_period}."
    )
    # the background thread of the connector was not started
    assert threading.active_count() <= threads


def test_Connector_init_rejects_resolver_instance(
    credentials: FakeCredentials,
) -> None:
    """The resolver is given as a class. An instance, which is an easy
    mistake to make, is rejected with an explanation, before the background
    thread of the connector is started."""
    threads = threading.active_count()
    with pytest.raises(TypeError, match="must be a resolver class"):
        Connector(credentials, resolver=DnsResolver())  # type: ignore[arg-type]
    assert threading.active_count() <= threads


def test_dns_allowed_targets_selects_resolver(
    credentials: FakeCredentials,
) -> None:
    """Without dns_allowed_targets, Connector uses DefaultResolver. With
    dns_allowed_targets, it selects DnsResolver automatically and also accepts
    an explicit resolver=DnsResolver."""
    with Connector(credentials) as default_conn:
        assert isinstance(default_conn._resolver, DefaultResolver)

    with Connector(credentials, resolver=DefaultResolver) as explicit_default:
        assert isinstance(explicit_default._resolver, DefaultResolver)

    for kwargs in [
        {"dns_allowed_targets": TEST_ALLOWED_TARGETS},
        {"dns_allowed_targets": iter(TEST_ALLOWED_TARGETS)},
        {"resolver": DnsResolver, "dns_allowed_targets": TEST_ALLOWED_TARGETS},
    ]:
        with Connector(credentials, **kwargs) as dns_conn:
            assert isinstance(dns_conn._resolver, DnsResolver)
            assert dns_conn._resolver._allowlist.allows(INSTANCE_URI)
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
            {"dns_allowed_targets": ["projects/test-project", "my-project"]},
            ValueError,
            "Invalid allowed target",
        ),
        (
            {"dns_allowed_targets": ""},
            TypeError,
            "Allowed targets must be an iterable of target URI strings",
        ),
        (
            {"dns_allowed_targets": "projects/test-project"},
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
def test_Connector_init_invalid_dns_allowed_targets(
    credentials: FakeCredentials,
    kwargs: dict[str, Any],
    exc_type: type[Exception],
    match: str,
) -> None:
    """Invalid dns_allowed_targets combinations are rejected before the
    background thread of the connector is started."""
    threads = threading.active_count()
    with pytest.raises(exc_type, match=match):
        Connector(credentials, **kwargs)
    assert threading.active_count() <= threads


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_dns_name_to_disallowed_target_errors(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """When a DNS name's TXT record points to an instance outside the allowed
    targets, connect fails, the watcher keeps connections to the allowed
    instance open, and direct instance URIs remain unrestricted."""
    sockets: list = []
    allowed_cluster = (
        "projects/test-project/locations/test-region/clusters/test-cluster"
    )
    with _recording_shutdowns() as shut_down:
        with _dns_connector(
            credentials,
            fake_client,
            failover_period=0.005,
            dns_allowed_targets=[allowed_cluster],
        ) as connector:
            with patch(
                "google.cloud.alloydbconnector.pg8000.connect",
                _capturing_connect(sockets),
            ):
                connector.connect(
                    WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
                )
                connector._resolver.records = [INSTANCE_URI_2]
                with pytest.raises(
                    DnsResolutionError, match="which is not an allowed target"
                ):
                    connector.connect(
                        WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
                    )
                assert INSTANCE_URI_2 not in connector._cache
                lookups_before = len(connector._resolver.lookups)
                assert _eventually(
                    lambda: len(connector._resolver.lookups) >= lookups_before + 3
                )
                assert shut_down == []
                # Direct instance URIs are not restricted by dns_allowed_targets.
                connector.connect(
                    INSTANCE_URI_2, "pg8000", user="u", password="p", db="d"
                )
    assert len(sockets) == 2
    for sock in sockets:
        sock.close()


@pytest.mark.usefixtures("proxy_server")
def test_connect_with_metadata_exchange_override(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A subclass that overrides metadata_exchange with the signature it had
    before it took a server name keeps working for instance URIs."""

    class LegacyConnector(Connector):
        def metadata_exchange(  # type: ignore[override]
            self,
            instance_uri: str,
            ip_address: str,
            ctx: ssl.SSLContext,
            enable_iam_auth: bool,
        ) -> ssl.SSLSocket:
            return super().metadata_exchange(
                instance_uri, ip_address, ctx, enable_iam_auth
            )

    with LegacyConnector(credentials) as connector:
        connector._client = fake_client
        with patch("google.cloud.alloydbconnector.pg8000.connect") as mock_connect:
            mock_connect.return_value = True
            connection = connector.connect(
                INSTANCE_URI, "pg8000", user="u", password="p", db="d"
            )
    assert connection is True


@pytest.mark.usefixtures("proxy_server")
def test_close_stops_dns_name_checks_and_keeps_connections_open(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    sockets: list = []
    with _recording_shutdowns() as shut_down:
        connector = _dns_connector(credentials, fake_client, failover_period=0.01)
        with patch(
            "google.cloud.alloydbconnector.pg8000.connect", _capturing_connect(sockets)
        ):
            connector.connect(WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d")
        task = connector._dns_watcher._task
        assert task is not None and not task.done()

        connector.close()

        assert task.done()
        assert shut_down == []
    sockets[0].close()


class _BlockingDnsResolver(FakeDnsResolver):
    """A DnsResolver whose lookups do not return until they are cancelled."""

    def __init__(self, allowed_targets: Iterable[str] = ()) -> None:
        super().__init__(allowed_targets)
        # set once a lookup is in progress
        self.started = Event()
        # whether a lookup that is cancelled returns its records anyway
        self.ignore_cancellation = False
        # while set, a lookup that is cancelled does not end
        self.stuck = Event()

    async def _lookup_txt(self, domain_name: str) -> list[str]:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # like a real lookup, clean up before giving in to the cancellation
            await asyncio.sleep(0.05)
            while self.stuck.is_set():
                await asyncio.sleep(0.001)
            if not self.ignore_cancellation:
                raise
        return await super()._lookup_txt(domain_name)


def _blocked_connect(
    credentials: FakeCredentials, client: FakeAlloyDBClient
) -> tuple[Connector, Thread, list]:
    """Starts a connect through a DNS name on another thread, and waits until
    it is looking up the name, which blocks. Returns the connector, the
    thread, and a list that receives the connection or the error that the
    connect ends with."""
    connector = Connector(
        credentials,
        resolver=_BlockingDnsResolver,
        dns_allowed_targets=TEST_ALLOWED_TARGETS,
    )
    connector._client = client
    connector._resolver.records = [INSTANCE_URI]
    outcome: list = []

    def connect() -> None:
        try:
            outcome.append(
                connector.connect(
                    WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
                )
            )
        except BaseException as e:
            outcome.append(e)

    # a daemon thread, so that a connect that never returns fails its test
    # without keeping the test run from ending
    thread = Thread(target=connect, daemon=True)
    thread.start()
    assert connector._resolver.started.wait(5)
    return connector, thread, outcome


@pytest.mark.parametrize("ignore_cancellation", [False, True])
def test_close_fails_connect_that_is_looking_up_dns_name(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
    ignore_cancellation: bool,
) -> None:
    """Closing the connector stops its event loop. A connect that is waiting
    for a DNS lookup at that point must fail, rather than never return. The
    same goes for a lookup that returns although it was cancelled."""
    connector, thread, outcome = _blocked_connect(credentials, fake_client)
    connector._resolver.ignore_cancellation = ignore_cancellation

    connector.close()

    thread.join(5)
    assert not thread.is_alive()
    (error,) = outcome
    assert isinstance(error, ClosedConnectorError)
    assert error.args[0] == (
        "Connection attempt failed because the connector was closed while the "
        "instance was being resolved."
    )
    # no connection info cache was created, whose refresh nothing would stop
    assert connector._cache == {}
    assert connector._resolving == set()


def test_close_does_not_wait_for_dns_lookup_that_does_not_end(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """A lookup that is slow to give in to its cancellation must not hold up
    closing the connector, which waits for it for a limited time only."""
    connector, thread, outcome = _blocked_connect(credentials, fake_client)
    connector._resolver.stuck.set()
    try:
        with patch(
            "google.cloud.alloydbconnector.connector._CANCEL_RESOLVE_TIMEOUT", 0.01
        ):
            # close_async by itself leaves the event loop running, so that
            # the lookup can still end afterwards
            asyncio.run_coroutine_threadsafe(
                connector.close_async(), connector._loop
            ).result(2)
        assert thread.is_alive()
    finally:
        connector._resolver.stuck.clear()
        thread.join(5)
        connector.close()
    assert not thread.is_alive()
    (error,) = outcome
    assert isinstance(error, ClosedConnectorError)


def test_connect_cancelled_during_dns_lookup_stays_cancelled(
    credentials: FakeCredentials, fake_client: FakeAlloyDBClient
) -> None:
    """Only closing the connector turns the cancellation of a DNS lookup into
    a ClosedConnectorError. A connect that is cancelled for another reason
    is cancelled."""

    async def start_connect() -> asyncio.Task:
        return asyncio.create_task(
            connector.connect_async(
                WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
            )
        )

    with Connector(
        credentials,
        resolver=_BlockingDnsResolver,
        dns_allowed_targets=TEST_ALLOWED_TARGETS,
    ) as connector:
        connector._client = fake_client
        task = asyncio.run_coroutine_threadsafe(
            start_connect(), connector._loop
        ).result(5)
        assert connector._resolver.started.wait(5)

        connector._loop.call_soon_threadsafe(task.cancel)

        assert _eventually(task.done)
        assert task.cancelled()
        assert connector._resolving == set()


def test_connect_async_fails_without_dns_lookup_while_close_runs(
    credentials: FakeCredentials,
) -> None:
    """A connect queued just before close_async runs must fail immediately on
    the event loop, rather than creating a client or starting a DNS lookup
    after close_async stopped cancelling lookups."""
    close_started = Event()
    finish_close = Event()

    class SlowToCloseCache:
        async def close(self) -> None:
            close_started.set()
            while not finish_close.is_set():
                await asyncio.sleep(0.001)

    connector = Connector(
        credentials,
        resolver=_BlockingDnsResolver,
        dns_allowed_targets=TEST_ALLOWED_TARGETS,
    )
    connector._cache[INSTANCE_URI] = SlowToCloseCache()  # type: ignore[assignment]
    close_future = asyncio.run_coroutine_threadsafe(
        connector.close_async(), connector._loop
    )
    try:
        assert close_started.wait(5)
        with pytest.raises(ClosedConnectorError) as exc_info:
            asyncio.run_coroutine_threadsafe(
                connector.connect_async(
                    WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
                ),
                connector._loop,
            ).result(2)
        assert (
            exc_info.value.args[0]
            == "Connection attempt failed because the connector has already been closed."
        )
        assert connector._client is None
        assert connector._resolver.lookups == []
        assert connector._resolving == set()
    finally:
        finish_close.set()
        close_future.result(5)
        connector.close()


@pytest.mark.parametrize("ignore_cancellation", [False, True])
def test_close_uncancels_connect_async_task_during_dns_lookup(
    credentials: FakeCredentials,
    fake_client: FakeAlloyDBClient,
    ignore_cancellation: bool,
) -> None:
    """Converting close_async's cancellation into ClosedConnectorError must
    not leave a pending cancellation count on the caller's task, even when
    close_async is called twice concurrently."""
    connector = Connector(
        credentials,
        resolver=_BlockingDnsResolver,
        dns_allowed_targets=TEST_ALLOWED_TARGETS,
    )
    connector._client = fake_client
    connector._resolver.records = [INSTANCE_URI]
    connector._resolver.ignore_cancellation = ignore_cancellation

    async def run() -> tuple[int, bool]:
        task = asyncio.current_task()
        assert task is not None
        try:
            await connector.connect_async(
                WRITE_ENDPOINT, "pg8000", user="u", password="p", db="d"
            )
        except ClosedConnectorError:
            return task.cancelling(), True
        return task.cancelling(), False

    try:
        future = asyncio.run_coroutine_threadsafe(run(), connector._loop)
        assert connector._resolver.started.wait(5)

        close_1 = asyncio.run_coroutine_threadsafe(
            connector.close_async(), connector._loop
        )
        close_2 = asyncio.run_coroutine_threadsafe(
            connector.close_async(), connector._loop
        )
        close_1.result(5)
        close_2.result(5)
        cancelling, raised = future.result(5)
        assert raised is True
        assert cancelling == 0
    finally:
        connector.close()


async def test_shutdown_socket_keeps_tls_state(
    tls_server: FakeTLSServer, conn_info: ConnectionInfo
) -> None:
    """A driver may be writing to the socket on another thread while its
    connection is shut down. An SSLSocket that has dropped its TLS state
    sends what it is given unencrypted, so the TLS state must stay: a write
    then fails, because the TCP connection underneath is shut down."""
    tls_server.keep_open = True
    context = await conn_info.create_ssl_context()

    def connect() -> ssl.SSLSocket:
        return context.wrap_socket(
            socket.create_connection(("127.0.0.1", tls_server.port)),
            server_hostname="127.0.0.1",
        )

    # The server runs on the event loop of the test, which the client must
    # therefore not block. Keep the peer open so shutdown() runs on a live
    # connection rather than racing a peer close (which returns ENOTCONN on
    # macOS).
    sock = await asyncio.to_thread(connect)
    try:
        assert isinstance(sock, ssl.SSLSocket)
        with _recording_shutdowns() as shut_down:
            _shutdown_socket(sock)

        assert shut_down == [sock]
        assert sock._sslobj is not None
        with pytest.raises(OSError):
            sock.sendall(b"query")
    finally:
        sock.close()


def test_shutdown_socket_leaves_socket_open() -> None:
    """The driver that owns the socket may be using it on another thread,
    inside the TLS library. Closing the socket here would free its file
    descriptor for reuse while that thread can still write to it."""
    sock, peer = socket.socketpair()
    try:
        _shutdown_socket(sock)

        assert sock.fileno() != -1
        # the other end sees the connection close
        peer.settimeout(5)
        assert peer.recv(1) == b""
    finally:
        sock.close()
        peer.close()


async def test_shutdown_socket_ends_blocked_read_of_tls_socket(
    tls_server: FakeTLSServer, conn_info: ConnectionInfo
) -> None:
    """A driver that is waiting for the instance to answer is blocked reading
    from the socket, inside the TLS library. Shutting down the connection
    ends that read, and leaves the socket for the driver to close."""
    tls_server.keep_open = True
    context = await conn_info.create_ssl_context()

    def connect() -> ssl.SSLSocket:
        return context.wrap_socket(
            socket.create_connection(("127.0.0.1", tls_server.port)),
            server_hostname="127.0.0.1",
        )

    # The server runs on the event loop of the test, which the client must
    # therefore not block.
    sock = await asyncio.to_thread(connect)
    outcome: list = []

    def read() -> None:
        try:
            outcome.append(sock.recv(1))
        except OSError as e:
            outcome.append(e)

    reader = Thread(target=read, daemon=True)
    reader.start()
    try:
        # let the read block: the server sends nothing
        await asyncio.sleep(0.1)
        assert reader.is_alive()

        _shutdown_socket(sock)

        await asyncio.to_thread(reader.join, 5)
        assert not reader.is_alive()
        # The read reports the end of the connection, or the error that the
        # TLS library ran into when it tried to answer it.
        (result,) = outcome
        assert result == b"" or isinstance(result, OSError)
        assert sock.fileno() != -1
    finally:
        # ends the read if the test did not
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()


def test_shutdown_socket_ends_connection_with_open_file_object() -> None:
    """pg8000 reads and writes through a file object made from the socket.
    Its next write must fail."""
    sock, peer = socket.socketpair()
    try:
        file = sock.makefile("rwb")

        _shutdown_socket(sock)

        peer.settimeout(5)
        assert peer.recv(1) == b""
        with pytest.raises(OSError):
            file.write(b"query")
            file.flush()
    finally:
        sock.close()
        peer.close()


def test_shutdown_socket_ends_psycopg_proxy() -> None:
    """psycopg is connected through two threads that copy between a local
    socket and the socket to the instance. Once the connection to the
    instance is shut down, both threads end and close both sockets, so that
    psycopg sees its connection close."""
    remote, instance_end = socket.socketpair()
    local, psycopg_end = socket.socketpair()
    instance_end.settimeout(5)
    psycopg_end.settimeout(5)
    proxy = Thread(target=_psycopg_proxy, args=(local, remote), daemon=True)
    proxy.start()
    try:
        # the proxy copies in both directions
        psycopg_end.sendall(b"query")
        assert instance_end.recv(5) == b"query"
        instance_end.sendall(b"rows")
        assert psycopg_end.recv(4) == b"rows"

        _shutdown_socket(remote)

        # the instance sees the connection close, and closes its end
        assert instance_end.recv(1) == b""
        instance_end.close()
        assert psycopg_end.recv(1) == b""
        proxy.join(5)
        assert not proxy.is_alive()
        # the proxy, which owns the sockets, has closed them
        assert remote.fileno() == -1
        assert local.fileno() == -1
    finally:
        instance_end.close()
        psycopg_end.close()


def test_shutdown_socket_records_closed_connection() -> None:
    """The driver may not close the socket for a long time, e.g. when the
    connection sits unused in a pool, so the closed connection is recorded
    when its connection is shut down."""
    sock, peer = socket.socketpair()
    try:
        mr = _RecordingMetricRecorder()
        instrumented_sock = InstrumentedSocket(sock, mr, TelemetryAttributes())
        instrumented_sock.record_open_connection()

        _shutdown_socket(instrumented_sock)

        assert mr.closed_calls == 1
        assert sock.fileno() != -1
        peer.settimeout(5)
        assert peer.recv(1) == b""
        # the driver closing the socket later is not recorded a second time
        instrumented_sock.close()
        assert mr.closed_calls == 1
        assert sock.fileno() == -1
    finally:
        peer.close()


def test_shutdown_socket_tolerates_closed_socket() -> None:
    """The driver may have closed the socket by the time its connection is
    shut down."""
    sock, peer = socket.socketpair()
    peer.close()
    sock.close()

    _shutdown_socket(sock)

    assert sock.fileno() == -1


def test_shutdown_socket_shuts_down_socket_like_object() -> None:
    sock = MagicMock()

    _shutdown_socket(sock)

    sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    sock.close.assert_not_called()
