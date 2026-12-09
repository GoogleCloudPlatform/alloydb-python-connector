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

from __future__ import annotations

import asyncio
import logging
import ssl
import sys
import time
from types import TracebackType
from typing import TYPE_CHECKING
from typing import Any
from typing import Iterable
from typing import Optional

import google.auth
from google.auth.credentials import Scoped
from google.auth.credentials import with_scopes_if_required
import google.auth.transport.requests
import google.cloud.alloydbconnector.asyncpg as asyncpg
from google.cloud.alloydbconnector.client import AlloyDBClient
from google.cloud.alloydbconnector.dns_watcher import DnsWatcher
from google.cloud.alloydbconnector.enums import IPTypes
from google.cloud.alloydbconnector.enums import RefreshStrategy
from google.cloud.alloydbconnector.exceptions import ClosedConnectorError
from google.cloud.alloydbconnector.instance import RefreshAheadCache
from google.cloud.alloydbconnector.lazy import LazyRefreshCache
from google.cloud.alloydbconnector.resolver import DefaultResolver
from google.cloud.alloydbconnector.resolver import DnsResolver
from google.cloud.alloydbconnector.resolver import _build_resolver
from google.cloud.alloydbconnector.telemetry import DIAL_CACHE_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_SUCCESS
from google.cloud.alloydbconnector.telemetry import DIAL_TCP_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_TLS_ERROR
from google.cloud.alloydbconnector.telemetry import DIAL_USER_ERROR
from google.cloud.alloydbconnector.telemetry import REFRESH_AHEAD_TYPE
from google.cloud.alloydbconnector.telemetry import REFRESH_LAZY_TYPE
from google.cloud.alloydbconnector.telemetry import TelemetryAttributes
from google.cloud.alloydbconnector.telemetry import _TelemetryMixin
from google.cloud.alloydbconnector.types import CacheTypes
from google.cloud.alloydbconnector.utils import _DEFAULT_UNIVERSE_DOMAIN
from google.cloud.alloydbconnector.utils import _resolve_universe_domain
from google.cloud.alloydbconnector.utils import _validate_universe_domain
from google.cloud.alloydbconnector.utils import generate_keys
from google.cloud.alloydbconnector.utils import strip_http_prefix

if TYPE_CHECKING:
    from google.auth.credentials import Credentials

logger = logging.getLogger(name=__name__)

_DEFAULT_ALLOYDB_API_ENDPOINT = "alloydb.googleapis.com"
_ALLOYDB_HOST_TEMPLATE = "alloydb.{universe_domain}"
_CLOSED_WHILE_RESOLVING = (
    "Connection attempt failed because the connector was closed while the "
    "instance was being resolved."
)


def _terminate(conn: Any) -> None:
    """Close an asyncpg connection without waiting for pending data."""
    conn.terminate()


def _is_closed(conn: Any) -> bool:
    """Report whether an asyncpg connection is closed."""
    closed: bool = conn.is_closed()
    return closed


def _is_server_rejection(e: Exception) -> bool:
    """Report whether the driver failed because the server rejected the
    connection, rather than because the network path failed.

    asyncpg is looked up in sys.modules rather than imported: it is an
    optional dependency, and by the time a connect attempt has failed it has
    necessarily been imported already.
    """
    asyncpg_module = sys.modules.get("asyncpg")
    if asyncpg_module is None:
        return False
    return isinstance(e, asyncpg_module.PostgresError)


class AsyncConnector(_TelemetryMixin):
    """A class to configure and create connections to Cloud SQL instances
    asynchronously.

    Args:
        credentials (google.auth.credentials.Credentials):
            A credentials object created from the google-auth Python library.
            If not specified, Application Default Credentials are used.
            These are the credentials used for authenticating with the AlloyDB
            Admin API.
        db_credentials (google.auth.credentials.Credentials):
            A credentials object created from the google-auth Python library.
            This is only used when Auto IAM AuthN is enabled. If specified,
            the credential's scope should be
            "https://www.googleapis.com/auth/alloydb.login". If not specified,
            the credentials used for authenticating with the AlloyDB Admin API
            will also be used to authenticate with the DB, down-scoped to
            "https://www.googleapis.com/auth/alloydb.login" when supported by
            the credential type. User credentials (for example, from
            ``gcloud auth application-default login``) cannot be re-scoped and
            keep their original scopes; pass ``db_credentials`` explicitly
            (for example, impersonated service account credentials scoped to
            "https://www.googleapis.com/auth/alloydb.login") if you need a
            narrower token.
        quota_project (str): The Project ID for an existing Google Cloud
            project. The project specified is used for quota and
            billing purposes.
            Defaults to None, picking up project from environment.
        alloydb_api_endpoint (str): Base URL to use when calling
            the AlloyDB API endpoint. Defaults to "alloydb.googleapis.com",
            this argument should only be used in development.
        universe_domain (str): The universe domain for AlloyDB API calls.
            If not specified, falls back to the
            ``GOOGLE_CLOUD_UNIVERSE_DOMAIN`` environment variable, and then
            to ``"googleapis.com"``.
        enable_iam_auth (bool): Enables automatic IAM database authentication.
        ip_type (str | IPTypes): Default IP type for all AlloyDB connections.
            Defaults to IPTypes.PRIVATE ("PRIVATE") for private IP connections.
        refresh_strategy (str | RefreshStrategy): The default refresh strategy
            used to refresh SSL/TLS cert and instance metadata. Can be one
            of the following: RefreshStrategy.LAZY ("LAZY") or
            RefreshStrategy.BACKGROUND ("BACKGROUND").
            Default: RefreshStrategy.BACKGROUND
        enable_builtin_telemetry (bool): Enable built-in telemetry that
            reports on the connector's internal operations to the
            alloydb.googleapis.com/client/connector system metric prefix.
            These metrics help AlloyDB improve performance and identify
            client connectivity problems. Presently, these metrics aren't
            public, but will be made public in the future. Set to False to
            disable the internal metric export, which is useful in
            environments where outbound metric exporting is restricted.
            Default: True.
        resolver (type[DefaultResolver] | type[DnsResolver] | None): The class
            used to resolve the instance passed to connect. Defaults to None,
            which selects DnsResolver when dns_allowed_targets is provided and
            DefaultResolver otherwise. Passing DnsResolver requires at least
            one target in dns_allowed_targets.
            Default: None
        failover_period (float): The time in seconds between checks of the
            TXT record of each DNS name passed to connect (see
            dns_allowed_targets). When the record points to a different
            instance, for example after a switchover or failover, the
            connections made through that name are closed so that connection
            pools reconnect to the new instance. A period of 0 disables the
            check. Has no effect without dns_allowed_targets.
            Default: 30
        dns_allowed_targets (Iterable[str] | None): Enables connecting through
            a DNS name (such as an AlloyDB write endpoint whose TXT record
            holds an instance URI) in addition to an instance URI, and limits
            the instances that a DNS name may resolve to. Each target is a
            project URI (projects/<PROJECT>), a cluster URI
            (projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>), or an
            instance URI
            (projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>/instances/<INSTANCE>).
            AlloyDB write endpoint TXT records name the project by its number
            (e.g. projects/123456789/...), not its ID, and targets are
            compared exactly, so they must also use the project number.
            The server certificate of the instance is verified against the DNS
            name. Instance URIs passed directly to connect are not restricted.
            Raises ValueError if empty or if any target is malformed.
            Default: None
    """

    def __init__(
        self,
        credentials: Optional[Credentials] = None,
        db_credentials: Optional[Credentials] = None,
        quota_project: Optional[str] = None,
        alloydb_api_endpoint: str = "alloydb.googleapis.com",
        enable_iam_auth: bool = False,
        ip_type: str | IPTypes = IPTypes.PRIVATE,
        user_agent: Optional[str] = None,
        refresh_strategy: str | RefreshStrategy = RefreshStrategy.BACKGROUND,
        universe_domain: Optional[str] = None,
        enable_builtin_telemetry: bool = True,
        resolver: Optional[type[DefaultResolver] | type[DnsResolver]] = None,
        failover_period: float = 30,
        dns_allowed_targets: Optional[Iterable[str]] = None,
    ) -> None:
        if not failover_period >= 0:
            raise ValueError(
                "Arg `failover_period` must be a non-negative number of "
                f"seconds, got {failover_period}."
            )
        self._resolver = _build_resolver(resolver, dns_allowed_targets)
        self._cache: dict[str, CacheTypes] = {}
        # initialize default params
        self._quota_project = quota_project
        self._enable_iam_auth = enable_iam_auth
        # if ip_type is str, convert to IPTypes enum
        if isinstance(ip_type, str):
            ip_type = IPTypes(ip_type.upper())
        self._ip_type = ip_type
        # if refresh_strategy is str, convert to RefreshStrategy enum
        if isinstance(refresh_strategy, str):
            refresh_strategy = RefreshStrategy(refresh_strategy.upper())
        self._refresh_strategy = refresh_strategy
        self._user_agent = user_agent
        self._universe_domain: Optional[str] = _resolve_universe_domain(universe_domain)
        # construct service endpoint for AlloyDB API calls
        # if user has not overridden the endpoint, build it from universe domain
        if alloydb_api_endpoint == _DEFAULT_ALLOYDB_API_ENDPOINT:
            self._alloydb_api_endpoint = _ALLOYDB_HOST_TEMPLATE.format(
                universe_domain=self.universe_domain
            )
        else:
            # user explicitly provided a custom endpoint, use it as-is
            self._alloydb_api_endpoint = strip_http_prefix(alloydb_api_endpoint)
        # initialize credentials for authenticating with AlloyDB Admin API
        scopes = ["https://www.googleapis.com/auth/cloud-platform"]
        if credentials:
            self._credentials = with_scopes_if_required(credentials, scopes=scopes)
        # otherwise use application default credentials
        else:
            self._credentials, _ = google.auth.default(scopes=scopes)

        # validate that the universe domain of the credentials matches the
        # universe domain of the service endpoint
        _validate_universe_domain(self.universe_domain, self._credentials)

        # initialize credentials for authenticating with the DB
        if db_credentials:
            self._db_credentials = db_credentials
        # otherwise use the same credentials as the one for authenticating with
        # AlloyDB Admin API
        else:
            scopes = ["https://www.googleapis.com/auth/alloydb.login"]
            if credentials:
                # caller handed us an object, so there is no ADC to re-resolve
                self._db_credentials = (
                    credentials.with_scopes(scopes=scopes)
                    if isinstance(credentials, Scoped)
                    else credentials
                )
            else:
                # let google-auth resolve ADC at the narrower scope
                self._db_credentials, _ = google.auth.default(scopes=scopes)

        # validate that the universe domain of the DB credentials matches the
        # universe domain of the service endpoint
        _validate_universe_domain(
            self.universe_domain, self._db_credentials, "db_credentials"
        )

        # check if AsyncConnector is being initialized with event loop running
        # Otherwise we will lazy init keys
        self._keys: Optional[asyncio.Task] = None
        try:
            # Try to get the running loop before creating a task. The call here
            # will raise a RuntimeError if no loop is running. Without calling
            # get_running_loop, a direct call to create_task would also raise
            # an exception but it would leak the generate_keys coroutine. To
            # avoid leaking the coroutine, we call get_running_loop first.
            asyncio.get_running_loop()
            self._keys = asyncio.create_task(generate_keys())
        except RuntimeError:
            pass
        self._client: Optional[AlloyDBClient] = None
        self._dns_watcher = DnsWatcher(
            self._resolver, failover_period, _terminate, _is_closed
        )
        self._closed = False
        # built-in telemetry
        self._init_telemetry(
            enable_builtin_telemetry, self._credentials, self.universe_domain
        )

    @property
    def universe_domain(self) -> str:
        return self._universe_domain or _DEFAULT_UNIVERSE_DOMAIN

    async def connect(
        self,
        instance_uri: str,
        driver: str,
        **kwargs: Any,
    ) -> Any:
        """
        Asynchronously prepares and returns a database connection object.

        Starts tasks to refresh the certificates and get
        AlloyDB instance IP address. Creates a secure TLS connection
        to establish connection to AlloyDB instance.

        Args:
            instance_uri (str): The instance URI of the AlloyDB instance.
                ex. projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>/instances/<INSTANCE>
                If the AsyncConnector was created with dns_allowed_targets,
                this may also be a DNS name (such as an AlloyDB write
                endpoint) whose TXT record holds the URI of an allowed
                instance. A DNS name that cannot be resolved to an allowed
                instance raises DnsResolutionError.
            driver (str): A string representing the database driver to connect
                with. Supported drivers are asyncpg.
            **kwargs: Pass in any database driver-specific arguments needed
                to fine tune connection.

        Returns:
            connection: A DBAPI connection to the specified AlloyDB instance.
        """
        if self._closed:
            raise ClosedConnectorError(
                "Connection attempt failed because the connector has already been closed."
            )
        if self._keys is None:
            self._keys = asyncio.create_task(generate_keys())
        if self._client is None:
            # lazy init client as it has to be initialized in async context
            self._client = AlloyDBClient(
                self._alloydb_api_endpoint,
                self._quota_project,
                self._credentials,
                user_agent=self._user_agent,
                driver=driver,
                universe_domain=self.universe_domain,
            )

        enable_iam_auth = kwargs.pop("enable_iam_auth", self._enable_iam_auth)

        # Like the Go connector, dial latency includes the time taken to
        # resolve a DNS name.
        start_time = time.monotonic()
        try:
            target = await self._resolver.resolve(instance_uri)
        except Exception as e:
            logger.debug(f"['{instance_uri}']: Failed to resolve instance: {e}")
            raise
        if self._closed:
            # The connector was closed while a DNS name was being looked up.
            # Like the Go connector, the connect fails here: a connection info
            # cache created now would start a refresh that nothing stops.
            raise ClosedConnectorError(_CLOSED_WHILE_RESOLVING)
        # the DNS name the instance was resolved from, if any
        domain_name = target.domain_name
        instance_uri = target.instance_uri
        if domain_name:
            logger.debug(f"['{instance_uri}']: Resolved domain name {domain_name}")

        mr = self._metric_recorder(instance_uri)

        attrs = TelemetryAttributes(
            iam_authn=enable_iam_auth,
            cache_hit=instance_uri in self._cache,
            refresh_type=(
                REFRESH_LAZY_TYPE
                if self._refresh_strategy == RefreshStrategy.LAZY
                else REFRESH_AHEAD_TYPE
            ),
        )

        # use existing connection info if possible
        if attrs.cache_hit:
            cache = self._cache[instance_uri]
        else:
            if self._refresh_strategy == RefreshStrategy.LAZY:
                logger.debug(
                    f"['{instance_uri}']: Refresh strategy is set to lazy refresh"
                )
                cache = LazyRefreshCache(instance_uri, self._client, self._keys, mr)
            else:
                logger.debug(
                    f"['{instance_uri}']: Refresh strategy is set to background refresh"
                )
                cache = RefreshAheadCache(instance_uri, self._client, self._keys, mr)
            self._cache[instance_uri] = cache
            logger.debug(f"['{instance_uri}']: Connection info added to cache")

        connect_func = {
            "asyncpg": asyncpg.connect,
        }
        # only accept supported database drivers
        try:
            connector = connect_func[driver]
        except KeyError:
            raise ValueError(f"Driver '{driver}' is not a supported database driver.")

        # Host and ssl options come from the certificates and instance IP
        # address so we don't want the user to specify them.
        kwargs.pop("host", None)
        kwargs.pop("ssl", None)
        kwargs.pop("port", None)

        # get connection info for AlloyDB instance
        ip_type: str | IPTypes = kwargs.pop("ip_type", self._ip_type)
        # if ip_type is str, convert to IPTypes enum
        if isinstance(ip_type, str):
            ip_type = IPTypes(ip_type.upper())
        # Every exit path below sets attrs.dial_status, and the finally
        # records exactly one dial_count for the attempt. Recording per
        # except-branch instead would silently drop the count for any failure
        # that does not match one of the branches.
        try:
            try:
                conn_info = await cache.connect_info()
            except Exception:
                # with an error from the AlloyDB API call, invalidate the
                # cache and re-raise the error
                attrs.dial_status = DIAL_CACHE_ERROR
                await self._remove_cached(instance_uri)
                raise
            try:
                ip_address = conn_info.get_preferred_ip(ip_type)
            except Exception:
                # Asking for an IP type the instance does not have is a
                # caller mistake, not a failure to fetch connection info.
                attrs.dial_status = DIAL_USER_ERROR
                await self._remove_cached(instance_uri)
                raise
            logger.debug(f"['{instance_uri}']: Connecting to {ip_address}:5433")

            # callable to be used for auto IAM authn
            async def get_authentication_token() -> str:
                """Get OAuth2 access token to be used for IAM database authentication"""
                # refresh credentials if expired
                if not self._db_credentials.valid:
                    request = google.auth.transport.requests.Request()
                    await asyncio.to_thread(self._db_credentials.refresh, request)
                return self._db_credentials.token

            # if enable_iam_auth is set, use auth token as database password
            if enable_iam_auth:
                kwargs["password"] = get_authentication_token
            try:
                # Building the context is a problem with the cached connection
                # info itself, e.g. a malformed certificate, not with the
                # connection. The synchronous Connector classifies it the same
                # way.
                #
                # The private IP, public IP and PSC DNS name all appear in the
                # server certificate as SANs, so the certificate is verified
                # against the address being connected to. When connecting
                # through a DNS name (e.g. a write endpoint), the certificate
                # also carries that DNS name as a SAN, so it is verified
                # against the DNS name instead.
                #
                # The name is passed only when connecting through a DNS name,
                # so that a stand-in for ConnectionInfo that predates this
                # argument keeps working for instance URIs.
                ctx = (
                    await conn_info.create_ssl_context(domain_name)
                    if domain_name
                    else await conn_info.create_ssl_context()
                )
            except Exception:
                attrs.dial_status = DIAL_CACHE_ERROR
                await cache.force_refresh()
                raise
            try:
                conn = await connector(ip_address, ctx, **kwargs)
            except ssl.SSLError:
                attrs.dial_status = DIAL_TLS_ERROR
                await cache.force_refresh()
                raise
            except Exception as e:
                # asyncpg surfaces a single error for the whole connect. A
                # PostgresError means the server answered and rejected us
                # (bad password, missing database), which is a caller mistake
                # rather than a network failure. Everything else is treated as
                # a TCP-level error, so that tcp_error does not become a
                # catch-all that hides user errors.
                if _is_server_rejection(e):
                    attrs.dial_status = DIAL_USER_ERROR
                else:
                    attrs.dial_status = DIAL_TCP_ERROR
                await cache.force_refresh()
                raise

            attrs.dial_status = DIAL_SUCCESS
        finally:
            mr.record_dial_count(attrs)

        # record successful dial metrics
        latency_ms = (time.monotonic() - start_time) * 1000
        mr.record_dial_latency(latency_ms)
        mr.record_open_connection(attrs)
        # asyncpg calls termination listeners from Connection._cleanup, which
        # runs on both close() and terminate(). Listeners fire at most once, so
        # the open connection count is decremented exactly once per connection.
        conn.add_termination_listener(lambda _conn: mr.record_closed_connection(attrs))
        if domain_name:
            self._dns_watcher.add(domain_name, conn, instance_uri)
        return conn

    async def _remove_cached(self, instance_uri: str) -> None:
        """Stops all background refreshes and deletes the connection
        info cache from the map of caches.
        """
        logger.debug(f"['{instance_uri}']: Removing connection info from cache")
        # remove cache from stored caches and close it
        cache = self._cache.pop(instance_uri, None)
        if cache is not None:
            await cache.close()

    async def __aenter__(self) -> AsyncConnector:
        """Enter async context manager by returning Connector object"""
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        """Exit async context manager by closing Connector"""
        await self.close()

    async def close(self) -> None:
        """Helper function to cancel RefreshAheadCaches' tasks
        and close client."""
        # Set before anything is awaited, so that a connect that is looking up
        # a DNS name finds the connector closed when the lookup returns.
        self._closed = True
        # Stops checking DNS names. The connections made through them stay
        # open.
        await self._dns_watcher.stop()
        await asyncio.gather(*[cache.close() for cache in self._cache.values()])
        await self._shutdown_telemetry()
