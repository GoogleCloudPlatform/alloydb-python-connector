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

import asyncio
import contextvars
import logging
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Optional
import weakref

if TYPE_CHECKING:
    from google.cloud.alloydbconnector.resolver import DefaultResolver
    from google.cloud.alloydbconnector.resolver import DnsResolver

logger = logging.getLogger(name=__name__)

# The longest a single DNS check may take, in seconds, so that a hung lookup
# cannot stall the watcher. A check that times out keeps connections open
# until the next check.
_DNS_CHECK_TIMEOUT = 10


class DnsWatcher:
    """Tracks the connections made through DNS names (e.g. write endpoints)
    and periodically re-resolves the TXT record of each name. Each check
    closes the connections to instances other than the one the name points
    to, so that connection pools reconnect to the new instance.

    Because every check compares each connection to a fresh lookup, a
    connection made with a stale DNS answer, or made while the name moved, is
    closed by the next check.

    A DnsWatcher is deliberately separate from the connection info caches,
    which are keyed by instance URI. Removing a cache (e.g. after a refresh
    error) neither closes nor stops tracking connections made through a DNS
    name.

    Connections are tracked through weak references, so tracking a connection
    never keeps alive one that the application has dropped.

    A DnsWatcher is not thread-safe: use it only from the event loop that the
    connector runs on.

    Args:
        resolver (DefaultResolver | DnsResolver): Resolves a DNS name to the
            instance it points to.
        period (float): The time in seconds between checks. A period of 0
            disables the watcher, which then tracks nothing.
        close_conn (Callable[[Any], None]): Closes a tracked connection.
        is_closed (Callable[[Any], bool]): Reports whether a tracked
            connection is already closed.
    """

    def __init__(
        self,
        resolver: DefaultResolver | DnsResolver,
        period: float,
        close_conn: Callable[[Any], None],
        is_closed: Callable[[Any], bool],
    ) -> None:
        self._resolver = resolver
        self._period = period
        self._close_conn = close_conn
        self._is_closed = is_closed
        # Maps each DNS name to the connections made through it, each paired
        # with the URI of the instance it is connected to.
        self._conns: dict[str, list[tuple[weakref.ref[Any], str]]] = {}
        self._task: Optional[asyncio.Task] = None
        self._stopped = False

    def add(self, name: str, conn: Any, instance_uri: str) -> None:
        """Tracks conn, which was made through the DNS name to instance_uri.

        Does nothing once the watcher is stopped.
        """
        if self._stopped or self._period <= 0:
            return
        try:
            ref = weakref.ref(conn)
        except TypeError:
            logger.debug(
                f"['{name}']: Connection of type {type(conn).__name__} cannot "
                "be tracked, it stays open if the DNS name points to a "
                "different instance"
            )
            return
        # Drop the connections that are gone, so that the list stays bounded
        # by the number of live connections between checks.
        conns = [c for c in self._conns.get(name, []) if c[0]() is not None]
        conns.append((ref, instance_uri))
        self._conns[name] = conns
        if self._task is None or self._task.done():
            # The task outlives the connect call that starts it, so it gets an
            # empty context rather than a copy of the caller's. A copy would
            # keep the caller's context variables (e.g. the data or the trace
            # of one request) alive for as long as the task runs.
            self._task = contextvars.Context().run(asyncio.create_task, self._watch())

    async def _watch(self) -> None:
        """Checks every DNS name once per period, for as long as there are
        connections to watch. add() starts it again when needed."""
        while self._conns:
            await asyncio.sleep(self._period)
            names = list(self._conns)
            # The DNS names are checked concurrently, so that a slow lookup
            # of one name does not hold up the checks of the others.
            results = await asyncio.gather(
                *[self._check(name) for name in names], return_exceptions=True
            )
            for name, result in zip(names, results):
                if isinstance(result, Exception):
                    # An unexpected error must not end the checks.
                    logger.debug(f"['{name}']: DNS name check failed: {result!r}")

    async def _check(self, name: str) -> None:
        """Re-resolves name and closes every tracked connection to an
        instance other than the one the name now points to.

        A failed lookup keeps existing connections open: it is more likely a
        transient DNS error than a change of instance. With no tracked
        connections there is nothing to close, so the lookup is skipped.
        """
        if not self._prune(name):
            return
        try:
            target = await asyncio.wait_for(
                self._resolver.resolve(name), _DNS_CHECK_TIMEOUT
            )
        except Exception as e:
            logger.debug(
                f"['{name}']: DNS name check failed, keeping connections: {e!r}"
            )
            return
        stale = []
        current = []
        # Read the connections again: more may have been added, and the
        # watcher may have been stopped, while the lookup was in progress.
        for ref, instance_uri in self._conns.get(name, []):
            if instance_uri == target.instance_uri:
                current.append((ref, instance_uri))
                continue
            conn = ref()
            if conn is not None:
                stale.append(conn)
        self._set(name, current)
        if not stale:
            return
        logger.debug(
            f"['{name}']: DNS name points to {target.instance_uri}, closing "
            f"{len(stale)} connection(s) to other instances"
        )
        for conn in stale:
            try:
                self._close_conn(conn)
            except Exception as e:
                logger.debug(f"['{name}']: Failed to close connection: {e!r}")

    def _prune(self, name: str) -> bool:
        """Stops tracking the connections made through name that are gone or
        already closed. Reports whether any connection is left."""
        conns = []
        for ref, instance_uri in self._conns.get(name, []):
            conn = ref()
            if conn is not None and not self._is_closed(conn):
                conns.append((ref, instance_uri))
        self._set(name, conns)
        return bool(conns)

    def _set(self, name: str, conns: list[tuple[weakref.ref[Any], str]]) -> None:
        """Replaces the connections tracked for name."""
        if conns:
            self._conns[name] = conns
        else:
            self._conns.pop(name, None)

    async def stop(self) -> None:
        """Ends the periodic DNS checks, cancelling any check in progress,
        without closing any connections."""
        self._stopped = True
        self._conns.clear()
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        # gracefully wait for the task to cancel
        await asyncio.gather(task, return_exceptions=True)
