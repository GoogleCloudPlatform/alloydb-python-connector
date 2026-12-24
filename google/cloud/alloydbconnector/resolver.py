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

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING
from typing import Iterable
from typing import Optional

from google.cloud.alloydbconnector.exceptions import DnsResolutionError
from google.cloud.alloydbconnector.instance import INSTANCE_URI_REGEX

if TYPE_CHECKING:
    import dns.asyncresolver

# Matches a well-formed domain name in accordance with RFC 1035, RFC 1123 and
# RFC 2181. A trailing dot is permitted.
_DOMAIN_NAME_REGEX = re.compile(
    r"(?:[_a-z0-9](?:[_a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?)?"
)
# the longest domain name, without the trailing dot
_MAX_DOMAIN_NAME_LENGTH = 253

# A TXT record comes from DNS, so it is checked more strictly than an instance
# URI that the application passes: it may only be made of the characters that
# instance URIs are made of, and may not be longer than any instance URI is.
_TXT_RECORD_REGEX = re.compile(r"[A-Za-z0-9_.:/-]+")
_MAX_TXT_RECORD_LENGTH = 512
# how much of an invalid TXT record an error message shows
_MAX_TXT_RECORD_SHOWN = 100

# Matches a project URI (projects/<PROJECT>), a cluster URI
# (projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>), or an instance
# URI. Like INSTANCE_URI_REGEX, it permits legacy "domain-scoped" projects
# (e.g. "google.com:PROJECT").
_ALLOWED_TARGET_REGEX = re.compile(
    r"projects/([^/:\s]+(?::[^/:\s]+)?)"
    r"(?:/locations/([^/:\s]+)/clusters/([^/:\s]+)(?:/instances/([^/:\s]+))?)?"
)


@dataclass(frozen=True)
class _AllowedTarget:
    """A project, cluster, or instance that a DNS name may resolve to.

    Empty fields match any value.
    """

    project: str
    region: str = ""
    cluster: str = ""
    name: str = ""

    def matches(self, project: str, region: str, cluster: str, name: str) -> bool:
        """Reports whether the instance belongs to this target."""
        if self.project != project:
            return False
        if self.cluster and (self.region != region or self.cluster != cluster):
            return False
        return not self.name or self.name == name


def _is_project_number(project: str) -> bool:
    """Reports whether project is a project number rather than a project ID.

    Project IDs must start with a letter, so an all-ASCII-digit project is a
    number.
    """
    return bool(project) and project.isascii() and project.isdigit()


def _coerce_allowed_targets(targets: Iterable[str]) -> tuple[str, ...]:
    """Converts an iterable of allowed target URIs to a tuple, rejecting single
    strings and byte sequences."""
    if isinstance(targets, (str, bytes, bytearray)):
        raise TypeError(
            "Allowed targets must be an iterable of target URI strings, "
            f"not {type(targets).__name__}."
        )
    return tuple(targets)


class _Allowlist:
    """Holds the projects, clusters, and instances that DNS names may resolve
    to. An empty allowlist allows no instances."""

    def __init__(self, targets: Iterable[str] = ()) -> None:
        parsed: list[_AllowedTarget] = []
        for target in _coerce_allowed_targets(targets):
            if not isinstance(target, str):
                raise TypeError(
                    f"Each allowed target must be a str, got {type(target).__name__}."
                )
            match = _ALLOWED_TARGET_REGEX.fullmatch(target)
            if match is None:
                raise ValueError(
                    "Invalid allowed target, expected projects/<PROJECT>, "
                    "projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>, or "
                    "projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>/instances/<INSTANCE>, "
                    f"got {target!r}."
                )
            parsed.append(
                _AllowedTarget(
                    project=match.group(1),
                    region=match.group(2) or "",
                    cluster=match.group(3) or "",
                    name=match.group(4) or "",
                )
            )
        self._targets: tuple[_AllowedTarget, ...] = tuple(parsed)

    def __bool__(self) -> bool:
        return bool(self._targets)

    def allows(self, instance_uri: str) -> bool:
        """Reports whether instance_uri is an allowed instance or belongs to
        an allowed project or cluster."""
        match = _ALLOWED_TARGET_REGEX.fullmatch(instance_uri)
        if match is None or match.group(4) is None:
            return False
        return any(
            target.matches(
                match.group(1), match.group(2), match.group(3), match.group(4)
            )
            for target in self._targets
        )

    def has_project_number(self) -> bool:
        """Reports whether any target names its project by number."""
        return any(_is_project_number(target.project) for target in self._targets)


def _is_valid_domain(name: str) -> bool:
    """Reports whether name is a well-formed domain name."""
    return (
        len(name.removesuffix(".")) <= _MAX_DOMAIN_NAME_LENGTH
        and _DOMAIN_NAME_REGEX.fullmatch(name.lower()) is not None
    )


def _normalize_domain(name: str) -> str:
    """Lowercases name and strips a trailing dot, so that equivalent spellings
    of a DNS name are watched together and share a TLS server name."""
    return name.lower().removesuffix(".")


@dataclass(frozen=True)
class DialTarget:
    """The result of resolving the instance string passed to connect.

    It keeps the identity of the instance (instance_uri) separate from how the
    caller addressed it (domain_name), so that the instance URI stays a pure
    identity that is safe to use as a cache or metrics key.
    """

    # The URI of the AlloyDB instance.
    instance_uri: str
    # The normalized DNS name (lowercase, no trailing dot) that resolved to
    # instance_uri, e.g. a write endpoint. Empty when the caller passed an
    # instance URI.
    domain_name: str = ""


class DefaultResolver:
    """DefaultResolver accepts instance URIs only. It does not use DNS."""

    async def resolve(self, name: str) -> DialTarget:
        """Returns name as the URI of the instance to connect to.

        The URI is validated by the connection info cache created for it.
        """
        return DialTarget(instance_uri=name)


class DnsResolver:
    """DnsResolver accepts an instance URI, or a DNS name (e.g. an AlloyDB
    write endpoint) whose TXT record holds the URI of an allowed instance.

    A DNS name must resolve to an instance that ``allowed_targets`` permits;
    instance URIs passed directly to ``resolve`` are accepted as is. With no
    ``allowed_targets``, no DNS names are permitted.

    Args:
        allowed_targets (Iterable[str]): Project URIs (``projects/<PROJECT>``),
            cluster URIs
            (``projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>``), or
            instance URIs
            (``projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>/instances/<INSTANCE>``)
            that DNS names may resolve to.

    Raises:
        TypeError: ``allowed_targets`` is a single string/bytes object or
            contains a non-string target.
        ValueError: A target in ``allowed_targets`` is malformed.
    """

    def __init__(self, allowed_targets: Iterable[str] = ()) -> None:
        # Guards against a tampered or misconfigured TXT record redirecting
        # connections to an unintended instance.
        self._allowlist = _Allowlist(allowed_targets)
        # Created on the first lookup. Reading the system's DNS configuration
        # can fail, which must not affect a connector that is only ever given
        # instance URIs.
        self._resolver: Optional[dns.asyncresolver.Resolver] = None

    async def resolve(self, name: str) -> DialTarget:
        """Returns the instance that name refers to.

        Args:
            name (str): An instance URI, or a valid domain name whose TXT
                record holds the URI of an allowed instance.

        Raises:
            ValueError: name is neither an instance URI nor a valid domain
                name.
            DnsResolutionError: The TXT record of the domain name could not
                be looked up, does not hold exactly one instance URI, or
                points to an instance that is not allowed.
        """
        if INSTANCE_URI_REGEX.fullmatch(name) is not None:
            return DialTarget(instance_uri=name)
        if not _is_valid_domain(name):
            raise ValueError(
                "Arg `instance_uri` must have format: "
                "projects/<PROJECT>/locations/<REGION>/clusters/<CLUSTER>/instances/<INSTANCE> "
                f"or be a valid DNS domain name, got {name}."
            )
        domain_name = _normalize_domain(name)
        instance_uri = await self._query_txt(domain_name)
        if not self._allowlist.allows(instance_uri):
            msg = (
                f"TXT record for '{domain_name}' points to {instance_uri}, "
                "which is not an allowed target"
            )
            # AlloyDB write endpoint TXT records name the project by number,
            # while users often write the project ID. Matching is exact, so
            # point out the likely mismatch.
            match = _ALLOWED_TARGET_REGEX.fullmatch(instance_uri)
            project = match.group(1) if match is not None else ""
            if (
                self._allowlist
                and _is_project_number(project)
                and not self._allowlist.has_project_number()
            ):
                msg += (
                    "; the record names the project by number, so allowed "
                    f"targets must too (e.g. projects/{project}) rather than "
                    "by project ID"
                )
            raise DnsResolutionError(f"{msg}.")
        return DialTarget(instance_uri=instance_uri, domain_name=domain_name)

    async def _query_txt(self, domain_name: str) -> str:
        """Returns the instance URI held by the TXT record of domain_name.

        AlloyDB write endpoints publish exactly one TXT record holding the URI
        of the instance they point to.
        """
        try:
            records = await self._lookup_txt(domain_name)
        except Exception as e:
            raise DnsResolutionError(
                f"Failed to look up TXT record for '{domain_name}': {e}"
            ) from e
        if len(records) != 1:
            raise DnsResolutionError(
                f"Expected exactly 1 TXT record for '{domain_name}', "
                f"found {len(records)}."
            )
        instance_uri = records[0].strip()
        match = (
            _ALLOWED_TARGET_REGEX.fullmatch(instance_uri)
            if len(instance_uri) <= _MAX_TXT_RECORD_LENGTH
            and _TXT_RECORD_REGEX.fullmatch(instance_uri) is not None
            else None
        )
        if match is None or match.group(4) is None:
            # Quote what is shown of the record and limit its length, so that
            # it can neither break up nor flood a log.
            shown = repr(instance_uri[:_MAX_TXT_RECORD_SHOWN])
            if len(instance_uri) > _MAX_TXT_RECORD_SHOWN:
                shown += f"... ({len(instance_uri)} characters)"
            raise DnsResolutionError(
                f"TXT record for '{domain_name}' is not a valid instance URI, "
                f"got {shown}."
            )
        return instance_uri

    async def _lookup_txt(self, domain_name: str) -> list[str]:
        """Returns the value of each TXT record of domain_name."""
        if self._resolver is None:
            # Imported here to keep the cost of importing dnspython away from
            # applications that never connect through a DNS name.
            import dns.asyncresolver

            self._resolver = dns.asyncresolver.Resolver()
        try:
            # A name that exists but has no TXT record is reported as zero
            # records rather than as a failed lookup.
            answer = await self._resolver.resolve(
                domain_name, "TXT", raise_on_no_answer=False
            )
        except Exception:
            # The resolver reads the system's DNS configuration when it is
            # created. In case the lookup failed because that configuration
            # has changed, the next lookup reads it again.
            self._resolver = None
            raise
        if answer.rrset is None:
            return []
        # The value of a TXT record longer than 255 bytes is split into
        # several strings.
        return [
            b"".join(rdata.strings).decode("utf-8", errors="replace")
            for rdata in answer.rrset
        ]


def _build_resolver(
    resolver: Optional[type[DefaultResolver] | type[DnsResolver]],
    dns_allowed_targets: Optional[Iterable[str]],
) -> DefaultResolver | DnsResolver:
    """Validates resolver and dns_allowed_targets and builds the resolver."""
    if resolver is None:
        if dns_allowed_targets is None:
            return DefaultResolver()
        targets = _coerce_allowed_targets(dns_allowed_targets)
        if not targets:
            raise ValueError(
                "DNS resolution requires at least one target in `dns_allowed_targets`."
            )
        return DnsResolver(targets)

    if not callable(resolver):
        raise TypeError(
            "Arg `resolver` must be a resolver class, such as "
            f"DnsResolver, and not an instance of one, got {resolver!r}."
        )

    if isinstance(resolver, type) and issubclass(resolver, DnsResolver):
        if dns_allowed_targets is None:
            raise ValueError(
                "DNS resolution requires at least one target in `dns_allowed_targets`."
            )
        targets = _coerce_allowed_targets(dns_allowed_targets)
        if not targets:
            raise ValueError(
                "DNS resolution requires at least one target in `dns_allowed_targets`."
            )
        return resolver(targets)

    if dns_allowed_targets is not None:
        raise ValueError(
            "Arg `dns_allowed_targets` can only be used with `DnsResolver`."
        )
    return resolver()
