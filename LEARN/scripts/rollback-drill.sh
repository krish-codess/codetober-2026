#!/usr/bin/env bash
# Prove that rollback works by doing it, against the running compose stack:
#   1. note the model being served
#   2. train a second model on the same data; confirm the API now serves it
#   3. retire it through the API (admin token); confirm the first is served again and the stack still verifies
#   scripts/rollback-drill.sh <base-url> <read-token> <admin-token>
set -euo pipefail
BASE="${1:-http://localhost:8080}"; READ="${2:?read token}"; ADMIN="${3:?admin token}"
SOURCE="${CARPRICE_SOURCE:-synthetic}"
# How to run a batch command; outside compose, e.g. CARPRICE_BATCH="python -m carprice".
BATCH="${CARPRICE_BATCH:-docker compose run --rm -T batch}"

serving() { curl -fsS -H "Authorization: Bearer $READ" "$BASE/v1/model" | grep -o '"id":"[^"]*"' | head -1 | cut -d'"' -f4; }

first=$(serving); echo "serving before:   $first"
$BATCH train --source "$SOURCE" --quick --seed 99 > /dev/null
sleep 2
second=$(serving); echo "after retraining: $second"
[ "$second" != "$first" ] || { echo "FAIL  a new model did not change what is served"; exit 1; }

curl -fsS -X POST -H "Authorization: Bearer $ADMIN" "$BASE/v1/models/$second/retire" > /dev/null
back=$(serving); echo "after rollback:   $back"
[ "$back" = "$first" ] || { echo "FAIL  rollback did not restore the previous model"; exit 1; }
bash "$(dirname "$0")/verify.sh" "$BASE" "$READ" "$ADMIN" > /dev/null || { echo "FAIL  the stack does not verify after rollback"; exit 1; }
echo "rollback drill passed"
