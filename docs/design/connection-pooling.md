# IMAP connection pooling design note

**Status:** design only. Armin reviews this note before any pooling implementation.

## Current behavior

`Core` lazily creates one provider adapter per provider. The IMAP adapter caches account configuration and special-folder discovery, but each operation opens an IMAP connection, authenticates, performs its work, and logs out. Socket operations now have a bounded timeout. This avoids sharing mutable IMAP selected-folder state between calls, at the cost of a TCP/TLS and authentication round trip for each operation.

## Pooling model

A future pool should be owned by the IMAP adapter and keyed by account identity plus host, port, TLS mode, username, and authentication method. The account key must not include a bearer token or password. Connections should be created lazily, have a configurable maximum per account, and be leased exclusively to one operation at a time. A lease must return a healthy connection or retire a failed one in `finally`; idle connections should expire, and adapter shutdown should close every pooled connection.

The pool should preserve the current separation between a cached adapter and its connections. Whether the default maximum is one connection per account or a small configurable number remains an open design decision. A single connection minimizes authentication overhead but serializes concurrent operations; multiple connections increase server load and need a clear bound.

## Dropped connections and retries

The pool must detect EOF, `imaplib.abort`, socket timeout, and protocol failures that leave a connection unusable. It should remove and close that connection; the next lease can establish a fresh authenticated connection. It must not return a failed connection to the idle pool.

Automatic replay needs operation-specific rules. Read-only LIST, STATUS, SELECT, SEARCH, and FETCH calls are generally safe to retry once on a new connection. A timeout during APPEND, STORE, COPY, MOVE, or SMTP submission can leave the server-side outcome unknown; the client must not blindly replay those mutations because that can create duplicates or repeat an action. Report the ambiguous failure and let a caller inspect state before retrying.

## Gmail OAuth expiry

Each newly created connection must obtain a current access token through Core immediately before XOAUTH2 authentication. A token refresh does not reauthenticate an already-open IMAP session. If Gmail rejects a pooled connection after token expiry, retire it, refresh through the existing token path, and authenticate a new connection. Concurrent refreshes for the same account should be coalesced or serialized using the credential store's existing lock discipline. The pool must never retain or log token values.

## Thread safety and the async REST server

REST handlers are async functions that currently call synchronous Core and IMAP methods. A synchronous IMAP operation blocks the event loop until it completes or times out. Pooling alone does not fix this. Before pooling, decide whether provider calls move to a worker thread or the REST handlers become synchronous so FastAPI can dispatch them off the event loop.

An IMAP connection is stateful: SELECT changes the selected mailbox, and imaplib does not support concurrent commands on one connection. A pool must grant a connection to only one thread/task at a time and guard pool bookkeeping with a lock. Never hold the pool lock across network I/O; use a lease/reservation so unrelated accounts can proceed. Shutdown must wait for or safely retire outstanding leases before closing sockets. MCP tool calls may also overlap, so the same exclusive-lease rule applies beyond REST.

## Decisions required before implementation

- Per-account connection limit and idle lifetime.
- Whether to offload synchronous provider calls from async REST handlers.
- Which read operations, if any, may retry once after reconnect.
- Shutdown behavior when a request still holds a lease.
- Whether pooling is enabled by default or introduced behind an account-level setting.
