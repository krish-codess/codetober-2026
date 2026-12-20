"""Three roles, one per job, each with the least it needs.

They are created NOLOGIN; `mim db set-passwords` turns login on with the passwords from the
environment, so no credential ever appears in a migration.
"""

from alembic import op

revision = "0002"
down_revision = "0001"

UP = """
do $$
declare r text;
begin
    foreach r in array array['mim_loader', 'mim_transformer', 'mim_reporter'] loop
        if not exists (select from pg_roles where rolname = r) then
            execute format('create role %I nologin', r);
        end if;
    end loop;
    -- dbt creates its own schemas (staging, intermediate, snapshots, marts_build)
    execute format('grant create on database %I to mim_transformer', current_database());
end $$;

-- loader: append to raw, record what it did. Cannot read or touch anything dbt builds.
grant usage on schema raw, ops to mim_loader;
grant select, insert on all tables in schema raw to mim_loader;
grant select, insert on ops.stage_run to mim_loader;

-- transformer: read raw, drive the snapshot replay, publish. Cannot write raw.
grant usage on schema raw, ops to mim_transformer;
grant select on all tables in schema raw to mim_transformer;
grant select, insert on ops.stage_run, ops.publish to mim_transformer;
grant select, update on ops.snapshot_cursor to mim_transformer;
grant select, insert, delete on ops.snapshot_partition to mim_transformer;

-- reporter: SELECT on marts.* only, granted by dbt on every build and by `mim publish`.
"""

DOWN = """
do $$
declare
    s text;
    r text;
begin
    -- Not DROP OWNED: that also revokes the roles' privileges on other databases of the server.
    -- Schemas dbt built as mim_transformer go; all of it is derived from raw.
    for s in
        select n.nspname from pg_namespace n
        join pg_roles o on o.oid = n.nspowner
        where o.rolname = 'mim_transformer'
    loop
        execute format('drop schema %I cascade', s);
    end loop;
    execute format('revoke create on database %I from mim_transformer', current_database());
    revoke all on all tables in schema raw, ops from mim_loader, mim_transformer, mim_reporter;
    revoke all on schema raw, ops from mim_loader, mim_transformer, mim_reporter;
    foreach r in array array['mim_loader', 'mim_transformer', 'mim_reporter'] loop
        begin
            execute format('drop role %I', r);
        exception when dependent_objects_still_exist then
            null;  -- roles are cluster-wide: another database on this server still uses it
        end;
    end loop;
end $$;
"""


def upgrade() -> None:
    op.execute(UP)


def downgrade() -> None:
    op.execute(DOWN)
