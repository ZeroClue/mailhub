# IMAP connection pooling design note

**Status:** approved and implemented in 0.1.31.

## Pooling model

The pool is owned by the IMAP adapter and keyed by account identity plus host,
port, TLS mode, username, and authentication method. The key excludes passwords
and bearer tokens. Connections are created lazily and leased exclusively to one
operation at a time. Pooling is opt-in per account with `pool_enabled = true`;
unset accounts keep the 0.1.30 per-operation behavior. The default maximum is
one connection per account. `pool_max` accepts 1 through 3 and defaults to 1.
Idle connections expire after five minutes.

Pool bookkeeping uses a condition lock, but connection creation, commands, and
socket close operations happen outside that lock. A healthy lease returns its
connection to the idle pool in `finally`; a broken lease retires its connection.
The IMAP connection key never contains a bearer token or password, and the pool
does not log or retain access tokens.

## Dropped connections and retries

The pool retires connections on EOF, `imaplib.abort`, socket timeout, and
transport errors. The next lease can establish a fresh authenticated
connection. Read-only LIST, STATUS, SELECT, SEARCH, and FETCH operations retry
once after connection loss on a fresh lease.

APPEND, STORE, COPY, MOVE, folder mutation, and SMTP submission are never
replayed after a connection failure. The operation reports that its server-side
outcome may be ambiguous so the caller can inspect state before retrying.

## Gmail OAuth expiry

Each new IMAP connection obtains a current access token through Core immediately
before XOAUTH2 authentication. If Gmail rejects a token, MailHub retires that
connection, refreshes the rejected token, and authenticates a new connection.
Refreshes for the same account are coalesced in-process and serialized using
the credential store lock across local processes. Refresh tokens and access
tokens remain outside the pool key and are not logged.

## Thread safety and shutdown

REST handlers dispatch synchronous provider calls to AnyIO worker threads, as
shipped in 0.1.30. Pool leases remain exclusive across REST and MCP calls so
SELECT state cannot be shared between concurrent commands.

Adapter shutdown stops new leases and waits up to 10 seconds for active leases.
It then force-closes remaining sockets and retires those leases. Idle sockets
are closed immediately.
