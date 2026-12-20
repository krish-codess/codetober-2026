-- One heartbeat row per proxy instance. With a single shared row, two proxies (two pods, or a
-- rolling deploy) overwrite each other's sequence numbers and neither can measure lag.
drop table tensock.heartbeat;
create table tensock.heartbeat (
    proxy_id   text        primary key check (proxy_id ~ '^[A-Za-z0-9_.-]{1,64}$'),
    seq        bigint      not null,
    written_at timestamptz not null default clock_timestamp()
);
grant select, insert, update, delete on tensock.heartbeat to tensock_monitor;
