# Decisions

Each entry gives what was chosen, what it was chosen over, and what it costs.

## 1. When to release a server connection: the server decides, not the SQL

**Chosen:** a server connection is attached when a batch needs one, and released only when the
server sends ReadyForQuery with status `I` (idle) and no response is still owed to the client
(`session.rs`).
**Over:** tracking `BEGIN`/`COMMIT` by parsing SQL, as many poolers do.
**Why:** SQL-based tracking can be fooled by functions that commit, `DO` blocks, errors that end
a transaction, implicit transactions in multi-statement queries, and `COMMIT AND CHAIN`. The
status byte is the server's own answer, so every statement of a transaction runs on the
connection that ran its first one. Proven by `transactions_never_change_backend` (48 clients, 15
transactions each, 2 sockets).
**Cost:** a client that leaves a transaction open holds a socket the whole time. That is correct
but expensive, and the dashboard shows such clients as `active` along with their last statement.

## 2. The classifier only chooses where a transaction starts

**Chosen:** `classify.rs` looks at the first statement only to choose primary or replica.
**Over:** a full SQL parser, or sending every read to the primary.
**Why:** a mistake is cheap in both directions. A write sent to a replica is refused there with
SQLSTATE 25006, and the proxy retries it on the primary before the client has seen any output
(`read_that_writes_is_retried_on_primary`). A read sent to the primary is merely slower.
**Cost:** functions that write, called from a `SELECT`, cost one round trip to the replica first.

## 3. Refuse what would leak session state

**Chosen:** under transaction pooling the proxy refuses session-level `SET`, `SET ROLE` and
`SET SESSION AUTHORIZATION`, `RESET ALL`, `LISTEN`/`UNLISTEN`, temporary tables and
session-level advisory locks. Each refusal is a normal error that names the alternative
(`SET LOCAL`, `pg_advisory_xact_lock`, connect directly).
**Over:** silently allowing them, which leaks state to whichever client gets the socket next, or
resetting the state after every transaction (`DISCARD ALL`), which costs a round trip per
transaction and still breaks `LISTEN`.
**Cost:** applications that depend on session state must change or bypass the proxy.

## 4. Prepared statements survive pooling by renaming them

**Chosen:** a client's statement name maps to a content-addressed server name (`ts_` + hash of
the query and parameter types). Each server connection tracks which names it has. A Bind that
lands on a connection without the statement gets the Parse injected first, and its ParseComplete
is swallowed. Per-connection memory is bounded by `TS_MAX_PREPARED_PER_CONN`.
**Over:** refusing the extended protocol (most drivers use it), or re-preparing on every Bind.
**Proven by:** `prepared_statements_survive_transaction_pooling`.

## 5. Replica lag from a heartbeat, as an upper bound

**Chosen:** the proxy writes an increasing sequence number on the primary every 100 ms and
remembers when it sent each one. A replica's visible number was sent at a known instant, and the
time since then bounds how stale that replica can be. Clients choose a tolerance
(`TS_DEFAULT_MAX_LAG_MS`, `options=-c tensock.max_lag_ms=N`, or `/* tensock:max_lag_ms=N */` per
statement, plus `/* tensock:primary */`).
**Over:** `pg_last_xact_replay_timestamp()`, which is wrong on an idle primary, or LSN distance,
which is bytes rather than time.
**Cost:** the bound is pessimistic by up to one heartbeat interval plus one probe interval. When
staleness is unknown (no heartbeat seen yet, the table unreadable, the primary down), no reads go
to that replica. Proven by `reads_respect_lag_tolerance` against a replica held 3 s behind.

## 6. One heartbeat row per proxy (migration 0003)

**Chosen:** `tensock.heartbeat` is keyed by `proxy_id`.
**Over:** the original single row.
**Why:** two proxies (two pods, or the old and new process in a rolling deploy) overwrote each
other's sequence numbers, so neither could match what a replica showed against what it had sent.

## 7. Health does not depend on the heartbeat table

**Chosen:** the probe reads `pg_is_in_recovery()` and the heartbeat as separate queries. Only the
first decides whether a backend is up. If the heartbeat is unreadable, staleness is unknown and
reads fall back to the primary.
**Over:** one combined query, which is what the code did before this was found.
**Why:** with the combined query, rolling back migration 0003 (or losing a grant) made every
probe fail, which marked every backend down, the primary included. A schema rollback became a
full outage. `scripts/rollback-drill.sh` now proves the opposite: readiness stays 200 and queries
keep working through the rollback. The heartbeat writer likewise keeps its connection on a
statement error instead of reconnecting every 100 ms.

## 8. Retries only while nothing has reached the client

**Chosen:** a read batch is retried on another backend (at most `MAX_RETRIES` times) only while
its responses are still being withheld: no rows, no COPY data, and the client has not sent more.
After that, a lost server connection becomes one `08006` error with "retry the transaction".
**Over:** retrying transactions transparently, which can apply a write twice.
**Proven by:** `replica_failure_is_invisible_to_readers` (the replica is cut mid-read) and
`bank_invariant_holds_while_connections_are_killed` (the total balance is unchanged while pooled
connections are terminated during transfers).

## 9. Clients authenticate to the proxy with SCRAM, and the proxy stores only verifiers

**Chosen:** SCRAM-SHA-256 at the proxy against verifiers in `TS_CLIENT_USERS`, in the same format
as `pg_authid`. `tensock hash-password` produces them. The proxy authenticates to PostgreSQL with
its own `app` role.
**Over:** auth passthrough (each client's credentials forwarded), which forces one server login
per client and defeats pooling.
**Cost:** per-client database roles are not visible to PostgreSQL. Every pooled query runs as
`app`, so per-user row security would have to live in the application.

## 10. No TLS at the proxy

**Chosen:** the proxy answers `N` to SSLRequest and GSSENCRequest. Compose binds it to
127.0.0.1, and in a real deployment it sits on a private network next to the application.
**Over:** terminating TLS in the proxy.
**Cost:** SCRAM channel binding is not offered. Traffic between the proxy and PostgreSQL, and
between the application and the proxy, must stay on a network you trust. Adding TLS is the first
item under "Not done" in the README.

## 11. Ten sockets, sized per role

`TS_POOL_SIZE_PRIMARY=4` and `TS_POOL_SIZE_REPLICA=3` give 4 + 3 + 3 = 10 server sockets for up
to `TS_MAX_CLIENTS=20000` clients. A client that cannot get a socket within
`TS_CHECKOUT_TIMEOUT_MS` gets SQLSTATE `53300` instead of hanging forever. `app` has a server-side
connection limit of 64, so even a misconfigured proxy cannot exhaust `max_connections`.

## 12. Admin API: two tokens, literals stripped

The viewer token can read the overview and the client inspector. Only the admin token can
disconnect a client, and disconnecting is idempotent. A client's last statement is shown with its
literals replaced by `?`, so customer values never leave the proxy through the dashboard. Tokens
are compared in constant time. `/metrics` is not forwarded by the dashboard's nginx.

## 13. Tests run sequentially

`cargo test --test integration -- --test-threads=1`. Several tests kill every pooled server
connection on a backend (`terminate_pooled`), which breaks whatever another test has in flight
there. In parallel this showed up as spurious failures and a hang. Sequentially the 11 tests take
about 40 s.
