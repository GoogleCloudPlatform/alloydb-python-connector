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
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import socket
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mocks import WRITE_ENDPOINT
from mocks import FakeInstance
from mocks import FakeTLSServer
import pytest

from google.cloud.alloydbconnector import IPTypes
from google.cloud.alloydbconnector.connection_info import ConnectionInfo
from google.cloud.alloydbconnector.connection_info import _ServerNameSSLContext
from google.cloud.alloydbconnector.exceptions import IPTypeNotFoundError


async def test_ConnectionInfo_init_(fake_instance: FakeInstance) -> None:
    """
    Test to check whether the __init__ method of ConnectionInfo
    can correctly initialize TLS context.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root_cert, intermediate_cert, ca_cert = fake_instance.get_pem_certs()
    # build client cert
    client_cert = (
        x509.CertificateBuilder()
        .subject_name(fake_instance.intermediate_cert.subject)
        .issuer_name(fake_instance.intermediate_cert.issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(minutes=10))
    )
    # sign client cert with intermediate cert
    client_cert = client_cert.sign(fake_instance.intermediate_key, hashes.SHA256())
    client_cert = client_cert.public_bytes(encoding=serialization.Encoding.PEM).decode(
        "UTF-8"
    )
    conn_info = ConnectionInfo(
        [client_cert, intermediate_cert, root_cert],
        ca_cert,
        key,
        fake_instance.ip_addrs,
        datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    context = await conn_info.create_ssl_context()
    # verify TLS requirements
    assert context.minimum_version == ssl.TLSVersion.TLSv1_3


async def test_ConnectionInfo_caches_sslcontext() -> None:
    info = ConnectionInfo(["cert"], "cert", "key".encode(), {}, datetime.now())
    # context should default to None
    assert info.context is None
    # cache a 'context'
    info.context = "context"
    # calling create_ssl_context should no-op with an existing 'context'
    await info.create_ssl_context()
    assert info.context == "context"


async def test_ConnectionInfo_server_name_sslcontext(conn_info: ConnectionInfo) -> None:
    """A context for a server name is built like the default context, and
    cached separately from it."""
    context = await conn_info.create_ssl_context(WRITE_ENDPOINT)
    assert isinstance(context, _ServerNameSSLContext)
    assert context.server_name == WRITE_ENDPOINT
    assert context.minimum_version == ssl.TLSVersion.TLSv1_3
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert await conn_info.create_ssl_context(WRITE_ENDPOINT) is context

    other_context = await conn_info.create_ssl_context("other-endpoint.example.com")
    assert other_context is not context
    assert other_context.server_name == "other-endpoint.example.com"

    # the default context is neither replaced nor a server name context
    default_context = await conn_info.create_ssl_context()
    assert type(default_context) is ssl.SSLContext
    assert conn_info.context is default_context
    assert await conn_info.create_ssl_context() is default_context


async def test_server_name_sslcontext_verifies_against_server_name(
    conn_info: ConnectionInfo, tls_server: FakeTLSServer
) -> None:
    """Connecting to an IP address through the event loop, as asyncpg does,
    makes the loop pass that IP address as the server name. The certificate
    must be verified against the server name of the context instead."""
    context = await conn_info.create_ssl_context(WRITE_ENDPOINT)
    _, writer = await asyncio.open_connection("127.0.0.1", tls_server.port, ssl=context)
    ssl_object = writer.get_extra_info("ssl_object")
    assert ssl_object.server_hostname == WRITE_ENDPOINT
    writer.close()
    assert tls_server.server_names == [WRITE_ENDPOINT]

    # The server certificate is valid for 127.0.0.1, but does not carry this
    # DNS name.
    context = await conn_info.create_ssl_context(
        "other-endpoint.global.alloydb-psa.goog"
    )
    with pytest.raises(ssl.SSLCertVerificationError):
        await asyncio.open_connection("127.0.0.1", tls_server.port, ssl=context)


async def test_server_name_sslcontext_wrap_socket(
    conn_info: ConnectionInfo, tls_server: FakeTLSServer
) -> None:
    context = await conn_info.create_ssl_context(WRITE_ENDPOINT)

    def connect() -> str:
        with socket.create_connection(("127.0.0.1", tls_server.port)) as sock:
            with context.wrap_socket(sock, server_hostname="127.0.0.1") as tls_sock:
                return tls_sock.server_hostname

    assert await asyncio.to_thread(connect) == WRITE_ENDPOINT
    assert tls_server.server_names == [WRITE_ENDPOINT]


async def test_default_sslcontext_verifies_against_address(
    conn_info: ConnectionInfo, tls_server: FakeTLSServer
) -> None:
    """The default context is unchanged: the certificate is verified against
    the address being connected to."""
    context = await conn_info.create_ssl_context()
    _, writer = await asyncio.open_connection("127.0.0.1", tls_server.port, ssl=context)
    assert writer.get_extra_info("ssl_object").server_hostname == "127.0.0.1"
    writer.close()
    # no server name is sent for an IP address
    assert tls_server.server_names in ([], [None])


@pytest.mark.parametrize(
    "ip_type, expected",
    [
        (
            IPTypes.PRIVATE,
            "127.0.0.1",
        ),
        (
            IPTypes.PUBLIC,
            "0.0.0.0",
        ),
        (
            IPTypes.PSC,
            "x.y.alloydb.goog",
        ),
    ],
)
async def test_ConnectionInfo_get_preferred_ip(ip_type: IPTypes, expected: str) -> None:
    """Test that ConnectionInfo.get_preferred_ip returns proper ip address."""
    ip_addrs = {
        "PRIVATE": "127.0.0.1",
        "PUBLIC": "0.0.0.0",
        "PSC": "x.y.alloydb.goog",
    }
    conn_info = ConnectionInfo(
        ["cert"], "cert", "key", ip_addrs, datetime.now(timezone.utc)
    )
    ip_address = conn_info.get_preferred_ip(ip_type)
    assert ip_address == expected


async def test_ConnectionInfo_get_preferred_ip_IPTypeNotFoundError_when_ip_type_not_exist() -> (
    None
):
    """Test that ConnectionInfo.get_preferred_ip throws IPTypeNotFoundError"""
    conn_info = ConnectionInfo(
        ["cert"],
        "cert",
        "key",
        {},
        datetime.now(timezone.utc),
    )
    # check error is thrown
    with pytest.raises(IPTypeNotFoundError):
        conn_info.get_preferred_ip(ip_type=IPTypes.PUBLIC)


async def test_ConnectionInfo_get_preferred_ip_IPTypeNotFoundError_when_empty_value() -> (
    None
):
    """Test that ConnectionInfo.get_preferred_ip throws IPTypeNotFoundError"""
    conn_info = ConnectionInfo(
        ["cert"],
        "cert",
        "key",
        {"PUBLIC": ""},
        datetime.now(timezone.utc),
    )
    # check error is thrown
    with pytest.raises(IPTypeNotFoundError):
        conn_info.get_preferred_ip(ip_type=IPTypes.PUBLIC)
