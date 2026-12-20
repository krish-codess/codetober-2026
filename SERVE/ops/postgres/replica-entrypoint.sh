#!/bin/sh
# Streaming replica: clone the primary once with pg_basebackup (-R writes standby.signal and
# primary_conninfo; the slot is created by roles.sql), then run postgres as a hot standby.
# APPLY_DELAY (e.g. 3s) makes this replica lag on purpose, so lag-aware routing is observable.
set -eu
: "${PRIMARY_HOST:?}" "${SLOT_NAME:?}" "${REPLICATOR_PASSWORD:?}"
export PGPASSWORD="$REPLICATOR_PASSWORD"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  mkdir -p "$PGDATA" && chown postgres:postgres "$PGDATA" && chmod 700 "$PGDATA"
  # The primary accepts connections before its init scripts finish; retry until the clone works.
  until su-exec postgres pg_basebackup -h "$PRIMARY_HOST" -U replicator -D "$PGDATA" -R -X stream -S "$SLOT_NAME"; do
    rm -rf "${PGDATA:?}"/*; sleep 2
  done
  if [ -n "${APPLY_DELAY:-}" ]; then
    echo "recovery_min_apply_delay = '$APPLY_DELAY'" >> "$PGDATA/postgresql.auto.conf"
  fi
fi
exec su-exec postgres postgres -c hot_standby=on -c hot_standby_feedback=on
