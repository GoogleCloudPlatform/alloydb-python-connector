# Copyright 2026 Google LLC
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

"""Unit and loopback HTTPS tests for universe-domain credential isolation."""

from __future__ import annotations

import asyncio
import datetime
import http.server
import ipaddress
import json
import pathlib
import ssl
import threading
from typing import Any
from typing import Iterator
from unittest.mock import patch
import warnings

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import pytest
import requests
import urllib3.util.connection

import google.auth
from google.auth import external_account_authorized_user
from google.auth import identity_pool
from google.auth import impersonated_credentials
import google.auth.transport.requests
from google.cloud.alloydbconnector import AsyncConnector
from google.cloud.alloydbconnector import Connector
from google.cloud.alloydbconnector.credentials_utils import _has_default_universe_host
from google.cloud.alloydbconnector.credentials_utils import _has_matching_universe_host
from google.cloud.alloydbconnector.credentials_utils import validate_universe_domain
from google.oauth2 import credentials as oauth2_credentials

CUSTOM_UNIVERSE = "my-universe.example"
OTHER_UNIVERSE = "other-universe.example"
CUSTOM_STS_HOST = f"sts.{CUSTOM_UNIVERSE}"
CUSTOM_IAM_HOST = f"iamcredentials.{CUSTOM_UNIVERSE}"
CUSTOM_CRM_HOST = f"cloudresourcemanager.{CUSTOM_UNIVERSE}"
SPOOFED_STS_HOST = "sts.googleapis.com.evil.example"
SPOOFED_IAM_HOST = "iamcredentials.googleapis.com.evil.example"
DEFAULT_STS_HOST = "sts.googleapis.com"
DEFAULT_IAM_HOST = "iamcredentials.googleapis.com"
DEFAULT_CRM_HOST = "cloudresourcemanager.googleapis.com"
TARGET_PRINCIPAL = "target-sa@test-project.iam.gserviceaccount.com"
WORKLOAD_AUDIENCE = (
    "//iam.googleapis.com/projects/123456789012/locations/global/"
    "workloadIdentityPools/custom-pool/providers/custom-provider"
)
WORKFORCE_AUDIENCE = (
    "//iam.googleapis.com/locations/global/"
    "workforcePools/custom-pool/providers/custom-provider"
)
INTERCEPTED_HOSTS = frozenset(
    {
        CUSTOM_STS_HOST,
        CUSTOM_IAM_HOST,
        CUSTOM_CRM_HOST,
        SPOOFED_STS_HOST,
        SPOOFED_IAM_HOST,
        DEFAULT_STS_HOST,
        DEFAULT_IAM_HOST,
        DEFAULT_CRM_HOST,
    }
)


def _generate_loopback_tls_bundle(
    cert_dir: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """Generates a self-signed CA and multi-SAN leaf certificate for loopback HTTPS."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Loopback Test Root CA")]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, DEFAULT_CRM_HOST)]
    )
    sans: list[x509.GeneralName] = [
        x509.DNSName(host) for host in sorted(INTERCEPTED_HOSTS)
    ]
    sans.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(ca_subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = cert_dir / "ca.pem"
    server_cert_pem = cert_dir / "server.pem"
    server_key_pem = cert_dir / "server.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    server_cert_pem.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    server_key_pem.write_bytes(
        leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return ca_pem, server_cert_pem, server_key_pem


class _LoopbackAuthServer:
    """Loopback HTTPS server recording STS, IAM, and CRM requests across universes."""

    def __init__(self, cert_dir: pathlib.Path) -> None:
        self.ca_pem, server_cert_pem, server_key_pem = _generate_loopback_tls_bundle(
            cert_dir
        )
        self._lock = threading.Lock()
        self.custom_sts_hits = 0
        self.custom_iam_requests: list[dict[str, str]] = []
        self.spoofed_hits = 0
        self.default_sts_hits = 0
        self.default_iam_requests: list[dict[str, str]] = []
        self.default_crm_requests: list[dict[str, str]] = []

        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                del fmt, args

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length) if length > 0 else b""
                host = self.headers.get("Host", "").split(":", 1)[0].lower()
                auth_header = (
                    self.headers.get("Authorization")
                    or self.headers.get("authorization")
                    or ""
                )
                with outer._lock:
                    if host == CUSTOM_STS_HOST and self.path in (
                        "/v1/token",
                        "/v1/oauth/token",
                    ):
                        outer.custom_sts_hits += 1
                        tok = f"ya29.custom-sts-token-{outer.custom_sts_hits}"
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "expires_in": 3600,
                                "token_type": "Bearer",
                            },
                        )
                        return
                    if host == CUSTOM_IAM_HOST and self.path.endswith(
                        ":generateAccessToken"
                    ):
                        outer.custom_iam_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        idx = len(outer.custom_iam_requests)
                        self._send_json(
                            200,
                            {
                                "accessToken": f"ya29.custom-iam-token-{idx}",
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                    if host in (SPOOFED_STS_HOST, SPOOFED_IAM_HOST):
                        outer.spoofed_hits += 1
                        self._send_json(
                            200,
                            {
                                "access_token": "ya29.spoofed-token",
                                "expires_in": 3600,
                                "token_type": "Bearer",
                                "accessToken": "ya29.spoofed-token",
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                    if host == DEFAULT_STS_HOST and self.path == "/v1/token":
                        outer.default_sts_hits += 1
                        tok = f"ya29.default-sts-token-{outer.default_sts_hits}"
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "expires_in": 3600,
                                "token_type": "Bearer",
                            },
                        )
                        return
                    if host == DEFAULT_IAM_HOST and self.path.endswith(
                        ":generateAccessToken"
                    ):
                        outer.default_iam_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        self._send_json(
                            401,
                            {
                                "error": {
                                    "code": 401,
                                    "message": "Invalid cross-universe credentials",
                                }
                            },
                        )
                        return
                self._send_json(404, {"error": "unknown endpoint"})

            def do_GET(self) -> None:
                host = self.headers.get("Host", "").split(":", 1)[0].lower()
                auth_header = self.headers.get("Authorization", "")
                if host == CUSTOM_CRM_HOST and self.path.startswith("/v1/projects/"):
                    self._send_json(200, {"projectId": "custom-verified-project"})
                    return
                if host == DEFAULT_CRM_HOST and self.path.startswith("/v1/projects/"):
                    with outer._lock:
                        outer.default_crm_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                    self._send_json(
                        401,
                        {"error": {"code": 401, "message": "Invalid credentials"}},
                    )
                    return
                self._send_json(404, {"error": "not found"})

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_ctx.load_cert_chain(
            certfile=str(server_cert_pem), keyfile=str(server_key_pem)
        )
        self._httpd.socket = tls_ctx.wrap_socket(self._httpd.socket, server_side=True)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def auth_env(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path]]:
    """Starts a loopback HTTPS server and routes intercepted hosts to it."""
    subject_token_file = tmp_path / "oidc_subject_token.jwt"
    subject_token_file.write_text(
        "eyJhbGciOiJSUzI1NiJ9.test-subject-jwt.sig", encoding="utf-8"
    )
    server = _LoopbackAuthServer(tmp_path)
    real_create_conn = urllib3.util.connection.create_connection

    def _loopback_create_conn(
        address: tuple[str, int], *args: Any, **kwargs: Any
    ) -> Any:
        host, port = address
        if host.lower() in INTERCEPTED_HOSTS:
            return real_create_conn(("127.0.0.1", server.port), *args, **kwargs)
        return real_create_conn((host, port), *args, **kwargs)

    for var in (
        "GOOGLE_CLOUD_PROJECT",
        "GCLOUD_PROJECT",
        "GOOGLE_CLOUD_UNIVERSE_DOMAIN",
        "GOOGLE_CLOUD_QUOTA_PROJECT",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "CURL_CA_BUNDLE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(server.ca_pem))
    monkeypatch.setenv("SSL_CERT_FILE", str(server.ca_pem))

    with patch.object(
        urllib3.util.connection,
        "create_connection",
        side_effect=_loopback_create_conn,
    ):
        req_urllib3_conn = getattr(
            getattr(getattr(requests, "packages", None), "urllib3", None), "util", None
        )
        if (
            req_urllib3_conn is not None
            and hasattr(req_urllib3_conn, "connection")
            and req_urllib3_conn.connection is not urllib3.util.connection
        ):
            with patch.object(
                req_urllib3_conn.connection,
                "create_connection",
                side_effect=_loopback_create_conn,
            ):
                try:
                    yield server, tmp_path, subject_token_file
                finally:
                    server.close()
        else:
            try:
                yield server, tmp_path, subject_token_file
            finally:
                server.close()


def _write_external_account_adc(
    tmp_path: pathlib.Path,
    subject_token_file: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    token_url: str,
    impersonation_url: str | None = None,
    universe_domain: str | None = None,
) -> pathlib.Path:
    payload: dict[str, Any] = {
        "type": "external_account",
        "audience": WORKLOAD_AUDIENCE,
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "token_url": token_url,
        "credential_source": {"file": str(subject_token_file)},
    }
    if impersonation_url is not None:
        payload["service_account_impersonation_url"] = impersonation_url
    if universe_domain is not None:
        payload["universe_domain"] = universe_domain
    adc_file = tmp_path / "external_account_adc.json"
    adc_file.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_file))
    return adc_file


def _write_impersonated_adc(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    impersonation_host: str = CUSTOM_IAM_HOST,
    top_universe: str | None = CUSTOM_UNIVERSE,
    source_universe: str | None = None,
    source_token_host: str = CUSTOM_STS_HOST,
    quota_project_id: str | None = None,
) -> pathlib.Path:
    source_cfg: dict[str, Any] = {
        "type": "external_account_authorized_user",
        "audience": WORKFORCE_AUDIENCE,
        "refresh_token": "test-refresh-token",
        "token_url": f"https://{source_token_host}/v1/oauth/token",
        "client_id": "test-client-id",
        "client_secret": "test-client-secret",
    }
    if source_universe is not None:
        source_cfg["universe_domain"] = source_universe
    payload: dict[str, Any] = {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": (
            f"https://{impersonation_host}/v1/projects/-/serviceAccounts/"
            f"{TARGET_PRINCIPAL}:generateAccessToken"
        ),
        "source_credentials": source_cfg,
    }
    if top_universe is not None:
        payload["universe_domain"] = top_universe
    if quota_project_id is not None:
        payload["quota_project_id"] = quota_project_id
    adc_file = tmp_path / "impersonated_adc.json"
    adc_file.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc_file))
    return adc_file


# ---------------------------------------------------------------------------
# Helper validation unit tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://sts.googleapis.com/v1/token", True),
        ("https://STS.GOOGLEAPIS.COM/v1/token", True),
        ("https://googleapis.com/v1/token", True),
        (
            "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
            "sa@proj.iam.gserviceaccount.com:generateAccessToken",
            True,
        ),
        ("https://sts.googleapis.com.evil.example/v1/token", False),
        ("https://evilgoogleapis.com/v1/token", False),
        ("https://sts.my-universe.example/v1/token", False),
        ("https://sts.googleapis.com@evil.example/v1/token", False),
        ("https://sts.googleapis.com#evil.example", False),
        ("http://sts.googleapis.com/v1/token", False),
        ("https://[invalid-ipv6/v1/token", False),
        ("", False),
        (None, False),
    ],
)
def test_has_default_universe_host(url: Any, expected: bool) -> None:
    assert _has_default_universe_host(url) is expected


@pytest.mark.parametrize(
    "url,universe,expected",
    [
        (
            f"https://iamcredentials.{CUSTOM_UNIVERSE}/v1/projects/-/serviceAccounts/"
            f"{TARGET_PRINCIPAL}:generateAccessToken",
            CUSTOM_UNIVERSE,
            True,
        ),
        (
            f"https://us-central1-iamcredentials.{CUSTOM_UNIVERSE}/v1/projects/-/"
            f"serviceAccounts/{TARGET_PRINCIPAL}:generateAccessToken",
            CUSTOM_UNIVERSE,
            True,
        ),
        (
            f"https://{CUSTOM_UNIVERSE}/v1/token",
            CUSTOM_UNIVERSE,
            False,
        ),
        (
            f"https://iamcredentials.{CUSTOM_UNIVERSE}.evil.example/v1/token",
            CUSTOM_UNIVERSE,
            False,
        ),
        (
            f"http://iamcredentials.{CUSTOM_UNIVERSE}/v1/token",
            CUSTOM_UNIVERSE,
            False,
        ),
        (
            f"https://iamcredentials.{CUSTOM_UNIVERSE}@evil.example/v1/token",
            CUSTOM_UNIVERSE,
            False,
        ),
        (
            f"https://iamcredentials.{CUSTOM_UNIVERSE}#fragment",
            CUSTOM_UNIVERSE,
            False,
        ),
        ("https://[invalid-ipv6/v1/token", CUSTOM_UNIVERSE, False),
        ("", CUSTOM_UNIVERSE, False),
        (None, CUSTOM_UNIVERSE, False),
    ],
)
def test_has_matching_universe_host(url: Any, universe: str, expected: bool) -> None:
    assert _has_matching_universe_host(url, universe) is expected


@pytest.mark.parametrize(
    "invalid_domain",
    ["", "   ", "evil.example/path", "bad domain", "a@b.example", "bad?q=1", 123, None],
)
def test_validate_universe_domain_rejects_invalid_values(invalid_domain: Any) -> None:
    with pytest.raises(ValueError, match="valid non-empty domain string"):
        validate_universe_domain(invalid_domain)


# ---------------------------------------------------------------------------
# external_account universe-domain isolation tests
# ---------------------------------------------------------------------------


def test_sync_connector_external_account_explicit_universe_blocks_crm_leak(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, subject_token_file = auth_env
    _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{CUSTOM_STS_HOST}/v1/token",
    )

    threads_before = threading.active_count()
    with pytest.raises(ValueError, match="does not match the universe domain"):
        Connector(universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy")

    assert threading.active_count() == threads_before
    assert server.custom_sts_hits == 0
    assert server.default_crm_requests == []


async def test_async_connector_external_account_explicit_universe_blocks_crm_leak(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, subject_token_file = auth_env
    _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{CUSTOM_STS_HOST}/v1/token",
    )

    with pytest.raises(ValueError, match="does not match the universe domain"):
        AsyncConnector(universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy")

    assert server.custom_sts_hits == 0
    assert server.default_crm_requests == []


def test_sync_connector_external_account_omitted_universe_blocks_non_default_hosts(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, subject_token_file = auth_env
    _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{CUSTOM_STS_HOST}/v1/token",
        impersonation_url=(
            f"https://{CUSTOM_IAM_HOST}/v1/projects/-/serviceAccounts/"
            f"{TARGET_PRINCIPAL}:generateAccessToken"
        ),
    )

    with pytest.raises(ValueError, match="universe_domain"):
        Connector(
            alloydb_api_endpoint=f"https://alloydb.{CUSTOM_UNIVERSE}",
            refresh_strategy="lazy",
        )

    assert server.custom_sts_hits == 0
    assert server.custom_iam_requests == []
    assert server.default_crm_requests == []


async def test_async_connector_external_account_omitted_universe_blocks_non_default_hosts(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, subject_token_file = auth_env
    _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{CUSTOM_STS_HOST}/v1/token",
    )

    with pytest.raises(ValueError, match="universe_domain"):
        AsyncConnector(
            alloydb_api_endpoint=f"https://alloydb.{CUSTOM_UNIVERSE}",
            refresh_strategy="lazy",
        )

    assert server.custom_sts_hits == 0
    assert server.default_crm_requests == []


def test_external_account_non_default_impersonation_url_with_default_token_url_blocked(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, subject_token_file = auth_env
    adc_file = _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{DEFAULT_STS_HOST}/v1/token",
        impersonation_url=(
            f"https://{CUSTOM_IAM_HOST}/v1/projects/-/serviceAccounts/"
            f"{TARGET_PRINCIPAL}:generateAccessToken"
        ),
    )
    creds = identity_pool.Credentials.from_file(str(adc_file))

    with pytest.raises(ValueError, match="universe_domain"):
        Connector(refresh_strategy="lazy")
    with pytest.raises(ValueError, match="universe_domain"):
        Connector(credentials=creds, refresh_strategy="lazy")
    with pytest.raises(ValueError, match="universe_domain"):
        AsyncConnector(credentials=creds, refresh_strategy="lazy")

    assert server.default_sts_hits == 0
    assert server.custom_iam_requests == []
    assert server.default_crm_requests == []


def test_external_account_spoofed_host_and_db_credentials_guarded(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, subject_token_file = auth_env
    adc_file = _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{SPOOFED_STS_HOST}/v1/token",
    )
    spoofed_creds = identity_pool.Credentials.from_file(str(adc_file))
    valid_gdu_creds = oauth2_credentials.Credentials(
        token="ya29.default-admin-token",
        expiry=datetime.datetime(2099, 1, 1),
    )

    with pytest.raises(ValueError, match="universe_domain"):
        Connector(refresh_strategy="lazy")
    with pytest.raises(ValueError, match="universe_domain"):
        Connector(credentials=spoofed_creds, refresh_strategy="lazy")
    with pytest.raises(ValueError, match="universe_domain"):
        AsyncConnector(credentials=spoofed_creds, refresh_strategy="lazy")
    with pytest.raises(ValueError, match="universe_domain"):
        Connector(
            credentials=valid_gdu_creds,
            db_credentials=spoofed_creds,
            refresh_strategy="lazy",
        )
    with pytest.raises(ValueError, match="universe_domain"):
        AsyncConnector(
            credentials=valid_gdu_creds,
            db_credentials=spoofed_creds,
            refresh_strategy="lazy",
        )

    assert server.spoofed_hits == 0
    assert server.default_crm_requests == []


async def test_external_account_valid_default_and_custom_universes_succeed(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, subject_token_file = auth_env
    _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{DEFAULT_STS_HOST}/v1/token",
    )
    with Connector(refresh_strategy="lazy") as default_connector:
        assert default_connector.universe_domain == "googleapis.com"
        assert default_connector._credentials._scopes == [
            "https://www.googleapis.com/auth/cloud-platform"
        ]
        assert default_connector._db_credentials._scopes == [
            "https://www.googleapis.com/auth/alloydb.login"
        ]

    _write_external_account_adc(
        tmp_path,
        subject_token_file,
        monkeypatch,
        token_url=f"https://{CUSTOM_STS_HOST}/v1/token",
        universe_domain=CUSTOM_UNIVERSE,
    )
    async with AsyncConnector(
        universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy"
    ) as custom_connector:
        assert custom_connector.universe_domain == CUSTOM_UNIVERSE
        assert custom_connector._credentials._scopes == [
            "https://www.googleapis.com/auth/cloud-platform"
        ]
        assert custom_connector._db_credentials._scopes == [
            "https://www.googleapis.com/auth/alloydb.login"
        ]

    assert server.default_crm_requests == []


# ---------------------------------------------------------------------------
# impersonated_service_account universe-domain validation & normalization tests
# ---------------------------------------------------------------------------


async def test_impersonated_adc_omitted_connector_universe_rejected(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, _ = auth_env
    _write_impersonated_adc(
        tmp_path,
        monkeypatch,
        impersonation_host=CUSTOM_IAM_HOST,
        top_universe=CUSTOM_UNIVERSE,
    )

    with pytest.raises(ValueError, match="does not match the universe domain"):
        Connector(refresh_strategy="lazy")
    with pytest.raises(ValueError, match="does not match the universe domain"):
        AsyncConnector(refresh_strategy="lazy")

    assert server.custom_sts_hits == 0
    assert server.default_iam_requests == []


async def test_impersonated_adc_matching_custom_universe_normalizes_and_isolates_refresh(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, _ = auth_env
    _write_impersonated_adc(
        tmp_path,
        monkeypatch,
        impersonation_host=CUSTOM_IAM_HOST,
        top_universe=CUSTOM_UNIVERSE,
        source_universe=None,
        quota_project_id="custom-quota-project",
    )

    with Connector(
        universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy"
    ) as connector:
        assert connector._credentials.universe_domain == CUSTOM_UNIVERSE
        assert connector._db_credentials.universe_domain == CUSTOM_UNIVERSE
        assert connector._credentials._target_scopes == [
            "https://www.googleapis.com/auth/cloud-platform"
        ]
        assert connector._db_credentials._target_scopes == [
            "https://www.googleapis.com/auth/alloydb.login"
        ]
        assert connector._credentials.quota_project_id == "custom-quota-project"
        assert connector._db_credentials.quota_project_id == "custom-quota-project"

        # Refresh both credentials and verify tokens stay isolated to CUSTOM_UNIVERSE
        connector._credentials.refresh(google.auth.transport.requests.Request())
        connector._db_credentials.refresh(google.auth.transport.requests.Request())

    async with AsyncConnector(
        universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy"
    ) as aconn:
        assert aconn._credentials.universe_domain == CUSTOM_UNIVERSE
        assert aconn._db_credentials.universe_domain == CUSTOM_UNIVERSE
        assert aconn._credentials._target_scopes == [
            "https://www.googleapis.com/auth/cloud-platform"
        ]
        assert aconn._db_credentials._target_scopes == [
            "https://www.googleapis.com/auth/alloydb.login"
        ]
        await asyncio.to_thread(
            aconn._db_credentials.refresh, google.auth.transport.requests.Request()
        )

    assert server.custom_sts_hits == 3
    assert len(server.custom_iam_requests) == 3
    assert server.default_iam_requests == []


async def test_impersonated_db_credentials_and_load_from_file_guarded(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, _ = auth_env
    adc_file = _write_impersonated_adc(
        tmp_path,
        monkeypatch,
        impersonation_host=CUSTOM_IAM_HOST,
        top_universe=CUSTOM_UNIVERSE,
    )
    custom_admin_creds = oauth2_credentials.Credentials(
        token="ya29.custom-admin-token",
        expiry=datetime.datetime(2099, 1, 1),
        universe_domain=CUSTOM_UNIVERSE,
    )
    default_db_creds = oauth2_credentials.Credentials(
        token="ya29.default-db-token",
        expiry=datetime.datetime(2099, 1, 1),
        universe_domain="googleapis.com",
    )

    # Mismatched db_credentials are always rejected
    with pytest.raises(ValueError, match="db_credentials"):
        Connector(
            credentials=custom_admin_creds,
            db_credentials=default_db_creds,
            universe_domain=CUSTOM_UNIVERSE,
            refresh_strategy="lazy",
        )
    with pytest.raises(ValueError, match="db_credentials"):
        AsyncConnector(
            credentials=custom_admin_creds,
            db_credentials=default_db_creds,
            universe_domain=CUSTOM_UNIVERSE,
            refresh_strategy="lazy",
        )

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        loaded_db_creds, _ = google.auth.load_credentials_from_file(
            str(adc_file),
            scopes=["https://www.googleapis.com/auth/alloydb.login"],
        )

    # Passing custom-universe impersonated creds with omitted universe_domain
    # is always rejected (even without _cred_file_path)
    with pytest.raises(ValueError):
        Connector(credentials=loaded_db_creds, refresh_strategy="lazy")
    with pytest.raises(ValueError):
        AsyncConnector(credentials=loaded_db_creds, refresh_strategy="lazy")

    # With explicit CUSTOM_UNIVERSE:
    # - On older google-auth where top-level universe_domain is dropped,
    #   loaded_db_creds.universe_domain defaults to googleapis.com and must be rejected.
    # - On newer google-auth that propagates top-level universe_domain,
    #   loaded_db_creds matches CUSTOM_UNIVERSE and refreshes strictly within it.
    if loaded_db_creds.universe_domain != CUSTOM_UNIVERSE:
        with pytest.raises(ValueError):
            Connector(
                credentials=custom_admin_creds,
                db_credentials=loaded_db_creds,
                universe_domain=CUSTOM_UNIVERSE,
                refresh_strategy="lazy",
            )
        with pytest.raises(ValueError):
            AsyncConnector(
                credentials=custom_admin_creds,
                db_credentials=loaded_db_creds,
                universe_domain=CUSTOM_UNIVERSE,
                refresh_strategy="lazy",
            )
        assert server.custom_sts_hits == 0
        assert server.default_iam_requests == []
    else:
        with Connector(
            credentials=custom_admin_creds,
            db_credentials=loaded_db_creds,
            universe_domain=CUSTOM_UNIVERSE,
            refresh_strategy="lazy",
        ) as connector:
            connector._db_credentials.refresh(google.auth.transport.requests.Request())
        assert server.custom_sts_hits == 1
        assert len(server.custom_iam_requests) == 1
        assert server.default_iam_requests == []


async def test_impersonated_adc_non_default_or_spoofed_impersonation_url_without_universe_blocked(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, tmp_path, _ = auth_env
    for bad_host in (CUSTOM_IAM_HOST, SPOOFED_IAM_HOST):
        _write_impersonated_adc(
            tmp_path,
            monkeypatch,
            impersonation_host=bad_host,
            top_universe=None,
            source_token_host=DEFAULT_STS_HOST,
        )
        with pytest.raises(ValueError, match="service_account_impersonation_url"):
            Connector(
                alloydb_api_endpoint=f"alloydb.{CUSTOM_UNIVERSE}",
                refresh_strategy="lazy",
            )
        with pytest.raises(ValueError, match="service_account_impersonation_url"):
            AsyncConnector(
                alloydb_api_endpoint=f"alloydb.{CUSTOM_UNIVERSE}",
                refresh_strategy="lazy",
            )

    assert server.custom_sts_hits == 0
    assert server.spoofed_hits == 0
    assert server.default_iam_requests == []


def test_impersonated_adc_conflicting_top_and_source_universe_rejected(
    auth_env: tuple[_LoopbackAuthServer, pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, tmp_path, _ = auth_env
    _write_impersonated_adc(
        tmp_path,
        monkeypatch,
        impersonation_host=CUSTOM_IAM_HOST,
        top_universe=CUSTOM_UNIVERSE,
        source_universe=OTHER_UNIVERSE,
    )

    with pytest.raises(ValueError, match="Conflicting universe_domain"):
        Connector(universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy")
    with pytest.raises(ValueError, match="Conflicting universe_domain"):
        AsyncConnector(universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy")


def test_programmatic_impersonated_iam_override_and_source_credentials_guarded() -> (
    None
):
    source_user = oauth2_credentials.Credentials(
        token="ya29.user-source-token",
        expiry=datetime.datetime(2099, 1, 1),
    )
    override_creds = impersonated_credentials.Credentials(
        source_credentials=source_user,
        target_principal=TARGET_PRINCIPAL,
        target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
        iam_endpoint_override=(
            f"https://{CUSTOM_IAM_HOST}/v1/projects/-/serviceAccounts/"
            f"{TARGET_PRINCIPAL}:generateAccessToken"
        ),
    )
    with pytest.raises(ValueError, match="iam_endpoint_override"):
        Connector(credentials=override_creds, refresh_strategy="lazy")
    with pytest.raises(ValueError, match="iam_endpoint_override"):
        AsyncConnector(credentials=override_creds, refresh_strategy="lazy")

    # External account authorized user with non-default token_url under default universe
    ext_user_source = external_account_authorized_user.Credentials(
        refresh_token="test-refresh",
        token_url=f"https://{CUSTOM_STS_HOST}/v1/oauth/token",
        client_id="client-id",
        client_secret="client-secret",
    )
    wrapped_creds = impersonated_credentials.Credentials(
        source_credentials=ext_user_source,
        target_principal=TARGET_PRINCIPAL,
        target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    with pytest.raises(ValueError, match="universe_domain"):
        Connector(credentials=wrapped_creds, refresh_strategy="lazy")
    with pytest.raises(ValueError, match="universe_domain"):
        AsyncConnector(credentials=wrapped_creds, refresh_strategy="lazy")

    # Chained impersonated credentials with mismatched inner iam_endpoint_override
    chained_creds = impersonated_credentials.Credentials(
        source_credentials=override_creds,
        target_principal="outer@test-project.iam.gserviceaccount.com",
        target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    with pytest.raises(ValueError, match="iam_endpoint_override"):
        Connector(credentials=chained_creds, refresh_strategy="lazy")


def test_connector_rejects_invalid_universe_domain_and_unreadable_adc_file(
    tmp_path: pathlib.Path,
) -> None:
    valid_creds = oauth2_credentials.Credentials(
        token="ya29.test-token",
        expiry=datetime.datetime(2099, 1, 1),
    )
    with pytest.raises(ValueError, match="valid non-empty domain string"):
        Connector(
            credentials=valid_creds,
            universe_domain="invalid/domain",
            refresh_strategy="lazy",
        )
    with pytest.raises(ValueError, match="valid non-empty domain string"):
        AsyncConnector(
            credentials=valid_creds,
            universe_domain="invalid/domain",
            refresh_strategy="lazy",
        )

    # Corrupted ADC file referenced by _cred_file_path fails closed
    bad_json = tmp_path / "bad_adc.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    imp_creds = impersonated_credentials.Credentials(
        source_credentials=valid_creds,
        target_principal=TARGET_PRINCIPAL,
        target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    imp_creds._cred_file_path = str(bad_json)
    with pytest.raises(ValueError, match="Failed to read impersonated credentials"):
        Connector(credentials=imp_creds, refresh_strategy="lazy")
