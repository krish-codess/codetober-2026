#!/usr/bin/env bash
# Verify a running proxy from the outside: the admin API over HTTP, and SQL through the proxy with psql.
#
#   scripts/verify.sh [admin-url] [proxy host:port]       defaults: http://127.0.0.1:9930 127.0.0.1:6432
#
# Tokens and the client password come from .env (TS_VIEWER_TOKEN, TS_ADMIN_TOKEN, TS_VERIFY_PASSWORD,
# default "app-client-password", the development verifier in .env.example).
# TS_VERIFY_START=1 starts the proxy here against ops/dev-cluster.sh (ports 54340-54342) and stops it
# afterwards; TENSOCK picks the binary (default target/release/tensock). Needs curl and psql.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] && set -a && . ./.env && set +a
ADMIN="${1:-http://127.0.0.1:9930}"
PROXY="${2:-127.0.0.1:6432}"
PW="${TS_VERIFY_PASSWORD:-app-client-password}"
PSQL="${PG_BIN:+$PG_BIN/}psql"
pass=0
tmp=$(mktemp)
pids=()
cleanup() { rm -f "$tmp"; for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT

if [ -n "${TS_VERIFY_START:-}" ]; then
  export TS_LISTEN=127.0.0.1:${PROXY##*:} TS_ADMIN_LISTEN=127.0.0.1:${ADMIN##*:}
  export TS_PRIMARY=primary=127.0.0.1:54340 TS_REPLICAS=replica1=127.0.0.1:54341,replica2=127.0.0.1:54342
  "${TENSOCK:-target/release/tensock}" serve > "${TMPDIR:-/tmp}/tensock-verify.log" 2>&1 &
  pids+=($!)
  for _ in $(seq 60); do curl -sf "$ADMIN/healthz" > /dev/null && break; sleep 0.5; done
fi

body=""
expect() { # expect <description> <expected-status> <curl args...>
  local what="$1" want="$2"; shift 2
  local got
  got=$(curl -s -o "$tmp" -w '%{http_code}' "$@")
  body=$(cat "$tmp")
  if [ "$got" != "$want" ]; then
    echo "FAIL  $what: expected $want, got $got"; echo "${body:0:400}"; exit 1
  fi
  echo "ok    $what ($got)"; pass=$((pass + 1))
}
contains() { echo "$body" | grep -q "$1" || { echo "FAIL  $2"; echo "${body:0:400}"; exit 1; }; }
sql() { # sql <description> <expected output> <sql> [extra conninfo]
  local got
  got=$(PGPASSWORD="$PW" PGCONNECT_TIMEOUT=5 "$PSQL" -X -At -v ON_ERROR_STOP=1 \
    "host=${PROXY%:*} port=${PROXY##*:} user=app dbname=shop ${4:-}" -c "$3" 2>&1) || true
  [ "$got" = "$2" ] || { echo "FAIL  $1: expected '$2', got '${got:0:300}'"; exit 1; }
  echo "ok    $1"; pass=$((pass + 1))
}
view=(-H "Authorization: Bearer $TS_VIEWER_TOKEN"); adm=(-H "Authorization: Bearer $TS_ADMIN_TOKEN")
rid="verify-$(date +%s)-$RANDOM"

expect "liveness"                                  200 "$ADMIN/healthz"
expect "readiness probes every backend now"        200 "$ADMIN/readyz"
contains '"status":"ready"' "readiness is not ready"
[ "$(echo "$body" | grep -o '"ok":true' | wc -l)" -ge 3 ] || { echo "FAIL  fewer than three backends answered"; exit 1; }
expect "overview without a token"                  401 "$ADMIN/api/v1/overview"
expect "overview with a wrong token"               401 -H "Authorization: Bearer wrong" "$ADMIN/api/v1/overview"
expect "overview with the viewer token"            200 "${view[@]}" "$ADMIN/api/v1/overview"
contains '"server_sockets":10' "the pools do not add up to ten sockets"
expect "clients with limit=0"                      400 "${view[@]}" "$ADMIN/api/v1/clients?limit=0"
expect "clients with an unknown parameter"         400 "${view[@]}" "$ADMIN/api/v1/clients?sort=id"
expect "a client id that is not a number"          400 "${view[@]}" "$ADMIN/api/v1/clients/abc"
expect "a client that is not connected"            404 "${view[@]}" "$ADMIN/api/v1/clients/999999999"
expect "terminate with the viewer token"           403 -X POST "${view[@]}" "$ADMIN/api/v1/clients/1/terminate"
expect "terminate a client that is gone"           200 -X POST "${adm[@]}" "$ADMIN/api/v1/clients/999999999/terminate"
contains '"status":"not_connected"' "terminating a gone client is not idempotent"
expect "Prometheus metrics"                        200 "$ADMIN/metrics"
contains '^tensock_' "no tensock_ metrics"
expect "OpenAPI document"                          200 "$ADMIN/api/v1/openapi.json"

sql "a query through the proxy"                    "1" "select 1"
sql "plain reads go to a replica"                  "t" "select pg_is_in_recovery()"
sql "a write through the proxy"                    "UPDATE 1" "update app.accounts set balance_cents = balance_cents where id = 1"
sql "the primary hint pins a read"                 "f" "/* tensock:primary */ select pg_is_in_recovery()"
got=$(PGPASSWORD=wrong PGCONNECT_TIMEOUT=5 "$PSQL" -X -At "host=${PROXY%:*} port=${PROXY##*:} user=app dbname=shop" -c "select 1" 2>&1 || true)
echo "$got" | grep -q "password authentication failed" || { echo "FAIL  a wrong password was not refused: $got"; exit 1; }
echo "ok    a wrong password is refused"; pass=$((pass + 1))

# A live client shows up in the inspector and the admin can disconnect it mid-statement.
PGPASSWORD="$PW" "$PSQL" -X -At "host=${PROXY%:*} port=${PROXY##*:} user=app dbname=shop application_name=$rid" \
  -c "select pg_sleep(30)" > /dev/null 2>&1 &
sleeper=$!
pids+=($sleeper)
id=""
for _ in $(seq 40); do
  curl -s "${view[@]}" "$ADMIN/api/v1/clients?phase=active&limit=500" > "$tmp"
  id=$(grep -o "{\"id\":[0-9]*,[^}]*\"application_name\":\"$rid\"" "$tmp" | grep -o '^{"id":[0-9]*' | grep -o '[0-9]*$' || true)
  [ -n "$id" ] && break
  sleep 0.25
done
[ -n "$id" ] || { echo "FAIL  the running client never appeared in the inspector"; exit 1; }
echo "ok    a running client appears in the inspector (id $id)"; pass=$((pass + 1))
expect "the admin disconnects it"                  200 -X POST "${adm[@]}" "$ADMIN/api/v1/clients/$id/terminate"
contains '"status":"terminating"' "the client was not being terminated"
for _ in $(seq 40); do kill -0 "$sleeper" 2>/dev/null || break; sleep 0.25; done
! kill -0 "$sleeper" 2>/dev/null || { echo "FAIL  the client is still connected 10 s after terminate"; exit 1; }
echo "ok    the disconnected client's session ended"; pass=$((pass + 1))

echo "verified: $pass checks passed against $ADMIN and $PROXY"
