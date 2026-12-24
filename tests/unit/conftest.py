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
import os
import socket
import ssl
from threading import Thread
from typing import Any
from typing import AsyncIterator
from typing import Optional

from aiofiles.tempfile import TemporaryDirectory
from mocks import FakeAlloyDBClient
from mocks import FakeCredentials
from mocks import FakeInstance
from mocks import FakeTLSServer
from mocks import metadata_exchange
import pytest

from google.cloud.alloydbconnector.connection_info import ConnectionInfo
from google.cloud.alloydbconnector.utils import _write_to_file
from google.cloud.alloydbconnector.utils import generate_keys

DELAY = 1.0


@pytest.fixture
def credentials() -> FakeCredentials:
    return FakeCredentials()


@pytest.fixture(autouse=True)
def clear_universe_domain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests isolated from an ambient GOOGLE_CLOUD_UNIVERSE_DOMAIN."""
    monkeypatch.delenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", raising=False)


@pytest.fixture(autouse=True)
def no_monitoring_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests from building a real Cloud Monitoring client.

    A connector with built-in telemetry enabled builds one on its first
    dial, and each one holds a gRPC channel. Failing here exercises the same degradation path as an
    environment without monitoring access: the connector falls back to the
    null telemetry provider. Tests that exercise the exporter build a
    _TelemetryProvider directly with a fake client.
    """

    def _no_client(*args: object, **kwargs: object) -> None:
        raise RuntimeError("no Cloud Monitoring client in unit tests")

    monkeypatch.setattr("google.cloud.monitoring_v3.MetricServiceClient", _no_client)


@pytest.fixture(scope="session")
def fake_instance() -> FakeInstance:
    return FakeInstance()


@pytest.fixture
def fake_client(fake_instance: FakeInstance) -> FakeAlloyDBClient:
    return FakeAlloyDBClient(fake_instance)


async def start_proxy_server(instance: FakeInstance) -> None:
    """Run local proxy server capable of performing metadata exchange"""
    ip_address = "127.0.0.1"
    port = 5433
    # create socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # create SSL/TLS context
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        root, _, server = instance.get_pem_certs()
        # tmpdir and its contents are automatically deleted after the CA cert
        # and cert chain are loaded into the SSLcontext. The values
        # need to be written to files in order to be loaded by the SSLContext
        async with TemporaryDirectory() as tmpdir:
            _, cert_chain_filename, key_filename = await _write_to_file(
                tmpdir, server, [server, root], instance.server_key
            )
            context.load_cert_chain(cert_chain_filename, key_filename)
        # A connection that a client shut down cleanly stays in the TIME_WAIT
        # state on this port for about a minute, also after the test run ends.
        # Without this option, a test run that starts in that minute cannot
        # bind the port.
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # bind socket to AlloyDB proxy server port on localhost
        sock.bind((ip_address, port))
        # listen for incoming connections
        sock.listen(5)

        with context.wrap_socket(sock, server_side=True) as ssock:
            while True:
                try:
                    conn, _ = ssock.accept()
                except (ssl.SSLError, ConnectionError):
                    # A client that rejects the server certificate fails the
                    # handshake. Keep serving the tests that follow.
                    continue
                metadata_exchange(conn)
                conn.sendall(instance.name.encode("utf-8"))
                conn.close()


@pytest.fixture(scope="session")
def proxy_server(fake_instance: FakeInstance) -> None:
    """Run local proxy server capable of performing metadata exchange"""
    thread = Thread(
        target=asyncio.run,
        args=(
            start_proxy_server(
                fake_instance,
            ),
        ),
        daemon=True,
    )
    thread.start()
    thread.join(DELAY)  # add a delay to allow the proxy server to start


@pytest.fixture
async def conn_info(fake_instance: FakeInstance) -> ConnectionInfo:
    """Connection info with a client certificate that the fake instance
    issued."""
    keys = asyncio.create_task(generate_keys())
    return await FakeAlloyDBClient(fake_instance).get_connection_info(
        fake_instance.project,
        fake_instance.region,
        fake_instance.cluster,
        fake_instance.name,
        keys,
    )


@pytest.fixture
async def tls_server(fake_instance: FakeInstance) -> AsyncIterator[FakeTLSServer]:
    """Run a local server that presents the server certificate of the fake
    instance. It closes each connection once its TLS handshake is done, or,
    with keep_open set, once the client has ended it."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    root, _, server_cert = fake_instance.get_pem_certs()
    async with TemporaryDirectory() as tmpdir:
        _, cert_chain_filename, key_filename = await _write_to_file(
            tmpdir, server_cert, [server_cert, root], fake_instance.server_key
        )
        context.load_cert_chain(cert_chain_filename, key_filename)

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # called once the TLS handshake with a client is done
        fake_server.handshakes += 1
        if fake_server.keep_open:
            try:
                await reader.read()
            except (OSError, ssl.SSLError):
                pass
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
    fake_server = FakeTLSServer(port=server.sockets[0].getsockname()[1])

    def record_server_name(_: Any, server_name: Optional[str], __: Any) -> None:
        fake_server.server_names.append(server_name)

    context.sni_callback = record_server_name
    yield fake_server
    server.close()
    await server.wait_closed()
