# Decisions

Each entry: what was chosen, what was rejected, and why. Numbers come from `docs/evidence/`.

## Extraction and storage

**Tables are extracted into typed columns with their header path, unit and scale, not flattened to prose.**
Rejected: chunking the sheet as text (that is the baseline we measure against). Multi-row and merged headers become a
`header_path` array and a joined name (`Annual Change, July 1, 2023 to July 1, 2024 / Vital Events / Births`), so two
columns that share a bottom header never collide. "(in thousands of USD)" becomes `unit=USD, scale=1000`; values are
stored as published and the scale is applied only when an answer is displayed, so nothing is silently rescaled.

**Year-by-quarter statements are unpivoted** into `year`, `period`, `value` rows, with `is_total` and
`is_period_total` flags. Rejected: keeping them wide, where "R&D in 2023" means summing four columns whose names the
planner must guess, and where the "Full year" column and "Total ..." rows double count.

**Cells live in Parquet, read by DuckDB; the catalog lives in PostgreSQL.** Rejected: rows in PostgreSQL (every table
has a different schema; a generic cell table turns each computation into a pivot) and DuckDB for the catalog
(no concurrent writers, no row-level constraints for supersession). Each table has a typed file and a raw-text file;
evidence is shown from the raw one, so users see the cell as published.

**Raw files are kept by SHA-256 and never rewritten; ingesting the same bytes is a no-op.** This makes
`POST /v1/files` safe to retry and `tant seed` idempotent. The synthetic generator pins every timestamp openpyxl
writes, so it is deterministic to the byte (an earlier version was not, and re-seeding duplicated every workbook).

**Late and restated data supersede by logical key.** `table_key` is the title without its dates plus the first
year covered; a newer vintage or a restatement becomes current and the old row points at it. A partial unique index
guarantees at most one current table per key, in the database, not in code. An older vintage that arrives late
stays behind the newer one.

**What cannot be extracted is quarantined with the reason, never dropped.** A file whose extraction the schema
refuses (a CHECK violation) is rolled back on its own, logged, and counted; the rest of the run continues. Each file
is its own transaction, so a crash keeps every file before it.

## Retrieval

**Two stages.** Stage 1 ranks current tables by reciprocal-rank fusion (k = 60) of full-text rank over the table
summary (GIN) and cosine distance of the summary embedding (HNSW). Stage 2 opens the top 8 candidates and matches the
question's n-grams against actual distinct cell values (DuckDB over Parquet, cached per file since files never
change), column names and the title; it keeps 3. The matched rows are the evidence shown before any computation.

Stage 2 was re-tuned by measurement, not inspection. In the first version it made stage 1 worse (P@1 0.99 → 0.84 on
the synthetic set, 0.91 → 0.55 on the real one) because a year in the question linked to every numeric column whose
range contained it (14 columns of the Census components table), column-name hits were summed across wide tables,
and the title counted for nothing. Each kind of evidence now counts once per distinct thing matched, a year-like
number links only to a year column when the table has one, and title words count. After: P@1 1.00 synthetic,
0.82 real. Full before/after in the README.

**Join partners are pulled in through shared keys.** A table whose summary does not resemble the question
("... companies headquartered in India" needs the companies table, joined on ticker to segment revenue) is never in
stage 1's top 8. After stage 2, the tables that share a key column name with the best candidate are scored the same
way, and the best one that matches question words the best candidate does not is added. Joins went from 0/12 to
8/12 correct. Rejected: a larger stage-1 pool (cost grows with every question, and the partner still ranks low).

**Embeddings: bge-small-en-v1.5 (384 dimensions) locally through ONNX.** Rejected: a hosted embedding API (a second
network dependency on the critical path, and data leaving the machine for every ingested table). The model is baked
into the image; a running service never downloads. Queries use one ONNX thread (the API runs requests concurrently);
batch ingestion uses four, 2.8x faster here. If the model fails to load, retrieval continues lexical-only and every
answer says so in `degraded`.

**HNSW, m = 16, ef_construction = 64, default ef_search = 40.** Rejected: IVFFlat, whose recall depends on lists
chosen for a corpus size we do not have yet, and which needs a rebuild as the corpus grows; HNSW takes inserts as
tables arrive. Recall against exact search, per ef_search, is in `docs/evidence/vector_recall.json` (see README).

## Computation

**Every number comes from DuckDB, never from a language model.** A planner (rules, or Claude) produces a `QueryPlan`:
tables, joins, filters, a measure and an aggregation, as structured data. The plan is validated against the catalog
(tables are candidates, columns exist, types fit, a join per extra table) and compiled to one parameterized
statement; table paths and values are bound parameters, identifiers are quoted catalog names. DuckDB runs it in an
in-memory connection limited to the Parquet directory, with configuration locked, a memory cap, two threads and a
5 s timeout. The answer shows the SQL with parameters inline, the plan, the rows that contributed and what was
excluded (totals, duplicates).

**Two planners.** The rule planner is deterministic, free, and the CI gate. Claude, when a key is configured, sees
only schemas, example values and matched cells (never rows), returns a plan through structured output, gets one
retry with the validator's reason, and is capped at `TANT_CLAUDE_MAX_CALLS` calls, 4,000 output tokens and
`TANT_CLAUDE_TIMEOUT_S` per call. Any API failure falls back to rules and is listed in `degraded`. The Claude planner
was **not** evaluated in this repository (no API key was used); every committed number is the rule planner.

**The text-only baseline** embeds rows flattened to prose (8 rows per chunk) with the same model and retrieves the
top 5 chunks. Without a reader model, it is scored by an upper bound: the gold answer is written in the retrieved
text, or every row the answer needs is in it. This flatters the baseline (a reader still has to find and do the
arithmetic), so beating it is a conservative claim. `tant eval --reader` adds Claude as a real reader.

## Service

**Bearer tokens, two roles.** Readers ask and browse; the admin token uploads and reads the audit log and the
quarantine. Compared in constant time; dev tokens are refused outside `TANT_ENV=dev`. Rejected: users and sessions
(there is no notion of a user's own data here).

**Least privilege in the database.** Three login users: the owner runs migrations; `tant_ingest` writes the catalog
but cannot read the audit log; `tant_api` reads the catalog and only inserts into the audit log. Integration tests
prove each refusal.

**Errors are one shape** (`{"error": {code, message, request_id, details}}`); a database outage is a 503 with
`Retry-After`, the pool reconnects on its own, and `/readyz` exercises PostgreSQL, a DuckDB read of a real Parquet
file and an embedding.

**Lists use keyset cursors** (opaque, validated, stable sort on a unique key). **`POST /v1/ask` streams** NDJSON stages
(retrieving, retrieved, planning, computing, computed, answer) so the UI shows real progress.

**Latency budget: p95 under 2 s for `POST /v1/ask` with 4 concurrent clients on one API process**, rule planner.
With Claude planning, add its call (capped at 30 s, typically seconds). Measured in `docs/evidence/loadtest.json`.

## What breaks first at 10x

Stage 2's distinct-value scans. Each candidate table costs one DuckDB `GROUP BY` per text column; the per-process
LRU cache (512 entries) absorbs repeats, but at 10x tables and traffic the cache thrashes and the API is CPU-bound on
DuckDB. The change: persist distinct values per text column at ingestion (a `column_value` table with a trigram
index, or a per-table value dictionary in Parquet) so stage 2 is an index lookup, not a scan. Second: ingestion
embedding is CPU-bound in-process (about 1 s per WikiTableQuestions table on this laptop, 614 tables in 561 s); move it to a worker queue.

## Development environment

**pgvector without Docker.** Docker Desktop's engine hung on this machine; development used the installed
PostgreSQL 18 with a community Windows build of pgvector 0.8.6 (github.com/andreiramani/pgvector_pgsql_windows,
zip SHA-256 `bda17eb9…1ed62`) loaded into a private cluster through `extension_control_path`. Compose and CI use the
official `pgvector/pgvector:pg17` image.

## Deliberately not built

- A cell-value index for stage 2 (see "What breaks first"); the LRU cache is enough at this size.
- Comparisons across two tables of the same series ("change from 2021 to 2023" when the statement is split into
  FY2021-22 and FY2023-24 files). The rule planner compares within one table; 9 of 12 synthetic "difference"
  questions fail on this. The fix is a union of the same-key tables at planning time.
- HTML table extraction beyond what the reader handles; PDF reports (no PDF tables in the sources).
- Multi-tenant isolation; per-user data.
