-- The application schema the synthetic workload runs against, plus the proxy's heartbeat.
-- Integrity lives here, not in application code: keys, uniqueness, checks and NOT NULL.

create schema app;

create table app.accounts (
    id            bigint primary key,
    email         text        not null unique check (email = lower(btrim(email)) and email like '_%@_%._%'),
    region        text        not null check (region in ('na', 'eu', 'apac', 'latam')),
    balance_cents bigint      not null default 0 check (balance_cents >= 0),
    created_at    timestamptz not null
);

create table app.products (
    id          bigint primary key,
    sku         text    not null unique check (sku ~ '^[A-Z]{3}-[0-9]{5}$'),
    name        text    not null check (length(name) between 1 and 200),
    price_cents integer not null check (price_cents > 0),
    active      boolean not null default true
);

create table app.orders (
    id              bigint generated always as identity primary key,
    account_id      bigint      not null references app.accounts (id),
    product_id      bigint      not null references app.products (id),
    quantity        integer     not null check (quantity between 1 and 100),
    amount_cents    bigint      not null check (amount_cents > 0),
    status          text        not null check (status in ('pending', 'paid', 'shipped', 'cancelled')),
    -- Retried writes carry the same key, so a replayed insert is a no-op instead of a duplicate.
    idempotency_key uuid        not null unique,
    created_at      timestamptz not null,
    -- When the row reached the database; created_at can be much earlier for late arrivals.
    ingested_at     timestamptz not null default now()
);

-- Money moves between accounts in transactions; the chaos test checks the total never changes.
create table app.transfers (
    id              bigint generated always as identity primary key,
    from_account    bigint      not null references app.accounts (id),
    to_account      bigint      not null references app.accounts (id),
    amount_cents    bigint      not null check (amount_cents > 0),
    idempotency_key uuid        not null unique,
    created_at      timestamptz not null default now(),
    check (from_account <> to_account)
);

-- Raw seed files are immutable; this records which file (by content hash) was loaded, so a
-- re-run is a no-op and any derived row can be traced to the exact input.
create table app.seed_runs (
    source_file      text        primary key,
    sha256           text        not null check (sha256 ~ '^[0-9a-f]{64}$'),
    rows_read        integer     not null check (rows_read >= 0),
    rows_loaded      integer     not null check (rows_loaded >= 0),
    rows_quarantined integer     not null check (rows_quarantined >= 0),
    loaded_at        timestamptz not null default now()
);

-- Rows that failed validation, kept verbatim with the reason instead of being dropped.
create table app.seed_quarantine (
    id             bigint generated always as identity primary key,
    source_file    text        not null references app.seed_runs (source_file) deferrable initially deferred,
    line_no        integer     not null check (line_no > 0),
    raw_line       text        not null,
    reason         text        not null,
    quarantined_at timestamptz not null default now(),
    unique (source_file, line_no)
);

create schema tensock;

-- One row. The proxy writes a sequence number here on the primary and reads it back from each
-- replica; how old the visible number is bounds how stale that replica can be.
create table tensock.heartbeat (
    id         smallint    primary key default 1 check (id = 1),
    seq        bigint      not null,
    written_at timestamptz not null default clock_timestamp()
);
insert into tensock.heartbeat (seq) values (0);

grant usage on schema app to app;
grant select on app.accounts, app.products, app.orders, app.transfers to app;
grant insert, update on app.orders, app.transfers to app;
grant update (balance_cents) on app.accounts to app;
grant usage on schema tensock to tensock_monitor;
grant select, update on tensock.heartbeat to tensock_monitor;
