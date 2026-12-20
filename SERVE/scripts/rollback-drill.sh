#!/usr/bin/env bash
# Prove the schema rollback path by taking it, against a running proxy and its cluster:
#   1. verify
#   2. roll the newest migration (0003, per-proxy heartbeat) back. The proxy must keep serving:
#      readiness stays "ready", queries work, and reads fall back to the primary because replica
#      staleness is now unknown (the safe direction), as DECISIONS.md describes
#   3. roll forward; reads return to the replicas; verify again
# Leaves the schema at head.
#
#   scripts/rollback-drill.sh [admin-url] [proxy host:port]
# LOADGEN runs migrations (default: "docker compose run --rm -T migrate loadgen"; without Docker,
# LOADGEN=target/release/loadgen with MIGRATE_DSN set). Same .env and TS_VERIFY_START as verify.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] && set -a && . ./.env && set +a
ADMIN="${1:-http://127.0.0.1:9930}"
PROXY="${2:-127.0.0.1:6432}"
LOADGEN="${LOADGEN:-docker compose run --rm -T migrate loadgen}"
PSQL="${PG_BIN:+$PG_BIN/}psql"
PW="${TS_VERIFY_PASSWORD:-app-client-password}"
pids=()
trap 'for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done' EXIT

if [ -n "${TS_VERIFY_START:-}" ]; then
  export TS_LISTEN=127.0.0.1:${PROXY##*:} TS_ADMIN_LISTEN=127.0.0.1:${ADMIN##*:}
  export TS_PRIMARY=primary=127.0.0.1:54340 TS_REPLICAS=replica1=127.0.0.1:54341,replica2=127.0.0.1:54342
  "${TENSOCK:-target/release/tensock}" serve > "${TMPDIR:-/tmp}/tensock-drill.log" 2>&1 &
  pids+=($!)
  for _ in $(seq 60); do curl -sf "$ADMIN/healthz" > /dev/null && break; sleep 0.5; done
  sleep 2 # first heartbeats replicate
fi
in_recovery() {
  PGPASSWORD="$PW" "$PSQL" -X -At "host=${PROXY%:*} port=${PROXY##*:} user=app dbname=shop" -c "select pg_is_in_recovery()"
}

TS_VERIFY_START= bash scripts/verify.sh "$ADMIN" "$PROXY" > /dev/null || { echo "FAIL  the proxy does not verify before the drill"; exit 1; }
echo "verified before"

$LOADGEN migrate down > /dev/null
echo "rolled back one migration: $($LOADGEN migrate status | tail -1)"
sleep 2 # a few probe intervals
ready=$(curl -s -o /dev/null -w '%{http_code}' "$ADMIN/readyz")
[ "$ready" = 200 ] || { echo "FAIL  readiness is $ready after the rollback: the proxy took itself out"; exit 1; }
echo "readiness still 200"
for _ in 1 2 3 4 5; do
  [ "$(in_recovery)" = "f" ] || { echo "FAIL  a read went to a replica whose staleness cannot be known"; exit 1; }
done
echo "queries still served; reads fell back to the primary"

$LOADGEN migrate up > /dev/null
back=""
for _ in $(seq 40); do [ "$(in_recovery)" = "t" ] && back=1 && break; sleep 0.25; done
[ -n "$back" ] || { echo "FAIL  reads never returned to the replicas after rolling forward"; exit 1; }
echo "rolled forward; reads back on the replicas"
TS_VERIFY_START= bash scripts/verify.sh "$ADMIN" "$PROXY" > /dev/null || { echo "FAIL  the proxy does not verify after rolling forward"; exit 1; }
echo "verified after. rollback drill passed"
