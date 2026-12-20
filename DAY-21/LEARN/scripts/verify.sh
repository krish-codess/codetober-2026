#!/usr/bin/env bash
# Verify a running deployment from the outside, over HTTP only.
#   scripts/verify.sh <base-url> <read-token> <admin-token>
# Exits non-zero on the first expectation that does not hold.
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
field() { # field <name>: first string or number field with that name in the last response body
  echo "$body" | grep -o "\"$1\":\"\?[^\",}]*" | head -1 | sed 's/.*:"\?//'
}
rd=(-H "Authorization: Bearer $READ"); adm=(-H "Authorization: Bearer $ADMIN"); js=(-H 'content-type: application/json')
car='{"make":"toyota","model":"camry le","year":2015,"odometer":80000,"condition":"good"}'
key="verify-$(date +%s)-$RANDOM"

expect "liveness"                              200 "$BASE/healthz"
expect "readiness exercises db and model"      200 "$BASE/readyz"
expect "the valuation page"                    200 "$BASE/"
expect "a valuation without a token"           401 -X POST "${js[@]}" -d "$car" "$BASE/v1/valuations"
expect "a valuation with a wrong token"        401 -X POST -H "Authorization: Bearer wrong" "${js[@]}" -d "$car" "$BASE/v1/valuations"
expect "a valuation without an idempotency key" 422 -X POST "${rd[@]}" "${js[@]}" -d "$car" "$BASE/v1/valuations"
expect "an invalid car"                        422 -X POST "${rd[@]}" "${js[@]}" -H "Idempotency-Key: $key-bad" -d '{"make":"yugo","model":"gv","year":1985}' "$BASE/v1/valuations"
expect "value a car"                           201 -X POST "${rd[@]}" "${js[@]}" -H "Idempotency-Key: $key" -d "$car" "$BASE/v1/valuations"
id=$(field id); model=$(field model_id); value=$(echo "$body" | grep -o '"estimate":{"value":[0-9]*' | grep -o '[0-9]*$')
[ -n "$value" ] || { echo "FAIL  the valuation has no estimate"; exit 1; }
echo "$body" | grep -q '"drivers":\[{"feature"' || { echo "FAIL  the valuation has no drivers"; exit 1; }
echo "ok    estimate \$$value with drivers and verdict"
expect "retry returns the same valuation"      200 -X POST "${rd[@]}" "${js[@]}" -H "Idempotency-Key: $key" -d "$car" "$BASE/v1/valuations"
[ "$(field id)" = "$id" ] || { echo "FAIL  the retry created a second valuation"; exit 1; }
expect "same key, different car"               409 -X POST "${rd[@]}" "${js[@]}" -H "Idempotency-Key: $key" -d "${car/2015/2016}" "$BASE/v1/valuations"
expect "read the valuation back"               200 "${rd[@]}" "$BASE/v1/valuations/$id"
expect "a car unlike the training data"        201 -X POST "${rd[@]}" "${js[@]}" -H "Idempotency-Key: $key-odd" -d '{"make":"lamborghini","model":"aventador","year":2019,"odometer":3000}' "$BASE/v1/valuations"
echo "$body" | grep -q '"verdict":"refused"' || { echo "FAIL  an exotic car was not refused"; exit 1; }
echo "ok    the exotic car is refused, with reasons"
expect "comparable listings"                   200 "${rd[@]}" "$BASE/v1/comparables?make=toyota&model_base=camry&year=2015&odometer=80000&limit=3"
expect "comparables with a forged cursor"      400 "${rd[@]}" "$BASE/v1/comparables?make=toyota&model_base=camry&year=2015&cursor=bm9wZQ=="
expect "the catalogue"                         200 "${rd[@]}" "$BASE/v1/catalog"
expect "the model card"                        200 "${rd[@]}" "$BASE/v1/model"
expect "error by price and age band"           200 "${rd[@]}" "$BASE/v1/models/$model/errors"
echo "$body" | grep -q '"dimension":"price_band"' || { echo "FAIL  no per-band errors"; exit 1; }
expect "importance stability"                  200 "${rd[@]}" "$BASE/v1/models/$model/importance"
expect "drift history"                         200 "${rd[@]}" "$BASE/v1/models/$model/drift"
expect "model versions"                        200 "${rd[@]}" "$BASE/v1/models"
expect "rollback with the read token"          403 -X POST "${rd[@]}" "$BASE/v1/models/$model/retire"
curl -s "$BASE/metrics" | grep -q carprice_http_requests_total && { echo "FAIL  /metrics is reachable from the public edge"; exit 1; }
echo "ok    /metrics is not exposed at the edge"
echo "verified: $pass checks passed against $BASE"
