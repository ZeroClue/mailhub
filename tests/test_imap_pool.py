from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from mailhub.imap_pool import IMAPConnectionPool


def test_shutdown_waits_then_force_closes_outstanding_lease():
    connection = type("Connection", (), {"shutdown": lambda self: None})()
    closed = threading.Event()
    connection.shutdown = closed.set
    pool = IMAPConnectionPool(lambda: connection, 1, lambda *_: None)
    lease = pool.acquire()

    pool.close(timeout=0.01)

    assert closed.is_set()
    lease.logout()
    try:
        pool.acquire()
    except RuntimeError as error:
        assert "closed" in str(error)
    else:
        raise AssertionError("closed pool must reject new leases")


def test_pool_can_lease_up_to_configured_limit():
    connections = []

    class Connection:
        def shutdown(self):
            pass

    def connect():
        connection = Connection()
        connections.append(connection)
        return connection

    pool = IMAPConnectionPool(connect, 3, lambda *_: None)
    leases = [pool.acquire() for _ in range(3)]

    assert len(connections) == 3
    assert len({id(lease._connection) for lease in leases}) == 3

    for lease in leases:
        lease.logout()
    pool.close(timeout=0.01)


def test_retiring_connection_counts_against_pool_limit():
    close_started = threading.Event()
    finish_close = threading.Event()
    connections = []

    class Connection:
        def __init__(self, index):
            self.index = index

        def shutdown(self):
            if self.index == 0:
                close_started.set()
                assert finish_close.wait(timeout=2)

    def connect():
        connection = Connection(len(connections))
        connections.append(connection)
        return connection

    pool = IMAPConnectionPool(connect, 1, lambda *_: None)
    first = pool.acquire()
    first.broken = True

    with ThreadPoolExecutor(max_workers=2) as executor:
        releasing = executor.submit(first.logout)
        assert close_started.wait(timeout=1)
        acquiring = executor.submit(pool.acquire)
        with pytest.raises(TimeoutError):
            acquiring.result(timeout=0.05)
        finish_close.set()
        releasing.result(timeout=1)
        second = acquiring.result(timeout=1)

    assert len(connections) == 2
    second.logout()
    pool.close(timeout=0.01)


def test_shutdown_force_closes_socket_expiring_outside_pool_lock():
    first_close_started = threading.Event()
    allow_first_close = threading.Event()
    force_closed = threading.Event()
    close_lock = threading.Lock()
    calls = 0

    class Connection:
        def shutdown(self):
            nonlocal calls
            with close_lock:
                calls += 1
                call = calls
            if call == 1:
                first_close_started.set()
                assert allow_first_close.wait(timeout=2)
            else:
                force_closed.set()

    connection = Connection()
    pool = IMAPConnectionPool(
        lambda: connection, 1, lambda *_: None, idle_timeout=0.001
    )
    pool.acquire().logout()
    time.sleep(0.01)

    with ThreadPoolExecutor(max_workers=1) as executor:
        acquiring = executor.submit(pool.acquire)
        assert first_close_started.wait(timeout=1)
        pool.close(timeout=0.01)
        assert force_closed.is_set()
        allow_first_close.set()
        with pytest.raises(RuntimeError, match="closed"):
            acquiring.result(timeout=1)
