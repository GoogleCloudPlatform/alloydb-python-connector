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
import contextvars
import gc
from typing import Any
from typing import AsyncIterator
from typing import Callable
from typing import Optional
import weakref

from mocks import WRITE_ENDPOINT
import pytest

from google.cloud.alloydbconnector.dns_watcher import DnsWatcher
from google.cloud.alloydbconnector.resolver import DialTarget

URI_1 = "projects/my-proj/locations/us-central1/clusters/my-cluster/instances/my-inst"
URI_2 = "projects/my-proj/locations/us-east1/clusters/my-cluster-2/instances/my-inst-2"


class FakeConn:
    """Records whether it has been closed."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeResolver:
    """Resolves every DNS name to a canned instance or error."""

    def __init__(self, instance_uri: str) -> None:
        self.instance_uri = instance_uri
        self.error: Optional[Exception] = None
        # the DNS names that were resolved
        self.lookups: list[str] = []

    async def resolve(self, name: str) -> DialTarget:
        self.lookups.append(name)
        if self.error is not None:
            raise self.error
        return DialTarget(self.instance_uri, name)


class BlockingResolver(FakeResolver):
    """A resolver whose lookups do not finish until they are released."""

    def __init__(self, instance_uri: str) -> None:
        super().__init__(instance_uri)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def resolve(self, name: str) -> DialTarget:
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return await super().resolve(name)


@pytest.fixture
async def new_watcher() -> AsyncIterator[Callable[..., DnsWatcher]]:
    """Creates watchers that track FakeConns, and stops them after the test."""
    watchers: list[DnsWatcher] = []

    # The default period is long enough that only explicit checks run.
    def new(resolver: Any, period: float = 3600) -> DnsWatcher:
        watcher = DnsWatcher(
            resolver, period, lambda conn: conn.close(), lambda conn: conn.closed
        )
        watchers.append(watcher)
        return watcher

    yield new
    for watcher in watchers:
        await watcher.stop()


async def eventually(predicate: Callable[[], bool], timeout: float = 5) -> bool:
    """Reports whether predicate becomes true within the timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.001)
    return True


async def test_check_keeps_connections_to_the_same_instance(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    resolver = FakeResolver(URI_1)
    watcher = new_watcher(resolver)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    await watcher._check(WRITE_ENDPOINT)

    assert not conn.closed
    assert resolver.lookups == [WRITE_ENDPOINT]


async def test_check_closes_connections_to_a_different_instance(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    resolver = FakeResolver(URI_1)
    watcher = new_watcher(resolver)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    resolver.instance_uri = URI_2
    await watcher._check(WRITE_ENDPOINT)

    assert conn.closed
    assert watcher._conns == {}


async def test_check_keeps_connections_when_lookup_fails(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """A failed lookup is more likely a transient DNS error than a change of
    instance."""
    resolver = FakeResolver(URI_2)
    resolver.error = OSError("DNS unavailable")
    watcher = new_watcher(resolver)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    await watcher._check(WRITE_ENDPOINT)

    assert not conn.closed
    # the connection is still tracked: the next successful check closes it
    resolver.error = None
    await watcher._check(WRITE_ENDPOINT)
    assert conn.closed


async def test_check_keeps_connections_when_lookup_hangs(
    new_watcher: Callable[..., DnsWatcher], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lookup that never returns must not stall the watcher."""
    monkeypatch.setattr(
        "google.cloud.alloydbconnector.dns_watcher._DNS_CHECK_TIMEOUT", 0.01
    )
    resolver = BlockingResolver(URI_2)
    watcher = new_watcher(resolver)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    await asyncio.wait_for(watcher._check(WRITE_ENDPOINT), timeout=5)

    assert resolver.cancelled
    assert not conn.closed
    assert WRITE_ENDPOINT in watcher._conns


async def test_check_closes_only_stale_connections(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """During a switchover a DNS name can have connections to both the old
    and the new instance. Only connections to the old instance are closed."""
    resolver = FakeResolver(URI_2)
    watcher = new_watcher(resolver)
    old_conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, old_conn, URI_1)
    new_conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, new_conn, URI_2)

    await watcher._check(WRITE_ENDPOINT)

    assert old_conn.closed
    assert not new_conn.closed
    # only the connection to the new instance is still tracked
    assert [(ref(), uri) for ref, uri in watcher._conns[WRITE_ENDPOINT]] == [
        (new_conn, URI_2)
    ]


async def test_check_closes_connection_added_during_lookup(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """Every check compares each connection to a fresh lookup, including the
    connections made, with a stale DNS answer, while that lookup was in
    progress."""
    resolver = BlockingResolver(URI_2)
    watcher = new_watcher(resolver)
    old_conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, old_conn, URI_1)

    check = asyncio.create_task(watcher._check(WRITE_ENDPOINT))
    await asyncio.wait_for(resolver.started.wait(), timeout=5)
    late_conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, late_conn, URI_1)
    new_conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, new_conn, URI_2)
    resolver.release.set()
    await check

    assert old_conn.closed
    assert late_conn.closed
    assert not new_conn.closed


async def test_check_closes_remaining_connections_when_a_close_fails() -> None:
    bad_conn = FakeConn()

    def close_conn(conn: FakeConn) -> None:
        if conn is bad_conn:
            raise OSError("close failed")
        conn.close()

    watcher = DnsWatcher(
        FakeResolver(URI_2), 3600, close_conn, lambda conn: conn.closed
    )
    try:
        watcher.add(WRITE_ENDPOINT, bad_conn, URI_1)
        conn = FakeConn()
        watcher.add(WRITE_ENDPOINT, conn, URI_1)

        await watcher._check(WRITE_ENDPOINT)

        assert conn.closed
        assert watcher._conns == {}
    finally:
        await watcher.stop()


async def test_check_skips_lookup_without_connections(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """With no open connections there is nothing to close, so the DNS name is
    not looked up."""
    resolver = FakeResolver(URI_1)
    watcher = new_watcher(resolver)

    # a DNS name that was never connected to
    await watcher._check(WRITE_ENDPOINT)
    assert resolver.lookups == []

    # a connection the application closed
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)
    await watcher._check(WRITE_ENDPOINT)
    assert resolver.lookups == [WRITE_ENDPOINT]
    conn.close()
    await watcher._check(WRITE_ENDPOINT)
    assert resolver.lookups == [WRITE_ENDPOINT]
    assert watcher._conns == {}


async def test_connections_are_not_kept_alive(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """Tracking a connection must not stop it from being garbage collected
    when the application drops it without closing it."""
    resolver = FakeResolver(URI_2)
    watcher = new_watcher(resolver)
    conn = FakeConn()
    ref = weakref.ref(conn)
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    del conn
    gc.collect()

    assert ref() is None
    await watcher._check(WRITE_ENDPOINT)
    assert resolver.lookups == []
    assert watcher._conns == {}


async def test_add_drops_connections_that_are_gone(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """Between checks, the tracked connections are bounded by the number of
    live connections, not by the number of connections ever made."""
    watcher = new_watcher(FakeResolver(URI_1))
    for _ in range(50):
        watcher.add(WRITE_ENDPOINT, FakeConn(), URI_1)
    gc.collect()

    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    assert [ref() for ref, _ in watcher._conns[WRITE_ENDPOINT]] == [conn]


async def test_add_ignores_connection_that_cannot_be_weakly_referenced(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    watcher = new_watcher(FakeResolver(URI_1))
    watcher.add(WRITE_ENDPOINT, object(), URI_1)
    assert watcher._conns == {}
    assert watcher._task is None


async def test_checks_periodically(new_watcher: Callable[..., DnsWatcher]) -> None:
    resolver = FakeResolver(URI_1)
    watcher = new_watcher(resolver, period=0.001)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    resolver.instance_uri = URI_2

    assert await eventually(lambda: conn.closed)


async def test_checks_each_dns_name(new_watcher: Callable[..., DnsWatcher]) -> None:
    """Only the connections made through the DNS name that moved are
    closed."""
    other_endpoint = "other-endpoint.global.alloydb-psa.goog"

    class PerNameResolver:
        targets = {WRITE_ENDPOINT: URI_1, other_endpoint: URI_1}

        async def resolve(self, name: str) -> DialTarget:
            return DialTarget(self.targets[name], name)

    resolver = PerNameResolver()
    watcher = new_watcher(resolver, period=0.001)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)
    other_conn = FakeConn()
    watcher.add(other_endpoint, other_conn, URI_1)

    resolver.targets[other_endpoint] = URI_2

    assert await eventually(lambda: other_conn.closed)
    assert not conn.closed


async def test_slow_lookup_does_not_hold_up_other_dns_names(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """The DNS names are checked concurrently: a name whose lookup does not
    complete must not keep the connections made through another name
    open."""
    slow_endpoint = "slow-endpoint.global.alloydb-psa.goog"

    class Resolver:
        async def resolve(self, name: str) -> DialTarget:
            if name == slow_endpoint:
                await asyncio.Event().wait()
            return DialTarget(URI_2, name)

    watcher = new_watcher(Resolver(), period=0.001)
    slow_conn = FakeConn()
    watcher.add(slow_endpoint, slow_conn, URI_1)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    assert await eventually(lambda: conn.closed)
    assert not slow_conn.closed


async def test_keeps_checking_after_failed_lookup(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    resolver = FakeResolver(URI_2)
    resolver.error = OSError("DNS unavailable")
    watcher = new_watcher(resolver, period=0.001)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)

    assert await eventually(lambda: len(resolver.lookups) >= 2)
    assert not conn.closed
    resolver.error = None

    assert await eventually(lambda: conn.closed)


async def test_keeps_checking_after_unexpected_error() -> None:
    """An error that a check does not expect, here from asking a connection
    whether it is closed, must not end the checks."""
    broken = True

    def is_closed(conn: FakeConn) -> bool:
        if broken:
            raise RuntimeError("unexpected")
        return conn.closed

    resolver = FakeResolver(URI_2)
    watcher = DnsWatcher(resolver, 0.001, lambda conn: conn.close(), is_closed)
    try:
        conn = FakeConn()
        watcher.add(WRITE_ENDPOINT, conn, URI_1)
        task = watcher._task
        assert task is not None

        # let a few checks fail
        await asyncio.sleep(0.05)
        assert not task.done()
        assert not conn.closed
        broken = False

        assert await eventually(lambda: conn.closed)
    finally:
        await watcher.stop()


async def test_watch_task_runs_only_while_connections_are_tracked(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    watcher = new_watcher(FakeResolver(URI_1), period=0.001)
    assert watcher._task is None

    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)
    task = watcher._task
    assert task is not None

    # with the last connection closed, there is nothing left to check
    conn.close()
    assert await eventually(task.done)
    assert watcher._conns == {}

    # tracking a new connection starts the checks again
    other_conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, other_conn, URI_1)
    assert watcher._task is not task
    assert watcher._task is not None and not watcher._task.done()


async def test_watch_task_does_not_keep_the_context_of_its_caller(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """The checks run in a task that outlives the connect call that starts
    it. The task must not hold on to the context variables of that call, e.g.
    the data or the trace of the request that made the first connection."""
    request_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
        "request_id", default=None
    )
    seen: list[Optional[str]] = []

    class Resolver(FakeResolver):
        async def resolve(self, name: str) -> DialTarget:
            seen.append(request_id.get())
            return await super().resolve(name)

    watcher = new_watcher(Resolver(URI_1), period=0.001)
    conn = FakeConn()

    async def handle_request() -> None:
        request_id.set("request-1")
        watcher.add(WRITE_ENDPOINT, conn, URI_1)

    await asyncio.create_task(handle_request())

    assert await eventually(lambda: len(seen) > 0)
    assert seen[0] is None


async def test_period_of_zero_disables_watching(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    watcher = new_watcher(FakeResolver(URI_1), period=0)
    watcher.add(WRITE_ENDPOINT, FakeConn(), URI_1)
    assert watcher._conns == {}
    assert watcher._task is None


async def test_stop_cancels_check_and_keeps_connections(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """Stopping the watcher cancels a check in progress and closes
    nothing."""
    # The resolver would report a different instance, but blocks until the
    # check is cancelled.
    resolver = BlockingResolver(URI_2)
    watcher = new_watcher(resolver, period=0.001)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)
    task = watcher._task
    assert task is not None

    await asyncio.wait_for(resolver.started.wait(), timeout=5)
    # stopping does not wait for the lookup to time out
    await asyncio.wait_for(watcher.stop(), timeout=5)

    assert resolver.cancelled
    assert task.done()
    assert watcher._task is None
    assert not conn.closed


async def test_stop_keeps_connections_when_lookup_completes(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """A lookup that still completes after the watcher is stopped, here by
    ignoring its cancellation, must not close anything."""

    class StubbornResolver(BlockingResolver):
        async def resolve(self, name: str) -> DialTarget:
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                pass
            return DialTarget(self.instance_uri, name)

    resolver = StubbornResolver(URI_2)
    watcher = new_watcher(resolver, period=0.001)
    conn = FakeConn()
    watcher.add(WRITE_ENDPOINT, conn, URI_1)
    task = watcher._task
    assert task is not None

    await asyncio.wait_for(resolver.started.wait(), timeout=5)
    await asyncio.wait_for(watcher.stop(), timeout=5)

    assert task.done()
    assert not conn.closed


async def test_add_after_stop_does_nothing(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    """A connect racing with close must not start checks that nothing
    stops."""
    watcher = new_watcher(FakeResolver(URI_1), period=0.001)
    await watcher.stop()

    watcher.add(WRITE_ENDPOINT, FakeConn(), URI_1)

    assert watcher._conns == {}
    assert watcher._task is None


async def test_stop_can_be_called_more_than_once(
    new_watcher: Callable[..., DnsWatcher],
) -> None:
    watcher = new_watcher(FakeResolver(URI_1), period=0.001)
    watcher.add(WRITE_ENDPOINT, FakeConn(), URI_1)
    await watcher.stop()
    await watcher.stop()
