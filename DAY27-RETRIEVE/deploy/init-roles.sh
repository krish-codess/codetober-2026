#!/bin/sh
# Runs once, when the database volume is first created: the pgvector extension (needs a superuser), and the
# two login users the services connect as. What each may do is granted to the group roles by migration 0002.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v api_password="$TANT_API_DB_PASSWORD" -v ingest_password="$TANT_INGEST_DB_PASSWORD" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
CREATE ROLE tant_api_role NOLOGIN;
CREATE ROLE tant_ingest_role NOLOGIN;
CREATE ROLE tant_api LOGIN PASSWORD :'api_password' IN ROLE tant_api_role;
CREATE ROLE tant_ingest LOGIN PASSWORD :'ingest_password' IN ROLE tant_ingest_role;
SQL
