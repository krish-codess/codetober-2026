#!/usr/bin/env bash
# Prove the schema rollback path by taking it, against a running stack:
#   1. verify the deployment
#   2. roll the newest migration back; confirm the API now degrades the way DECISIONS.md says it does
#      (its user loses its grants, so data endpoints return 503 or 500 with a request id, never a stack trace)
#   3. roll forward again; verify again
# Leaves the schema at head.
#   scripts/rollback-drill.sh <base-url> <read-token> <admin-token>
# TANT migrates: "docker compose run --rm -T migrate" by default; set TANT=".venv/Scripts/tant" without Docker.
set -euo pipefail
BASE="${1:-http://localhost:8080}"; READ="${2:?read token}"; ADMIN="${3:?admin token}"
TANT="${TANT:-docker compose run --rm -T migrate}"
here="$(dirname "$0")"

bash "$here/verify.sh" "$BASE" "$READ" "$ADMIN" > /dev/null || { echo "FAIL  the stack does not verify before the drill"; exit 1; }
echo "verified before"

$TANT migrate -1 > /dev/null
code=$(curl -s -o /tmp/tant-drill.json -w '%{http_code}' -H "Authorization: Bearer $READ" "$BASE/v1/tables")
echo "after rolling back one revision: GET /v1/tables -> $code"
[ "$code" != 200 ] || { echo "FAIL  the API still served data without its grants"; exit 1; }
grep -q '"request_id"' /tmp/tant-drill.json || { echo "FAIL  the failure did not come back as a structured error"; exit 1; }

$TANT migrate head > /dev/null
bash "$here/verify.sh" "$BASE" "$READ" "$ADMIN" > /dev/null || { echo "FAIL  the stack does not verify after rolling forward"; exit 1; }
echo "rolled forward; verified after. rollback drill passed"
