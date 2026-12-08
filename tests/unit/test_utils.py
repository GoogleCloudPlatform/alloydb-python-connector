# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from typing import Optional

from mocks import FakeCredentials
import pytest

from google.cloud.alloydbconnector.utils import _resolve_universe_domain
from google.cloud.alloydbconnector.utils import _validate_universe_domain
from google.cloud.alloydbconnector.utils import strip_http_prefix


def test_strip_http_prefix_with_empty_url() -> None:
    assert strip_http_prefix("") == ""


def test_strip_http_prefix_with_url_having_http_prefix() -> None:
    assert strip_http_prefix("http://google.com") == "google.com"


def test_strip_http_prefix_with_url_having_https_prefix() -> None:
    assert strip_http_prefix("https://google.com") == "google.com"


@pytest.mark.parametrize(
    "arg, env_val, expected",
    [
        (None, None, None),
        (None, "", None),
        (None, "   ", None),
        (None, "env-universe.cloud", "env-universe.cloud"),
        (None, "  env-universe.cloud  ", "env-universe.cloud"),
        ("", "env-universe.cloud", "env-universe.cloud"),
        ("   ", "env-universe.cloud", "env-universe.cloud"),
        ("option-universe.cloud", None, "option-universe.cloud"),
        ("option-universe.cloud", "env-universe.cloud", "option-universe.cloud"),
        ("googleapis.com", "env-universe.cloud", "googleapis.com"),
        ("  option-universe.cloud  ", "env-universe.cloud", "option-universe.cloud"),
    ],
)
def test_resolve_universe_domain(
    arg: Optional[str],
    env_val: Optional[str],
    expected: Optional[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if env_val is not None:
        monkeypatch.setenv("GOOGLE_CLOUD_UNIVERSE_DOMAIN", env_val)
    assert _resolve_universe_domain(arg) == expected


def test_validate_universe_domain_matches() -> None:
    creds = FakeCredentials()
    creds._universe_domain = "my-universe.cloud"
    _validate_universe_domain("my-universe.cloud", creds)


def test_validate_universe_domain_mismatch_default_label() -> None:
    creds = FakeCredentials()
    creds._universe_domain = "apis-tpclp.goog"
    with pytest.raises(ValueError) as exc_info:
        _validate_universe_domain("googleapis.com", creds)
    assert exc_info.value.args[0] == (
        "The configured universe domain (googleapis.com) does "
        "not match the universe domain found in the credentials "
        "(apis-tpclp.goog). If you haven't "
        "configured the universe domain explicitly, `googleapis.com` "
        "is the default."
    )


def test_validate_universe_domain_mismatch_custom_label() -> None:
    creds = FakeCredentials()
    creds._universe_domain = "apis-tpclp.goog"
    with pytest.raises(ValueError) as exc_info:
        _validate_universe_domain("googleapis.com", creds, "db_credentials")
    assert exc_info.value.args[0] == (
        "The configured universe domain (googleapis.com) does "
        "not match the universe domain found in the db_credentials "
        "(apis-tpclp.goog). If you haven't "
        "configured the universe domain explicitly, `googleapis.com` "
        "is the default."
    )
