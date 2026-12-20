-- Cluster-level roles and the database. Run once, by a superuser, with psql variables:
--   psql -v replicator_password=... -v migrator_password=... -v app_password=... -v monitor_password=...
-- Schema objects and table grants live in migrations/, owned by `migrator`.
--
-- Least privilege:
--   replicator       streaming replication only, no database access
--   migrator         owns the schema, runs migrations and the seed loader; not a superuser
--   app              the proxy's pooled connections: DML on app tables, no DDL, no temp tables
--   tensock_monitor  the proxy's health checker: reads/updates one heartbeat row, nothing else

create role replicator with login replication password :'replicator_password';
create role migrator with login password :'migrator_password';
create role app with login password :'app_password' connection limit 64;
create role tensock_monitor with login password :'monitor_password' connection limit 48;

create database shop owner migrator;
revoke connect, temporary on database shop from public;
grant connect on database shop to app, tensock_monitor;

-- One physical slot per replica, so the primary keeps WAL a replica has not received yet.
select pg_create_physical_replication_slot('replica1');
select pg_create_physical_replication_slot('replica2');
