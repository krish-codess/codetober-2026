#!/bin/sh
# Runs once, when the database volume is first created. Creates the two login users the services
# connect as; what each may do is granted to the group roles by a migration.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v api_password="$CARPRICE_API_DB_PASSWORD" -v batch_password="$CARPRICE_BATCH_DB_PASSWORD" <<'SQL'
CREATE ROLE carprice_api_role NOLOGIN;
CREATE ROLE carprice_batch_role NOLOGIN;
CREATE ROLE carprice_api LOGIN PASSWORD :'api_password' IN ROLE carprice_api_role;
CREATE ROLE carprice_batch LOGIN PASSWORD :'batch_password' IN ROLE carprice_batch_role;
SQL
