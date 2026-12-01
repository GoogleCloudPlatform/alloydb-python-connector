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

from __future__ import annotations

import json
import os
import re
from typing import Any
from typing import Optional
from typing import Sequence
import urllib.parse

from google.auth import external_account
from google.auth import external_account_authorized_user
from google.auth import impersonated_credentials

_DEFAULT_UNIVERSE_DOMAIN = "googleapis.com"
_UNIVERSE_DOMAIN_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
_DEFAULT_UNIVERSE_HOST_PATTERN = re.compile(
    rf"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*{re.escape(_DEFAULT_UNIVERSE_DOMAIN)}$"
)
_GCLOUD_ENV_CRED_SUFFIX = (
    " file via the GOOGLE_APPLICATION_CREDENTIALS environment variable"
)
_MAX_IMPERSONATION_CHAIN_DEPTH = 5


def validate_universe_domain(universe_domain: Any) -> str:
    """Validates that ``universe_domain`` is a non-empty ASCII domain string."""
    if not isinstance(universe_domain, str) or not _UNIVERSE_DOMAIN_RE.fullmatch(
        universe_domain
    ):
        raise ValueError("universe_domain must be a valid non-empty domain string.")
    return universe_domain


def _has_default_universe_host(url: Any) -> bool:
    """Checks whether an HTTPS URL's host is in the default googleapis.com universe."""
    if not isinstance(url, str) or not url or "#" in url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        # Reject userinfo ("@" in netloc) without rejecting "@" in the path
        # (such as service account emails in service_account_impersonation_url).
        if parsed.scheme.lower() != "https" or "@" in parsed.netloc:
            return False
        host = parsed.hostname
        return bool(host and _DEFAULT_UNIVERSE_HOST_PATTERN.fullmatch(host.lower()))
    except ValueError:
        return False


def _has_matching_universe_host(url: Any, universe_domain: str) -> bool:
    """Checks whether an HTTPS URL's host is a subdomain of ``universe_domain``."""
    if not isinstance(url, str) or not url or "#" in url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() != "https" or "@" in parsed.netloc:
            return False
        host = parsed.hostname
        if not host:
            return False
        pattern = re.compile(
            rf"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+{re.escape(universe_domain.lower())}$"
        )
        return bool(pattern.fullmatch(host.lower()))
    except ValueError:
        return False


def _extract_adc_file_path(cred_file_path: Any) -> Optional[str]:
    """Extracts an existing filesystem path from google-auth's ``_cred_file_path``."""
    if not isinstance(cred_file_path, str) or not cred_file_path:
        return None
    candidate = cred_file_path
    if candidate.endswith(_GCLOUD_ENV_CRED_SUFFIX):
        candidate = candidate[: -len(_GCLOUD_ENV_CRED_SUFFIX)]
    return candidate if os.path.isfile(candidate) else None


def _validate_external_account_endpoints(creds: Any, universe_domain: str) -> None:
    """Rejects non-default external account endpoints when using the default universe."""
    if universe_domain.lower() != _DEFAULT_UNIVERSE_DOMAIN:
        return
    if isinstance(creds, external_account.Credentials):
        token_url = getattr(creds, "_token_url", None)
        impersonation_url = getattr(creds, "_service_account_impersonation_url", None)
        if not _has_default_universe_host(token_url) or (
            impersonation_url and not _has_default_universe_host(impersonation_url)
        ):
            raise ValueError(
                "External account credentials configured with a non-default "
                "endpoint host require an explicit matching universe_domain."
            )
    elif isinstance(creds, external_account_authorized_user.Credentials):
        token_url = getattr(creds, "_token_url", None)
        if token_url is not None and not _has_default_universe_host(token_url):
            raise ValueError(
                "External account credentials configured with a non-default "
                "endpoint host require an explicit matching universe_domain."
            )


def _validate_and_normalize_impersonated_credentials(
    creds: Any,
    universe_domain: str,
    scopes: Optional[Sequence[str]] = None,
    *,
    _depth: int = 0,
) -> Any:
    """Validates universe domain and endpoints on impersonated credentials.

    For file-backed ``impersonated_service_account`` credentials, enforces
    consistency across top-level ``universe_domain``, nested
    ``source_credentials.universe_domain``, and
    ``service_account_impersonation_url``. When an older ``google-auth``
    release drops the top-level ``universe_domain`` while loading ADC, reloads
    the credentials with ``universe_domain`` propagated to ``source_credentials``
    so token refreshes stay isolated to the configured universe.
    """
    target_universe = validate_universe_domain(universe_domain)
    if not isinstance(creds, impersonated_credentials.Credentials):
        return creds

    adc_path = _extract_adc_file_path(getattr(creds, "_cred_file_path", None))
    if adc_path is not None:
        try:
            with open(adc_path, encoding="utf-8") as fh:
                info = json.load(fh)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"Failed to read impersonated credentials file ({adc_path})."
            ) from exc

        if (
            isinstance(info, dict)
            and info.get("type") == "impersonated_service_account"
        ):
            top_universe = info.get("universe_domain")
            source_info = info.get("source_credentials")
            source_universe = (
                source_info.get("universe_domain")
                if isinstance(source_info, dict)
                else None
            )
            if top_universe is not None:
                validate_universe_domain(top_universe)
            if source_universe is not None:
                validate_universe_domain(source_universe)
            if (
                top_universe is not None
                and source_universe is not None
                and top_universe.lower() != source_universe.lower()
            ):
                raise ValueError(
                    "Conflicting universe_domain values in impersonated "
                    f"credentials ({top_universe} vs {source_universe})."
                )
            effective_universe = (
                source_universe or top_universe or _DEFAULT_UNIVERSE_DOMAIN
            )
            if effective_universe.lower() != target_universe.lower():
                raise ValueError(
                    f"The configured universe domain ({target_universe}) does "
                    "not match the universe domain found in the credentials "
                    f"({effective_universe}). If you haven't configured the "
                    "universe domain explicitly, `googleapis.com` is the default."
                )
            impersonation_url = info.get("service_account_impersonation_url")
            if impersonation_url is not None and not _has_matching_universe_host(
                impersonation_url, target_universe
            ):
                raise ValueError(
                    "The service_account_impersonation_url host does not match "
                    f"the configured universe domain ({target_universe})."
                )
            creds_universe = getattr(creds, "universe_domain", None)
            if (
                top_universe is not None
                and source_universe is None
                and (
                    not isinstance(creds_universe, str)
                    or creds_universe.lower() != top_universe.lower()
                )
                and isinstance(source_info, dict)
            ):
                patched_info = {
                    **info,
                    "source_credentials": {
                        **source_info,
                        "universe_domain": top_universe,
                    },
                }
                reload_scopes = (
                    scopes
                    if scopes is not None
                    else getattr(creds, "_target_scopes", None)
                )
                reloaded = impersonated_credentials.Credentials.from_impersonated_service_account_info(
                    patched_info, scopes=reload_scopes
                )
                if creds.quota_project_id and (
                    reloaded.quota_project_id != creds.quota_project_id
                ):
                    reloaded = reloaded.with_quota_project(creds.quota_project_id)
                iam_override = getattr(creds, "_iam_endpoint_override", None)
                if iam_override is not None:
                    reloaded._iam_endpoint_override = iam_override
                reloaded._cred_file_path = creds._cred_file_path
                creds = reloaded

    source_creds = getattr(creds, "_source_credentials", None)
    if source_creds is not None:
        source_cred_univ = getattr(source_creds, "universe_domain", None)
        if isinstance(source_cred_univ, str):
            validate_universe_domain(source_cred_univ)
            if source_cred_univ.lower() != target_universe.lower():
                raise ValueError(
                    f"The configured universe domain ({target_universe}) does "
                    "not match the universe domain found in source_credentials "
                    f"({source_cred_univ})."
                )
        _validate_external_account_endpoints(source_creds, target_universe)
        if (
            isinstance(source_creds, impersonated_credentials.Credentials)
            and _depth < _MAX_IMPERSONATION_CHAIN_DEPTH
        ):
            _validate_and_normalize_impersonated_credentials(
                source_creds, target_universe, _depth=_depth + 1
            )

    iam_override = getattr(creds, "_iam_endpoint_override", None)
    if iam_override is not None and not _has_matching_universe_host(
        iam_override, target_universe
    ):
        raise ValueError(
            "The impersonated credentials iam_endpoint_override host does not "
            f"match the configured universe domain ({target_universe})."
        )
    return creds


def validate_credentials(
    creds: Any,
    universe_domain: str,
    *,
    is_db_credentials: bool = False,
) -> Any:
    """Validates and normalizes credentials against the configured universe domain.

    Guards both external account and impersonated service account credentials
    against cross-universe token leakage before scopes are applied or tokens
    are refreshed.
    """
    target_universe = validate_universe_domain(universe_domain)
    creds = _validate_and_normalize_impersonated_credentials(creds, target_universe)

    cred_universe = getattr(creds, "universe_domain", None)
    if not isinstance(cred_universe, str) or not _UNIVERSE_DOMAIN_RE.fullmatch(
        cred_universe
    ):
        raise ValueError(
            "Credentials universe_domain must be a valid non-empty domain string."
        )
    if cred_universe.lower() != target_universe.lower():
        if is_db_credentials:
            raise ValueError(
                f"The configured universe domain ({target_universe}) does "
                "not match the universe domain found in db_credentials "
                f"({cred_universe})."
            )
        raise ValueError(
            f"The configured universe domain ({target_universe}) does "
            "not match the universe domain found in the credentials "
            f"({cred_universe}). If you haven't "
            "configured the universe domain explicitly, `googleapis.com` "
            "is the default."
        )

    _validate_external_account_endpoints(creds, target_universe)
    return creds
