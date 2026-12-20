"""Raw layer (immutable, append-only) and pipeline bookkeeping.

Everything dbt builds on top is derived and can be dropped and rebuilt from these tables.
"""

from alembic import op

revision = "0001"
down_revision = None

UP = r"""
create extension if not exists pg_trgm;
create schema raw;
create schema ops;

-- One row per landed file, keyed by content. Loading a file is one transaction that includes
-- this row, so a file is either fully loaded or not at all, and loading it twice is a no-op.
create table raw.landing_file (
    file_sha256       char(64)    primary key check (file_sha256 ~ '^[0-9a-f]{64}$'),
    kind              text        not null check (kind in ('menu', 'cpi')),
    path              text        not null,
    line_count        integer     not null check (line_count >= 0),
    loaded_count      integer     not null check (loaded_count >= 0),
    quarantined_count integer     not null check (quarantined_count >= 0),
    skipped_count     integer     not null default 0 check (skipped_count >= 0),
    loaded_at         timestamptz not null default now(),
    run_id            text        not null,
    -- every line is accounted for: loaded, quarantined, or (CPI only) an explicit blank
    constraint landing_file_reconciles
        check (line_count = loaded_count + quarantined_count + skipped_count)
);

create table raw.menu_item_capture (
    file_sha256     char(64)    not null references raw.landing_file,
    line_no         integer     not null check (line_no > 0),
    source_system   text        not null check (source_system in ('synthetic', 'wayback')),
    restaurant_key  text        not null check (restaurant_key ~ '^[a-z0-9][a-z0-9_-]*$'),
    restaurant_name text        not null,
    restaurant_type text        not null check (restaurant_type in ('chain', 'independent')),
    city            text        not null,
    cuisine         text        not null,
    captured_at     timestamptz not null check (captured_at >= '2005-01-01'),
    source_url      text,
    section         text,
    item_name       text        not null check (item_name ~ '\S'),
    description     text,
    size            text,
    price_text      text        not null,
    price_cents     integer     not null check (price_cents between 1 and 50000),
    loaded_at       timestamptz not null default now(),
    primary key (file_sha256, line_no)
);

create table raw.cpi_observation (
    file_sha256 char(64)      not null references raw.landing_file,
    series_id   text          not null check (series_id ~ '^[A-Z0-9]+$'),
    obs_month   date          not null check (extract(day from obs_month) = 1),
    value       numeric(10,3) not null check (value > 0),
    loaded_at   timestamptz   not null default now(),
    primary key (series_id, obs_month, file_sha256)
);

create table raw.quarantine (
    file_sha256    char(64)    not null references raw.landing_file,
    line_no        integer     not null check (line_no > 0),
    reason         text        not null,
    payload        text        not null,
    quarantined_at timestamptz not null default now(),
    primary key (file_sha256, line_no)
);

create function raw.forbid_mutation() returns trigger language plpgsql as $$
begin
    raise exception 'raw.% is append-only (% attempted)', tg_table_name, tg_op
        using errcode = 'restrict_violation';
end $$;

create trigger append_only before update or delete on raw.menu_item_capture
    for each row execute function raw.forbid_mutation();
create trigger append_only before update or delete on raw.cpi_observation
    for each row execute function raw.forbid_mutation();
create trigger append_only before update or delete on raw.quarantine
    for each row execute function raw.forbid_mutation();
create trigger append_only before update or delete on raw.landing_file
    for each row execute function raw.forbid_mutation();

-- The month `dbt snapshot` is being run for. dbt snapshots only see "the source now", so history
-- is replayed month by month and this single row tells the snapshot's source which month is now.
create table ops.snapshot_cursor (
    singleton   boolean primary key default true check (singleton),
    as_of_month date    not null check (extract(day from as_of_month) = 1)
);
insert into ops.snapshot_cursor (as_of_month) values ('2005-01-01');

-- Months already applied to the snapshot. Replay skips them (retry-safe) and refuses to go
-- backwards (a Type 2 history cannot be amended in the middle; see DECISIONS.md, D7).
create table ops.snapshot_partition (
    partition_month date        primary key check (extract(day from partition_month) = 1),
    captures        integer     not null check (captures >= 0),
    applied_at      timestamptz not null default now(),
    run_id          text        not null
);

create table ops.stage_run (
    id            bigint generated always as identity primary key,
    run_id        text          not null,
    stage         text          not null,
    partition_key text,
    status        text          not null check (status in ('ok', 'failed', 'skipped')),
    rows          bigint        check (rows >= 0),
    seconds       numeric(10,3) not null check (seconds >= 0),
    detail        text,
    finished_at   timestamptz   not null default now()
);

create table ops.publish (
    published_at      timestamptz primary key default now(),
    run_id            text        not null,
    raw_max_loaded_at timestamptz not null
);
"""

DOWN = """
drop schema ops cascade;
drop schema raw cascade;
drop extension if exists pg_trgm;
"""


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
