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

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import logging
import ssl
from typing import TYPE_CHECKING
from typing import Optional

from aiofiles.tempfile import TemporaryDirectory

from google.cloud.alloydbconnector.exceptions import IPTypeNotFoundError
from google.cloud.alloydbconnector.utils import _write_to_file

if TYPE_CHECKING:
    import datetime
    import socket

    from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes

    from google.cloud.alloydbconnector.enums import IPTypes

logger = logging.getLogger(name=__name__)


class _ServerNameSSLContext(ssl.SSLContext):
    """An SSLContext that verifies the server certificate against a fixed
    server name, whatever address the connection is made to.

    A caller that hands the context to code it does not control (e.g. asyncpg,
    which has the event loop use the host it connects to as the server name)
    cannot choose the server name per connection. When connecting through a
    DNS name, the connection is made to the IP address of the instance, but
    the certificate must be verified against the DNS name.
    """

    # The name to verify the server certificate against.
    server_name: str = ""

    def wrap_socket(
        self,
        sock: socket.socket,
        server_side: bool = False,
        do_handshake_on_connect: bool = True,
        suppress_ragged_eofs: bool = True,
        server_hostname: str | bytes | None = None,
        session: ssl.SSLSession | None = None,
    ) -> ssl.SSLSocket:
        return super().wrap_socket(
            sock,
            server_side=server_side,
            do_handshake_on_connect=do_handshake_on_connect,
            suppress_ragged_eofs=suppress_ragged_eofs,
            server_hostname=self.server_name or server_hostname,
            session=session,
        )

    def wrap_bio(
        self,
        incoming: ssl.MemoryBIO,
        outgoing: ssl.MemoryBIO,
        server_side: bool = False,
        server_hostname: str | bytes | None = None,
        session: ssl.SSLSession | None = None,
    ) -> ssl.SSLObject:
        return super().wrap_bio(
            incoming,
            outgoing,
            server_side=server_side,
            server_hostname=self.server_name or server_hostname,
            session=session,
        )


@dataclass
class ConnectionInfo:
    """Contains all necessary information to connect securely to the
    server-side Proxy running on an AlloyDB instance."""

    cert_chain: list[str]
    ca_cert: str
    key: PrivateKeyTypes
    ip_addrs: dict[str, Optional[str]]
    expiration: datetime.datetime
    context: Optional[ssl.SSLContext] = None
    # SSL contexts that verify the server certificate against a server name
    # rather than the address being connected to, keyed by that server name.
    server_name_contexts: dict[str, ssl.SSLContext] = field(
        default_factory=dict, repr=False, compare=False
    )

    async def create_ssl_context(self, server_name: str = "") -> ssl.SSLContext:
        """Constructs a SSL/TLS context for the given connection info.

        Cache the SSL context to ensure we don't read from disk repeatedly when
        configuring a secure connection.

        Args:
            server_name (str): If set, the returned context verifies the
                server certificate against this name, rather than the address
                being connected to. Used when connecting through a DNS name.
        """
        # if SSL context is cached, use it
        cached = (
            self.server_name_contexts.get(server_name) if server_name else self.context
        )
        if cached is not None:
            return cached

        # create TLS context
        context: ssl.SSLContext
        if server_name:
            context = _ServerNameSSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.server_name = server_name
        else:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        # force TLSv1.3
        context.minimum_version = ssl.TLSVersion.TLSv1_3

        # tmpdir and its contents are automatically deleted after the CA cert
        # and cert chain are loaded into the SSLcontext. The values
        # need to be written to files in order to be loaded by the SSLContext
        async with TemporaryDirectory() as tmpdir:
            ca_filename, cert_chain_filename, key_filename = await _write_to_file(
                tmpdir, self.ca_cert, self.cert_chain, self.key
            )
            context.load_cert_chain(cert_chain_filename, keyfile=key_filename)
            context.load_verify_locations(cafile=ca_filename)
        # set class attribute to cache context for subsequent calls
        if server_name:
            self.server_name_contexts[server_name] = context
        else:
            self.context = context
        return context

    def get_preferred_ip(self, ip_type: IPTypes) -> str:
        """Returns the first IP address for the instance, according to the preference
        supplied by ip_type. If no IP addressess with the given preference are found,
        an error is raised."""
        ip_address = self.ip_addrs.get(ip_type.value)
        if not ip_address:
            raise IPTypeNotFoundError(
                "AlloyDB instance does not have an IP addresses matching "
                f"type: '{ip_type.value}'"
            )
        return ip_address
