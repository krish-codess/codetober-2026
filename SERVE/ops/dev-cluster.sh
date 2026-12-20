#!/usr/bin/env bash
# A primary and two streaming replicas as plain processes, for machines without a working Docker.
# Same topology as docker-compose.yml: replica2 applies WAL with a deliberate 3 s delay.
#
#   ops/dev-cluster.sh start | stop | status | destroy
#
# Needs PostgreSQL 14+ server binaries on PATH (or PG_BIN=/path/to/bin). Passwords come from
# .env (copy .env.example). Data lives in TS_DEV_ROOT (default ~/.tensock-dev), ports 54340-54342.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] && set -a && . ./.env && set +a
ROOT=${TS_DEV_ROOT:-$HOME/.tensock-dev}
BASE=${TS_DEV_PORT:-54340}
BIN=${PG_BIN:+$PG_BIN/}
export PGHOST=127.0.0.1

node_port() { case $1 in primary) echo "$BASE" ;; replica1) echo $((BASE + 1)) ;; replica2) echo $((BASE + 2)) ;; esac; }

pg_start() {
  # pg_ctl's child keeps stdout open on some shells, so detach it fully and poll instead of -w.
  "${BIN}pg_ctl" -D "$ROOT/$1" -l "$ROOT/$1.log" start >/dev/null 2>&1 </dev/null &
  until "${BIN}pg_isready" -q -p "$(node_port "$1")"; do sleep 0.5; done
  echo "$1 up on port $(node_port "$1")"
}

start() {
  mkdir -p "$ROOT"
  if [ ! -d "$ROOT/primary" ]; then
    printf '%s' "$POSTGRES_PASSWORD" > "$ROOT/pw"
    "${BIN}initdb" -D "$ROOT/primary" -U postgres -E UTF8 --locale=C -A scram-sha-256 --pwfile="$ROOT/pw" >/dev/null
    rm "$ROOT/pw"
    cat >> "$ROOT/primary/postgresql.conf" <<EOF
port = $BASE
listen_addresses = '127.0.0.1'
wal_level = replica
max_wal_senders = 10
max_connections = 200
EOF
    echo "host replication replicator 127.0.0.1/32 scram-sha-256" >> "$ROOT/primary/pg_hba.conf"
    pg_start primary
    PGPASSWORD=$POSTGRES_PASSWORD "${BIN}psql" -q -v ON_ERROR_STOP=1 -U postgres -p "$BASE" -d postgres \
      -v replicator_password="$REPLICATOR_PASSWORD" -v migrator_password="$MIGRATOR_PASSWORD" \
      -v app_password="$APP_PASSWORD" -v monitor_password="$MONITOR_PASSWORD" -f ops/postgres/roles.sql >/dev/null
  else
    pg_start primary
  fi
  for r in replica1 replica2; do
    if [ ! -d "$ROOT/$r" ]; then
      PGPASSWORD=$REPLICATOR_PASSWORD "${BIN}pg_basebackup" -U replicator -p "$BASE" -D "$ROOT/$r" -R -X stream -S "$r"
      echo "port = $(node_port "$r")" >> "$ROOT/$r/postgresql.auto.conf"
      [ "$r" = replica2 ] && echo "recovery_min_apply_delay = '3s'" >> "$ROOT/$r/postgresql.auto.conf"
    fi
    pg_start "$r"
  done
}

stop() { for n in replica2 replica1 primary; do "${BIN}pg_ctl" -D "$ROOT/$n" stop -m fast 2>/dev/null || true; done; }

case ${1:-} in
  start) start ;;
  stop) stop ;;
  status) for n in primary replica1 replica2; do "${BIN}pg_isready" -p "$(node_port "$n")" || true; done ;;
  destroy) stop; rm -rf "$ROOT" ;;
  *) echo "usage: $0 start|stop|status|destroy" >&2; exit 2 ;;
esac
