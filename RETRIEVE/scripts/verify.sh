#!/usr/bin/env bash
# Verify a running deployment from the outside, over HTTP only.
#   scripts/verify.sh <base-url> <read-token> <admin-token>
# Exits non-zero on the first expectation that does not hold. Needs the synthetic corpus seeded.
set -euo pipefail

BASE="${1:?base url}"; READ="${2:?read token}"; ADMIN="${3:?admin token}"
pass=0

body=""
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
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
rd=(-H "Authorization: Bearer $READ"); adm=(-H "Authorization: Bearer $ADMIN"); js=(-H 'content-type: application/json')
rid="verify-$(date +%s)-$RANDOM"

expect "liveness"                             200 "$BASE/healthz"
expect "readiness exercises dependencies"     200 "$BASE/readyz"
contains '"postgres":"ok"' "readiness did not reach PostgreSQL"
expect "tables without a token"               401 "$BASE/v1/tables"
expect "tables with a wrong token"            401 -H "Authorization: Bearer wrong" "$BASE/v1/tables"
expect "tables, first page"                   200 "${rd[@]}" "$BASE/v1/tables?limit=5&dataset=synthetic"
contains '"next_cursor":"' "the first page of tables has no next cursor"
expect "tables with a forged cursor"          400 "${rd[@]}" "$BASE/v1/tables?cursor=bm9wZQ"
expect "audit with the read token"            403 "${rd[@]}" "$BASE/v1/audit"
expect "a question too short"                 422 -X POST "${rd[@]}" "${js[@]}" -d '{"question":"x"}' "$BASE/v1/ask"
expect "a lookup"                             200 -X POST "${rd[@]}" "${js[@]}" -H "X-Request-ID: $rid" \
  -d '{"question":"What was the total segment revenue in 2023 for the EMEA region?","dataset":"synthetic"}' "$BASE/v1/ask"
contains '"status":"answered"' "the question was not answered"
contains 'read_parquet(table ' "the answer does not show the executed SQL"
contains '"evidence":\[{' "the answer does not show its rows"
expect "the question is in the audit log"     200 "${adm[@]}" "$BASE/v1/audit?limit=20"
contains "$rid" "the question is missing from the audit log"
csv="verify,value\n$rid,1\n"
expect "upload with the read token"           403 -X POST "${rd[@]}" -F "file=@-;filename=$rid.csv" "$BASE/v1/files" <<<"$(printf "$csv")"
expect "upload a CSV"                         201 -X POST "${adm[@]}" -F "file=@-;filename=$rid.csv" -F dataset=verify "$BASE/v1/files" <<<"$(printf "$csv")"
expect "upload the same bytes again"          200 -X POST "${adm[@]}" -F "file=@-;filename=$rid.csv" -F dataset=verify "$BASE/v1/files" <<<"$(printf "$csv")"
contains '"status":"duplicate"' "the retried upload was not recognised as a duplicate"

echo "verified: $pass checks passed against $BASE"
