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

import asyncio
from typing import Any
from typing import Optional
from typing import cast

import dns.asyncresolver
import dns.message
import dns.rcode
import dns.resolver
import dns.rrset
from mock import MagicMock
from mocks import WRITE_ENDPOINT
from mocks import FakeDnsResolver
import pytest

from google.cloud.alloydbconnector.exceptions import DnsResolutionError
from google.cloud.alloydbconnector.resolver import _ALLOWED_TARGET_REGEX
from google.cloud.alloydbconnector.resolver import DefaultResolver
from google.cloud.alloydbconnector.resolver import DialTarget
from google.cloud.alloydbconnector.resolver import DnsResolver
from google.cloud.alloydbconnector.resolver import _Allowlist
from google.cloud.alloydbconnector.resolver import _build_resolver
from google.cloud.alloydbconnector.resolver import _is_project_number
from google.cloud.alloydbconnector.resolver import _is_valid_domain

INSTANCE_URI = (
    "projects/my-proj/locations/us-central1/clusters/my-cluster/instances/my-inst"
)
# Allows any instance in the project of INSTANCE_URI.
TEST_ALLOWED_TARGETS = ("projects/my-proj",)


@pytest.mark.parametrize(
    "name, want",
    [
        (WRITE_ENDPOINT, True),
        (WRITE_ENDPOINT + ".", True),
        ("My-Endpoint.Alloydb-psa.goog", True),
        ("_service.example.com", True),
        ("localhost", False),
        ("", False),
        (INSTANCE_URI, False),
        ("bad_host!.goog", False),
        ("not a domain", False),
        (WRITE_ENDPOINT + "..", False),
        # a trailing newline must not slip through the end-of-string anchor
        (WRITE_ENDPOINT + "\n", False),
        ("-leading-hyphen.example.com", False),
        # a label is at most 63 characters long
        ("a" * 63 + ".example.com", True),
        ("a" * 64 + ".example.com", False),
        # a name is at most 253 characters long, not counting a trailing dot
        (".".join(["a" * 63] * 3 + ["a" * 61]), True),
        (".".join(["a" * 63] * 3 + ["a" * 61]) + ".", True),
        (".".join(["a" * 63] * 4), False),
    ],
)
def test_is_valid_domain(name: str, want: bool) -> None:
    assert _is_valid_domain(name) is want


async def test_DefaultResolver_returns_the_name_unchanged() -> None:
    """The default resolver leaves validation to the connection info cache, so
    that connecting with an instance URI behaves as it did before resolvers.
    """
    resolver = DefaultResolver()
    assert await resolver.resolve(INSTANCE_URI) == DialTarget(INSTANCE_URI)
    # Neither DNS names nor malformed URIs are resolved or rejected here.
    assert await resolver.resolve(WRITE_ENDPOINT) == DialTarget(WRITE_ENDPOINT)
    assert await resolver.resolve("my-instance") == DialTarget("my-instance")


async def test_DnsResolver_accepts_instance_uri_without_lookup() -> None:
    # The allowlist only restricts the targets of DNS names.
    resolver = FakeDnsResolver()
    assert await resolver.resolve(INSTANCE_URI) == DialTarget(INSTANCE_URI)
    assert resolver.lookups == []


async def test_DnsResolver_resolves_dns_name() -> None:
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    resolver.records = [INSTANCE_URI]
    target = await resolver.resolve(WRITE_ENDPOINT)
    assert target == DialTarget(INSTANCE_URI, WRITE_ENDPOINT)
    assert resolver.lookups == [WRITE_ENDPOINT]


async def test_DnsResolver_trims_whitespace_around_record() -> None:
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    resolver.records = ["  " + INSTANCE_URI + " \n"]
    target = await resolver.resolve(WRITE_ENDPOINT)
    assert target == DialTarget(INSTANCE_URI, WRITE_ENDPOINT)


@pytest.mark.parametrize(
    "name", [WRITE_ENDPOINT + ".", "MY-ENDPOINT.Global.AlloyDB-PSA.goog"]
)
async def test_DnsResolver_normalizes_dns_name(name: str) -> None:
    """Equivalent spellings of a DNS name (case, trailing dot) resolve to the
    same target."""
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    resolver.records = [INSTANCE_URI]
    target = await resolver.resolve(name)
    assert target == DialTarget(INSTANCE_URI, WRITE_ENDPOINT)
    assert resolver.lookups == [WRITE_ENDPOINT]


@pytest.mark.parametrize("name", ["not a domain", "localhost", "", "projects/p"])
async def test_DnsResolver_rejects_invalid_name(name: str) -> None:
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    with pytest.raises(ValueError) as exc_info:
        await resolver.resolve(name)
    assert exc_info.value.args[0] == (
        "Arg `instance_uri` must have format: "
        "projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>/instances/<INSTANCE> "
        f"or be a valid DNS domain name, got {name}."
    )
    assert resolver.lookups == []


async def test_DnsResolver_lookup_error() -> None:
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    resolver.error = OSError("dns down")
    with pytest.raises(DnsResolutionError) as exc_info:
        await resolver.resolve(WRITE_ENDPOINT)
    assert exc_info.value.args[0] == (
        f"Failed to look up TXT record for '{WRITE_ENDPOINT}': dns down"
    )
    assert exc_info.value.__cause__ is resolver.error


@pytest.mark.parametrize(
    "records, message",
    [
        (
            [],
            f"Expected exactly 1 TXT record for '{WRITE_ENDPOINT}', found 0.",
        ),
        (
            [INSTANCE_URI, INSTANCE_URI],
            f"Expected exactly 1 TXT record for '{WRITE_ENDPOINT}', found 2.",
        ),
        (
            ["unrelated"],
            f"TXT record for '{WRITE_ENDPOINT}' is not a valid instance URI, "
            "got 'unrelated'.",
        ),
        (
            # a record cannot break up the message
            ["first line\nsecond line"],
            f"TXT record for '{WRITE_ENDPOINT}' is not a valid instance URI, "
            "got 'first line\\nsecond line'.",
        ),
        (
            # nor can a record that would otherwise pass for an instance URI
            [INSTANCE_URI + "\nforged log line"],
            f"TXT record for '{WRITE_ENDPOINT}' is not a valid instance URI, "
            f"got '{INSTANCE_URI}\\nforged log line'.",
        ),
        (
            [INSTANCE_URI + "\ufffd"],
            f"TXT record for '{WRITE_ENDPOINT}' is not a valid instance URI, "
            f"got '{INSTANCE_URI}\ufffd'.",
        ),
        (
            # only the start of a long record is shown
            ["x" * 5000],
            f"TXT record for '{WRITE_ENDPOINT}' is not a valid instance URI, "
            f"got '{'x' * 100}'... (5000 characters).",
        ),
    ],
)
async def test_DnsResolver_invalid_records(records: list[str], message: str) -> None:
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    resolver.records = records
    with pytest.raises(DnsResolutionError) as exc_info:
        await resolver.resolve(WRITE_ENDPOINT)
    assert exc_info.value.args[0] == message


class FakeAnswer:
    """The part of a dnspython answer that the resolver reads."""

    def __init__(self, *records: str) -> None:
        self.rrset: Optional[dns.rrset.RRset] = None
        if records:
            self.rrset = dns.rrset.from_text(
                WRITE_ENDPOINT + ".", 30, "IN", "TXT", *records
            )


class FakeDnspythonResolver:
    """Stands in for dns.asyncresolver.Resolver."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[tuple] = []

    async def resolve(self, qname: str, rdtype: str, **kwargs: Any) -> Any:
        self.calls.append((qname, rdtype, kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def test_DnsResolver_lookup_txt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each TXT record is returned as one value. A record longer than 255
    bytes arrives split into several strings, which are joined."""
    fake = FakeDnspythonResolver(
        FakeAnswer(f'"{INSTANCE_URI[:20]}" "{INSTANCE_URI[20:]}"', '"second"')
    )
    monkeypatch.setattr("dns.asyncresolver.Resolver", lambda: fake)
    resolver = DnsResolver()
    assert await resolver._lookup_txt(WRITE_ENDPOINT) == [INSTANCE_URI, "second"]
    assert fake.calls == [(WRITE_ENDPOINT, "TXT", {"raise_on_no_answer": False})]


async def test_DnsResolver_resolves_with_dnspython(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDnspythonResolver(FakeAnswer(f'"{INSTANCE_URI}"'))
    monkeypatch.setattr("dns.asyncresolver.Resolver", lambda: fake)
    target = await DnsResolver(TEST_ALLOWED_TARGETS).resolve(WRITE_ENDPOINT)
    assert target == DialTarget(INSTANCE_URI, WRITE_ENDPOINT)


async def test_DnsResolver_name_without_txt_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name that exists but has no TXT record (e.g. it only has an A
    record) is reported as having no records, not as a failed lookup."""
    fake = FakeDnspythonResolver(FakeAnswer())
    monkeypatch.setattr("dns.asyncresolver.Resolver", lambda: fake)
    with pytest.raises(DnsResolutionError) as exc_info:
        await DnsResolver(TEST_ALLOWED_TARGETS).resolve(WRITE_ENDPOINT)
    assert exc_info.value.args[0] == (
        f"Expected exactly 1 TXT record for '{WRITE_ENDPOINT}', found 0."
    )


async def test_DnsResolver_name_does_not_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = dns.resolver.NXDOMAIN()
    fake = FakeDnspythonResolver(error)
    monkeypatch.setattr("dns.asyncresolver.Resolver", lambda: fake)
    with pytest.raises(DnsResolutionError) as exc_info:
        await DnsResolver(TEST_ALLOWED_TARGETS).resolve(WRITE_ENDPOINT)
    assert exc_info.value.args[0].startswith(
        f"Failed to look up TXT record for '{WRITE_ENDPOINT}': "
    )
    assert exc_info.value.__cause__ is error


async def test_DnsResolver_creates_dnspython_resolver_once_on_first_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading the system's DNS configuration is put off until a DNS name is
    looked up, and is not repeated."""
    created: list[FakeDnspythonResolver] = []

    def new_resolver() -> FakeDnspythonResolver:
        created.append(FakeDnspythonResolver(FakeAnswer(f'"{INSTANCE_URI}"')))
        return created[-1]

    monkeypatch.setattr("dns.asyncresolver.Resolver", new_resolver)
    resolver = DnsResolver(TEST_ALLOWED_TARGETS)
    await resolver.resolve(INSTANCE_URI)
    assert created == []
    await resolver.resolve(WRITE_ENDPOINT)
    await resolver.resolve(WRITE_ENDPOINT)
    assert len(created) == 1
    assert len(created[0].calls) == 2


async def test_DnsResolver_retries_reading_dns_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A system without a usable DNS configuration fails the lookup, not the
    resolver: the next lookup reads the configuration again."""
    results: list[Any] = [
        dns.resolver.NoResolverConfiguration(),
        FakeDnspythonResolver(FakeAnswer(f'"{INSTANCE_URI}"')),
    ]

    def new_resolver() -> Any:
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("dns.asyncresolver.Resolver", new_resolver)
    resolver = DnsResolver(TEST_ALLOWED_TARGETS)
    with pytest.raises(DnsResolutionError):
        await resolver.resolve(WRITE_ENDPOINT)
    target = await resolver.resolve(WRITE_ENDPOINT)
    assert target == DialTarget(INSTANCE_URI, WRITE_ENDPOINT)


async def test_DnsResolver_does_not_match_overlong_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TXT record comes from DNS, so one that is longer than any instance
    URI is rejected without matching it against the URI pattern."""
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    pattern = MagicMock(wraps=_ALLOWED_TARGET_REGEX)
    monkeypatch.setattr(
        "google.cloud.alloydbconnector.resolver._ALLOWED_TARGET_REGEX", pattern
    )
    resolver.records = [
        "projects/p" + "/locations/r/clusters/c/instances/i" * 200 + ":"
    ]
    with pytest.raises(DnsResolutionError, match="is not a valid instance URI"):
        await resolver.resolve(WRITE_ENDPOINT)
    pattern.fullmatch.assert_not_called()


async def test_DnsResolver_reads_dns_configuration_again_after_failed_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The DNS library reads the system's DNS configuration once, when its
    resolver is created. A lookup may fail because that configuration has
    changed, so the next lookup creates the resolver again."""
    created: list[FakeDnspythonResolver] = []
    results: list[Any] = [OSError("no route to host"), FakeAnswer(f'"{INSTANCE_URI}"')]

    def new_resolver() -> FakeDnspythonResolver:
        created.append(FakeDnspythonResolver(results.pop(0)))
        return created[-1]

    monkeypatch.setattr("dns.asyncresolver.Resolver", new_resolver)
    resolver = DnsResolver(TEST_ALLOWED_TARGETS)
    with pytest.raises(DnsResolutionError, match="no route to host"):
        await resolver.resolve(WRITE_ENDPOINT)
    target = await resolver.resolve(WRITE_ENDPOINT)
    assert target == DialTarget(INSTANCE_URI, WRITE_ENDPOINT)
    assert len(created) == 2


class FakeDnsServer(asyncio.DatagramProtocol):
    """A DNS server that answers queries for TXT records from a table. A name
    that is not in the table does not exist."""

    def __init__(self, records: dict[str, list[str]]) -> None:
        self.records = records
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        # On Python 3.11, _SelectorDatagramTransport does not inherit from
        # asyncio.DatagramTransport (fixed in Python 3.12, CPython gh-90352).
        self.transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: Any) -> None:
        query = dns.message.from_wire(data)
        response = dns.message.make_response(query)
        name = query.question[0].name
        records = self.records.get(name.to_text(omit_final_dot=True))
        if records is None:
            response.set_rcode(dns.rcode.NXDOMAIN)
        elif records:
            response.answer.append(dns.rrset.from_text(name, 30, "IN", "TXT", *records))
        assert self.transport is not None
        self.transport.sendto(response.to_wire(), addr)


async def test_DnsResolver_looks_up_dns_server() -> None:
    """Looks TXT records up on a local DNS server, with no part of the DNS
    library replaced."""
    # too long for a single string of a TXT record
    long_uri = (
        f"projects/{'p' * 100}/locations/us-central1"
        f"/clusters/{'c' * 63}/instances/{'i' * 63}"
    )
    assert len(long_uri) > 255
    records = {
        WRITE_ENDPOINT: [f'"{INSTANCE_URI}"'],
        "long.example.com": [f'"{long_uri[:200]}" "{long_uri[200:]}"'],
        "two-records.example.com": [f'"{INSTANCE_URI}"', '"another record"'],
        "no-txt-record.example.com": [],
    }
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: FakeDnsServer(records), local_addr=("127.0.0.1", 0)
    )
    try:
        dnspython_resolver = dns.asyncresolver.Resolver(configure=False)
        dnspython_resolver.nameservers = ["127.0.0.1"]
        dnspython_resolver.port = transport.get_extra_info("sockname")[1]
        resolver = DnsResolver([*TEST_ALLOWED_TARGETS, f"projects/{'p' * 100}"])
        resolver._resolver = dnspython_resolver

        target = await resolver.resolve(WRITE_ENDPOINT)
        assert target == DialTarget(INSTANCE_URI, WRITE_ENDPOINT)
        target = await resolver.resolve("long.example.com")
        assert target == DialTarget(long_uri, "long.example.com")
        with pytest.raises(DnsResolutionError, match="found 2"):
            await resolver.resolve("two-records.example.com")
        with pytest.raises(DnsResolutionError, match="found 0"):
            await resolver.resolve("no-txt-record.example.com")
        with pytest.raises(DnsResolutionError, match="Failed to look up TXT record"):
            await resolver.resolve("does-not-exist.example.com")
    finally:
        transport.close()


@pytest.mark.parametrize(
    "target",
    [
        "",
        "my-proj",
        "projects/",
        "projects/my-proj/",
        "projects/my-proj/locations/us-central1",
        "projects/my-proj/locations/us-central1/clusters/",
        "projects/my-proj/locations/us-central1/clusters/my-cluster/",
        "projects/my-proj/locations/us-central1/clusters/my-cluster/instances/",
        "projects/my-proj/locations/us-central1/clusters/my-cluster/instances/my-inst/extra",
        "projects/my-proj/clusters/my-cluster",
        " projects/my-proj",
        "projects/my-proj ",
        "projects/my-proj\n",
        "projects/my proj",
        "x/projects/my-proj",
        "projects/:",
        "projects/:my-proj",
        "projects/google.com:",
        "projects/a:b:c",
        "projects/my-proj/locations/us:central1/clusters/my-cluster",
    ],
)
def test_Allowlist_rejects_malformed_targets(target: str) -> None:
    with pytest.raises(ValueError, match="Invalid allowed target"):
        _Allowlist(["projects/other-proj", target])


@pytest.mark.parametrize(
    "targets, match",
    [
        ("", "Allowed targets must be an iterable of target URI strings"),
        (
            "projects/my-proj",
            "Allowed targets must be an iterable of target URI strings",
        ),
        (
            b"projects/my-proj",
            "Allowed targets must be an iterable of target URI strings",
        ),
        (
            bytearray(b"projects/my-proj"),
            "Allowed targets must be an iterable of target URI strings",
        ),
        (["projects/my-proj", 123], "Each allowed target must be a str"),
        (123, "not iterable"),
    ],
)
def test_Allowlist_rejects_invalid_types(targets: Any, match: str) -> None:
    with pytest.raises(TypeError, match=match):
        _Allowlist(targets)


@pytest.mark.parametrize(
    "targets, want",
    [
        ([], False),
        (["projects/my-proj"], True),
        # matching is case-sensitive
        (["projects/MY-PROJ"], False),
        (["projects/other-proj"], False),
        # project prefix is not a match
        (["projects/my-pro"], False),
        (["projects/my-proj/locations/us-central1/clusters/my-cluster"], True),
        # cluster in other region
        (["projects/my-proj/locations/us-east1/clusters/my-cluster"], False),
        # other cluster
        (["projects/my-proj/locations/us-central1/clusters/other-cluster"], False),
        # cluster prefix is not a match
        (["projects/my-proj/locations/us-central1/clusters/my-clust"], False),
        ([INSTANCE_URI], True),
        # instance name prefix is not a match
        (
            [
                "projects/my-proj/locations/us-central1/clusters/my-cluster/instances/my-ins"
            ],
            False,
        ),
        # other instance in cluster
        (
            [
                "projects/my-proj/locations/us-central1/clusters/my-cluster/instances/other-inst"
            ],
            False,
        ),
        # any matching target
        (["projects/other-proj", INSTANCE_URI], True),
    ],
)
def test_Allowlist_allows(targets: list[str], want: bool) -> None:
    allowlist = _Allowlist(targets)
    assert allowlist.allows(INSTANCE_URI) is want


def test_Allowlist_does_not_alias_caller_list() -> None:
    targets = ["projects/my-proj"]
    allowlist = _Allowlist(targets)
    targets.clear()
    targets.append("projects/other-proj")
    assert allowlist.allows(INSTANCE_URI) is True
    assert (
        allowlist.allows(
            "projects/other-proj/locations/us-central1/clusters/my-cluster/instances/my-inst"
        )
        is False
    )


def test_Allowlist_allows_domain_scoped_project() -> None:
    uri = (
        "projects/google.com:my-proj/locations/us-central1"
        "/clusters/my-cluster/instances/my-inst"
    )
    allowlist = _Allowlist(["projects/google.com:my-proj"])
    assert allowlist.allows(uri) is True


@pytest.mark.parametrize(
    "uri",
    [
        "projects/my-proj",
        "projects/my-proj/locations/us-central1/clusters/my-cluster",
        INSTANCE_URI + "/extra",
        "not-a-uri",
    ],
)
def test_Allowlist_rejects_non_instance_uri(uri: str) -> None:
    allowlist = _Allowlist(["projects/my-proj"])
    assert allowlist.allows(uri) is False


@pytest.mark.parametrize(
    "project, want",
    [
        ("123456789", True),
        ("0", True),
        ("my-proj", False),
        ("google.com:my-proj", False),
        ("proj123", False),
        ("", False),
        # Unicode digits are not ASCII project numbers
        ("\u00b9\u00b2\u00b3", False),
        ("\u0661\u0662\u0663", False),
    ],
)
def test_is_project_number(project: str, want: bool) -> None:
    assert _is_project_number(project) is want


async def test_DnsResolver_rejects_disallowed_target() -> None:
    other_uri = "projects/other-proj/locations/us-central1/clusters/my-cluster/instances/my-inst"
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    resolver.records = [other_uri]
    with pytest.raises(DnsResolutionError) as exc_info:
        await resolver.resolve(WRITE_ENDPOINT)
    assert exc_info.value.args[0] == (
        f"TXT record for '{WRITE_ENDPOINT}' points to {other_uri}, "
        "which is not an allowed target."
    )


async def test_DnsResolver_empty_allowlist_rejects_dns_names() -> None:
    resolver = FakeDnsResolver()
    resolver.records = [
        "projects/123456789/locations/us-central1/clusters/my-cluster/instances/my-inst"
    ]
    with pytest.raises(DnsResolutionError) as exc_info:
        await resolver.resolve(WRITE_ENDPOINT)
    msg = exc_info.value.args[0]
    assert "which is not an allowed target" in msg
    # No targets were configured at all, so do not emit the project-ID mismatch hint.
    assert "names the project by number" not in msg


async def test_DnsResolver_rejects_path_traversal_in_txt_record() -> None:
    # A TXT record carrying extra path segments is rejected at TXT validation
    # before allowlist matching, with length truncation intact.
    bad_uri = INSTANCE_URI + "/extra"
    resolver = FakeDnsResolver(TEST_ALLOWED_TARGETS)
    resolver.records = [bad_uri]
    with pytest.raises(DnsResolutionError, match="is not a valid instance URI"):
        await resolver.resolve(WRITE_ENDPOINT)


@pytest.mark.parametrize(
    "targets, record, want_hint",
    [
        (
            ["projects/my-proj"],
            "projects/123456789/locations/us-central1/clusters/my-cluster/instances/my-inst",
            True,
        ),
        (
            ["projects/my-proj", "projects/987654321"],
            "projects/123456789/locations/us-central1/clusters/my-cluster/instances/my-inst",
            False,
        ),
        (
            ["projects/my-proj"],
            "projects/other-proj/locations/us-central1/clusters/my-cluster/instances/my-inst",
            False,
        ),
    ],
)
async def test_DnsResolver_project_number_hint(
    targets: list[str], record: str, want_hint: bool
) -> None:
    resolver = FakeDnsResolver(targets)
    resolver.records = [record]
    with pytest.raises(DnsResolutionError) as exc_info:
        await resolver.resolve(WRITE_ENDPOINT)
    msg = exc_info.value.args[0]
    assert "which is not an allowed target" in msg
    assert ("names the project by number" in msg) is want_hint
    if want_hint:
        assert "e.g. projects/123456789" in msg


def test_build_resolver_custom_callable() -> None:
    """A custom resolver class or factory that does not inherit from
    DnsResolver can be used without dns_allowed_targets, and rejects
    dns_allowed_targets."""

    class CustomResolver(DefaultResolver):
        pass

    sentinel = DefaultResolver()

    def factory() -> DefaultResolver:
        return sentinel

    assert isinstance(_build_resolver(CustomResolver, None), CustomResolver)
    assert _build_resolver(factory, None) is sentinel  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="can only be used with `DnsResolver`"):
        _build_resolver(CustomResolver, TEST_ALLOWED_TARGETS)
    with pytest.raises(ValueError, match="can only be used with `DnsResolver`"):
        _build_resolver(factory, TEST_ALLOWED_TARGETS)  # type: ignore[arg-type]
