#!/bin/sh
# docker-entrypoint-initdb.d hook for the primary: roles, database, and a replication hba line.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" \
  -v replicator_password="$REPLICATOR_PASSWORD" \
  -v migrator_password="$MIGRATOR_PASSWORD" \
  -v app_password="$APP_PASSWORD" \
  -v monitor_password="$MONITOR_PASSWORD" \
  -f /opt/tensock/roles.sql
echo "host replication replicator all scram-sha-256" >> "$PGDATA/pg_hba.conf"
