"""Exclusive lease pool for stateful IMAP connections."""

from __future__ import annotations

import imaplib
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable


IDLE_TIMEOUT_SECONDS = 300.0
SHUTDOWN_TIMEOUT_SECONDS = 10.0
_MUTATING_COMMANDS = frozenset(
    {"append", "copy", "create", "delete", "expunge", "rename", "store"}
)
_CONNECTION_FAILURES = (
    imaplib.IMAP4.abort,
    OSError,
    EOFError,
    ssl.SSLError,
)


@dataclass
class _IdleConnection:
    connection: Any
    released_at: float


class IMAPConnectionLease:
    """Proxy that returns a connection to its pool when logout is called."""

    def __init__(self, pool: IMAPConnectionPool, connection: Any) -> None:
        self._pool = pool
        self._connection = connection
        self.broken = False
        self.mutation_started = False
        self._released = False
        self._force_closed = False

    def __getattr__(self, name: str) -> Any:
        if name == "logout":
            return self.logout
        attribute = getattr(self._connection, name)
        if not callable(attribute):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            if self._released:
                raise RuntimeError("IMAP connection lease has been released")
            if self.broken:
                raise imaplib.IMAP4.abort("IMAP connection lease is unusable")
            if name.casefold() in _MUTATING_COMMANDS:
                self.mutation_started = True
            try:
                return attribute(*args, **kwargs)
            except _CONNECTION_FAILURES:
                self.broken = True
                raise

        return call

    def logout(self) -> tuple[str, list[bytes]]:
        """Release this connection without sending IMAP LOGOUT when healthy."""
        if not self._released:
            self._released = True
            self._pool._release(self)
        return "OK", [b"Connection lease released"]


class IMAPConnectionPool:
    """Bounded pool for one credential-free IMAP account identity key."""

    def __init__(
        self,
        connector: Callable[[], Any],
        max_connections: int,
        on_release: Callable[[bool, bool], None],
        *,
        idle_timeout: float = IDLE_TIMEOUT_SECONDS,
    ) -> None:
        self._connector = connector
        self._max_connections = max_connections
        self._on_release = on_release
        self._idle_timeout = idle_timeout
        self._condition = threading.Condition()
        self._idle: list[_IdleConnection] = []
        self._leased: set[IMAPConnectionLease] = set()
        self._opening = 0
        self._retiring = 0
        self._retiring_connections: dict[int, Any] = {}
        self._closed = False

    def acquire(self) -> IMAPConnectionLease:
        """Lease an idle connection or open one without holding the pool lock."""
        while True:
            expired: list[Any] = []
            lease = None
            create = False
            with self._condition:
                now = time.monotonic()
                while (
                    self._idle and now - self._idle[0].released_at >= self._idle_timeout
                ):
                    connection = self._idle.pop(0).connection
                    expired.append(connection)
                    self._retiring_connections[id(connection)] = connection
                self._retiring += len(expired)

                if expired:
                    pass
                elif self._closed:
                    raise RuntimeError("IMAP connection pool is closed")
                elif self._idle:
                    lease = IMAPConnectionLease(self, self._idle.pop().connection)
                    self._leased.add(lease)
                elif (
                    len(self._leased) + self._opening + self._retiring
                    < self._max_connections
                ):
                    self._opening += 1
                    create = True
                else:
                    self._condition.wait()

            for connection in expired:
                _close_connection(connection)
            if expired:
                with self._condition:
                    self._retiring -= len(expired)
                    for connection in expired:
                        self._retiring_connections.pop(id(connection), None)
                    self._condition.notify_all()
                continue
            if lease is not None:
                return lease
            if not create:
                continue

            try:
                connection = self._connector()
            except Exception as error:
                with self._condition:
                    self._opening -= 1
                    self._condition.notify_all()
                if isinstance(error, _CONNECTION_FAILURES):
                    self._on_release(True, False)
                raise

            with self._condition:
                self._opening -= 1
                if self._closed:
                    close_after_connect = True
                else:
                    lease = IMAPConnectionLease(self, connection)
                    self._leased.add(lease)
                    close_after_connect = False
                self._condition.notify_all()
            if close_after_connect:
                _close_connection(connection)
                raise RuntimeError("IMAP connection pool is closed")
            return lease

    def _release(self, lease: IMAPConnectionLease) -> None:
        close_connection = lease.broken or lease._force_closed
        with self._condition:
            close_connection = close_connection or self._closed
            if not close_connection:
                self._leased.discard(lease)
                self._idle.append(_IdleConnection(lease._connection, time.monotonic()))
                self._condition.notify_all()

        ambiguous = lease.broken and lease.mutation_started
        if close_connection:
            _close_connection(lease._connection)
            with self._condition:
                self._leased.discard(lease)
                self._condition.notify_all()
        self._on_release(lease.broken, ambiguous)

    def close(self, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """Stop new leases, wait boundedly, then force-close remaining sockets."""
        deadline = time.monotonic() + timeout
        with self._condition:
            if self._closed:
                return
            self._closed = True
            idle_connections = [item.connection for item in self._idle]
            self._idle.clear()
            self._condition.notify_all()
            while self._leased or self._opening or self._retiring:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(remaining)
            outstanding = list(self._leased)
            retiring_connections = list(self._retiring_connections.values())
            for lease in outstanding:
                lease._force_closed = True

        for connection in idle_connections:
            _close_connection(connection)
        for lease in outstanding:
            _close_connection(lease._connection)
        for connection in retiring_connections:
            _close_connection(connection)


def _close_connection(connection: Any) -> None:
    """Close the socket directly so a stalled command cannot block shutdown."""
    try:
        connection.shutdown()
        return
    except Exception:
        pass
    try:
        connection.logout()
    except Exception:
        pass
