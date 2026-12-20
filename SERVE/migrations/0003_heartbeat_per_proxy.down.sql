drop table tensock.heartbeat;
create table tensock.heartbeat (
    id         smallint    primary key default 1 check (id = 1),
    seq        bigint      not null,
    written_at timestamptz not null default clock_timestamp()
);
insert into tensock.heartbeat (seq) values (0);
grant usage on schema tensock to tensock_monitor;
grant select, update on tensock.heartbeat to tensock_monitor;
