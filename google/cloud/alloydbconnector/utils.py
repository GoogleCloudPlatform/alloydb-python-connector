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

import os
import re
from typing import TYPE_CHECKING
from typing import Optional

import aiofiles
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes

if TYPE_CHECKING:
    from google.auth.credentials import Credentials

_DEFAULT_UNIVERSE_DOMAIN = "googleapis.com"
_UNIVERSE_DOMAIN_ENV_VAR = "GOOGLE_CLOUD_UNIVERSE_DOMAIN"


def _resolve_universe_domain(universe_domain: Optional[str]) -> Optional[str]:
    """Resolve the configured universe domain.

    Precedence:
    1. Explicit non-empty ``universe_domain`` argument.
    2. Non-empty ``GOOGLE_CLOUD_UNIVERSE_DOMAIN`` environment variable.
    3. ``None`` (callers fall back to ``_DEFAULT_UNIVERSE_DOMAIN``).
    """
    if universe_domain and universe_domain.strip():
        return universe_domain.strip()
    env_universe_domain = os.getenv(_UNIVERSE_DOMAIN_ENV_VAR)
    if env_universe_domain and env_universe_domain.strip():
        return env_universe_domain.strip()
    return None


def _validate_universe_domain(
    configured_universe_domain: str,
    credentials: Credentials,
    credentials_name: str = "credentials",
) -> None:
    """Validate that credentials match the configured universe domain."""
    if credentials.universe_domain != configured_universe_domain:
        raise ValueError(
            f"The configured universe domain ({configured_universe_domain}) does "
            f"not match the universe domain found in the {credentials_name} "
            f"({credentials.universe_domain}). If you haven't "
            "configured the universe domain explicitly, "
            f"`{_DEFAULT_UNIVERSE_DOMAIN}` is the default."
        )


async def _write_to_file(
    dir_path: str, ca_cert: str, cert_chain: list[str], key: PrivateKeyTypes
) -> tuple[str, str, str]:
    """
    Helper function to write the server_ca, client certificate and
    private key to .pem files in a given directory.
    """
    ca_filename = f"{dir_path}/ca.pem"
    cert_chain_filename = f"{dir_path}/chain.pem"
    key_filename = f"{dir_path}/priv.pem"

    key_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    async with aiofiles.open(ca_filename, "w+") as ca_out:
        await ca_out.write(ca_cert)
    async with aiofiles.open(cert_chain_filename, "w+") as chain_out:
        await chain_out.write("".join(cert_chain))
    async with aiofiles.open(key_filename, "wb") as priv_out:
        await priv_out.write(key_bytes)

    return (ca_filename, cert_chain_filename, key_filename)


async def generate_keys() -> tuple[rsa.RSAPrivateKey, str]:
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_key = (
        priv_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("UTF-8")
    )
    return (priv_key, pub_key)


def strip_http_prefix(url: str) -> str:
    """
    Returns a new URL with 'http://' or 'https://' prefix removed.
    """
    m = re.search(r"^(https?://)?(.+)", url)
    if m is None:
        return ""
    return m.group(2)
