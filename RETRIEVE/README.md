# Tables are not text

Codetober day 27 · RETRIEVE · retrieval and question answering over spreadsheets, financial statements and
statistical tables

Most retrieval systems flatten a spreadsheet into prose and let a language model read the digits back. This one keeps
each table's structure (multi-row headers, merged cells, units, scale, totals), finds the right table and then the
right rows in two stages, and computes every number in DuckDB. Each answer comes with the exact SQL that ran, the
rows that contributed (highlighted, as published), and the tables it considered.

## What it found

Every number below comes from a file in [docs/evidence/](docs/evidence/), produced by a command in this repository.

**Accuracy against text-only RAG** (`tant eval`, rule planner, 95% bootstrap intervals). Text-only RAG is the same
embedding model over the same tables flattened to prose, top 5 chunks, scored by an *upper bound*: the gold answer
is written in the retrieved text, or every row it needs is there. No reader is that good, so this flatters the
baseline.

| Question set | n | Table pipeline, numeric accuracy | Text-only RAG, numeric upper bound |
|---|---:|---:|---:|
| Synthetic statements, registries, a CSV export (gold from the generator) | 101 | **0.856** (0.789 to 0.922) | 0.367 (0.267 to 0.467) |
| Real Census and OMB tables (gold read from named cells by a separate script) | 22 | **0.667** (0.476 to 0.857) | 0.809 (0.619 to 0.952) |
| WikiTableQuestions, unseen-table test split, seeded sample, retrieval over all 2,104 tables | 100 (43 numeric) | 0.023 (0.000 to 0.070) | 0.651 (0.488 to 0.791) |

- On the synthetic set, the advantage is clearest on aggregation. Sums go 1.00 against 0.68 for text, averages
  1.00 against 0.00, maxima 1.00 against 0.33. Text-only retrieval cannot add up rows it did not retrieve.
- **On the real set, the text-only upper bound beats the table pipeline.** Most real questions are single-cell
  lookups ("population of Texas in 2024"), where the number is written in the retrieved prose. Of the pipeline's 7
  misses, 3 pick the right table and the wrong column ("Total Population Change" for births or deaths, "Total
  outlays" for on-budget outlays), 1 picks the wrong table, and 3 are comparisons or year ranges the rule planner
  cannot express or that match no rows. It never returns a guessed number: those 3 say so. Requirement 5 holds on
  the synthetic set and not on the real one. See Limitations.
- **WikiTableQuestions is where it fails.** The benchmark gives a model the table. Here, retrieval has to find it
  among 2,104, and finds it first 28% of the time. Even with the right table, the rule planner answers 2 of 28: the
  questions are open-ended ("who was the only player to score below par?", "how many designers do not have an
  associated publication?"), and keyword rules do not express them. This is the case the Claude planner exists
  for, and it was not measured. The text-only upper bound (0.65) is high because short answers such as "3" appear
  in almost any retrieved text.
- Joins: 8 of 12 synthetic join questions are answered correctly ("combined segment revenue in 2024 of companies
  headquartered in India" joins the companies registry to segment revenue on ticker, see `JOIN` in the SQL).

**Table retrieval precision** (the gold table ranked first):

| | Synthetic | Real | WTQ |
|---|---:|---:|---:|
| Stage 1 alone (vector + full text) | 0.990 | 0.909 | 0.21 |
| Two stages (then rows) | **1.000** | **0.818** | 0.28 |
| Two stages, recall at 3 | 1.000 | 1.000 | 0.38 |

The first version of stage 2 made retrieval worse, not better (synthetic 0.99 → 0.84, real 0.91 → 0.55). Measuring
it found three scoring defects. They were fixed and the same sets re-run:

| | before | after |
|---|---:|---:|
| Synthetic numeric accuracy | 0.678 | 0.856 |
| Synthetic joins | 0 / 12 | 8 / 12 |
| Real numeric accuracy | 0.381 | 0.667 |
| Real two-stage P@1 | 0.545 | 0.818 |

**Latency** ([docs/evidence/loadtest.json](docs/evidence/loadtest.json), `scripts/loadtest.py`): `POST /v1/ask`, rule planner, 4 concurrent clients against one API process on a laptop, 200 requests over the real question set with all 2,216 tables loaded: **p50 286 ms, p95 1,236 ms, p99 1,693 ms**, 10 requests/s, no errors. That is within the 2 s p95 budget. The 200 requests repeat 22 distinct questions, so stage 2's per-file value cache is warm. Cold questions are slower: the WikiTableQuestions run, each question new, had a p50 of 2.9 s.

**Vector index** ([docs/evidence/vector_recall.json](docs/evidence/vector_recall.json)): HNSW recall@10 against exact search, over the 123 evaluation questions, is 1.00 at every `ef_search` from 10 to 200 on both indexes (2,216 table summaries, 10,284 text chunks). Server-side, the chunk index scan takes 2.8 ms against 33 ms for the exact sort ([docs/evidence/explain.md](docs/evidence/explain.md)). The default `ef_search = 40` is kept for headroom as the corpus grows.

## Architecture

```mermaid
flowchart LR
  subgraph ingest["Ingestion (tant ingest / POST /v1/files)"]
    F[xlsx · csv · html] --> R[raw file by SHA-256<br/>immutable]
    R --> X[extract: header rows, merged cells,<br/>units, scale, totals, sections]
    X -->|refused| Q[(quarantine)]
    X --> P[Parquet: typed + as published]
    X --> E[summary + embedding<br/>bge-small, local ONNX]
  end
  E --> PG[(PostgreSQL + pgvector<br/>catalog · HNSW · GIN · audit)]
  P --> DD[(Parquet files)]

  subgraph ask["POST /v1/ask"]
    Qn[question] --> S1[stage 1: tables<br/>RRF of HNSW + full text]
    S1 --> S2[stage 2: rows<br/>cell values, columns, title<br/>+ join partners]
    S2 --> PL[planner: rules or Claude<br/>structured QueryPlan only]
    PL --> V[validate against catalog<br/>compile parameterized SQL]
    V --> DK[DuckDB over Parquet<br/>sandboxed, 5 s cap]
    DK --> A[answer + SQL + rows + tables]
  end
  PG --> S1
  DD --> S2
  DD --> DK
  A --> AU[(query_audit)]
  A --> UI[React UI behind nginx]
```

The language model never produces a digit that reaches the user. It picks tables, columns, filters and an
aggregation as a validated structure. DuckDB computes the value, and the answer shows the statement it ran.

## Run it

### With Docker (one command)

```bash
cd RETRIEVE
cp .env.example .env        # replace every CHANGE_ME (tokens and three database passwords)
docker compose up --build   # db -> migrate -> seed -> api -> web
# http://localhost:8080, then enter TANT_READ_TOKEN in the page
```

The first `up` downloads the pinned Census, OMB and WikiTableQuestions files, checked against SHA-256s in
`tant/sources.py`. It then ingests 2,100+ tables, which takes a while because embedding is CPU-bound. To start
quickly, set the seed command to `["seed", "--no-wtq"]` (or `--offline`, synthetic only) in `docker-compose.yml`.
**Not verified here:** Docker's engine was unavailable on the development machine during this build, so the compose
stack and the images have not been run end to end. CI builds both images. Everything else below was run.

### Without Docker

Needs Python 3.11, Node 22, and PostgreSQL 17+ with pgvector.

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
psql -c "CREATE DATABASE tant" && psql tant -c "CREATE EXTENSION vector"
export TANT_ENV=dev TANT_DATABASE_URL=postgresql://<user>@127.0.0.1:5432/tant
tant migrate
tant seed --no-wtq          # or: tant seed (adds WikiTableQuestions, about 40 minutes on a laptop)
tant serve                  # http://127.0.0.1:8000/docs
cd web && npm ci && npm run dev    # http://127.0.0.1:5173, token: dev-only-token-change-me
```

In development the two tokens default to `dev-only-token-change-me`, and the API refuses that default outside
`TANT_ENV=dev`. Every stage is its own idempotent command: `tant generate`, `tant fetch`,
`tant ingest PATH --dataset NAME`, `tant eval`. Ingesting the same bytes twice is a no-op.

### Ask

```bash
curl -s localhost:8000/v1/ask -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"question":"What was the combined segment revenue in 2023 of companies headquartered in Germany?"}'
```

The response has `answer` (value, unit, scale and a display string), `computation` (the SQL with parameters inline,
the parameterized form, the plan, what was excluded), `evidence` (the contributing rows as published, with the
columns the query used), `tables` (used and candidate), `degraded` (every dependency that failed on the way) and
`timings_ms`. Send `Accept: application/x-ndjson` to stream the stages.

## API

Generated from the code: [docs/openapi.json](docs/openapi.json), or `/docs` on a running API. A test fails if the
committed file drifts from the code. To regenerate:
`python -c "import json; from tant.api import app; print(json.dumps(app.openapi(), indent=2, sort_keys=True))" > docs/openapi.json`.

| Endpoint | Token | |
|---|---|---|
| `POST /v1/ask` | read | answer a question; JSON, or NDJSON stages |
| `GET /v1/tables`, `/v1/tables/{id}`, `/v1/tables/{id}/rows` | read | browse; keyset cursors |
| `POST /v1/files` | admin | upload xlsx/csv/tsv/html up to 50 MB; same bytes again → 200 with the first result |
| `GET /v1/audit` | admin | every question with its SQL, parameters and answer |
| `GET /v1/quarantine` | admin | what could not be extracted, and why |
| `GET /healthz`, `/readyz`, `/metrics` | none | liveness; readiness exercises PostgreSQL, a DuckDB read and the embedding model |

Errors always look like `{"error": {"code", "message", "request_id", "details"}}`. A database outage returns 503 with
`Retry-After`.

## Tests

| Suite | What it covers | Result here |
|---|---|---|
| `pytest -m "not integration"` | extraction rules on grids shaped like the real files, cell parsing, plan compilation and DuckDB execution, the rule planner end to end, generator determinism, the OpenAPI contract | 63 passed |
| `pytest -m integration` (needs `TANT_TEST_ADMIN_URL`) | a fresh database with the real migrations, ingestion through the ingest user, the API through the API user: answers against the generator's truth (lookup on a restated statement, a join, an argmax), supersession, audit, streaming, auth on every path, validation and malformed input, cursor pagination, idempotent upload, least privilege, catalog invariants, and a database outage (503, readiness, recovery) | 14 passed (PostgreSQL 18 + pgvector 0.8.6) |
| `npx vitest run` | UI component logic: streaming progress, answer, SQL, evidence, error states | 5 passed |
| `npx playwright test` | the primary journey on desktop and phone against the real API: ask a join question, see the answer, SQL and highlighted rows, open the source row | 2 passed (desktop, Pixel 7); screenshots in [docs/screenshots](docs/screenshots/) |
| `tant eval --gate eval/gate.json` | the evaluation regression gate: fails the build if accuracy or table retrieval drops below the committed floors | passes at the committed numbers (floors 0.80 synthetic and 0.60 real numeric accuracy) |

CI ([.github/workflows/retrieve.yml](../.github/workflows/retrieve.yml)) runs lint, format, mypy and unit tests; the
integration suite and the evaluation gate against a pgvector service container; the web type check, tests and build;
and both image builds. CI has not run on GitHub for this branch yet.

## Operations

- **Deploy:** `docker compose up -d --build` with a filled `.env`. Images are tagged `TANT_IMAGE_TAG`. To deploy a
  version, build with a new tag, `docker compose up -d`, then run `scripts/verify.sh http://localhost:8080 $READ $ADMIN`.
- **Verify from outside:** `scripts/verify.sh <url> <read-token> <admin-token>` checks health, readiness, auth,
  validation, a real answer with SQL and rows, the audit entry, and an idempotent upload. Run against a local API serving as the least-privilege `tant_api` user: 13 of 13 checks passed.
- **Roll back the application:** set `TANT_IMAGE_TAG` to the previous tag and `docker compose up -d api web`.
- **Roll back the schema:** `docker compose run --rm migrate migrate -1` (every migration has a tested downgrade),
  and `migrate head` to go forward. `scripts/rollback-drill.sh` does both against a running stack and verifies
  before and after. Run locally: with migration 0002 rolled back, `GET /v1/tables` returned a structured 500 with a request id (the API user had lost its grants); after `migrate head` the stack verified again.
- **Backup:** the database with `docker compose exec db pg_dump -U tant_owner -Fc tant > tant.dump`, and the data
  volume (`raw/` is the source of truth, `parquet/` can be rebuilt by re-ingesting `raw/`) with
  `docker run --rm -v retrieve_tant-data:/d -v "$PWD":/b alpine tar czf /b/tant-data.tgz -C /d raw parquet`.
  Restore with `pg_restore -d tant` and the reverse `tar`.
- **Observe:** JSON logs with a `correlation_id` on every line, the same as the response's `X-Request-ID` and
  `query_audit.request_id`. Prometheus metrics at `/metrics` (not exposed through nginx): request counts and latency
  per route, time per `/v1/ask` stage, answers by outcome and planner, degradations by kind, database unavailability.

## Data

| Source | What | Tables |
|---|---|---:|
| US Census Bureau | state population estimates (two vintages: 2024 must stay current when 2023 arrives late), components of change with three-row headers, median household income by state (H-8) | 5 |
| OMB Historical Tables (FY2025 budget) | receipts and outlays by source and function, 1789/1901/1940 onward, with footnote markers and "*" cells | 3 |
| Generator (`tant/synth.py`) | 40 companies' quarterly statements (title and unit rows, two-row merged headers, section rows, accounting negatives, dashes, totals rows), a registry with a duplicate row and "n/a", a CSV export with duplicated rows and mixed number formats, an employment table with suppressed cells, a late restatement | 84 |
| WikiTableQuestions 1.0.2 | the benchmark's CSV tables | 2,104 files (2,091 extracted, 7 partially, 6 quarantined) |

Profile, schema and units are in [docs/data-dictionary.md](docs/data-dictionary.md). Index plans with EXPLAIN ANALYZE
are in [docs/evidence/explain.md](docs/evidence/explain.md).

## Limitations

- **Requirement 5 is met on synthetic data, not on the real set.** The real set (22 questions) is mostly single-cell
  lookups, where text retrieval does well, and the rule planner matches column names by word overlap, so it picks
  "Total Population Change" when asked for births. The Claude planner reads column names in full but was not
  evaluated (no API key was spent), so whether it closes the gap is unmeasured.
- **Comparisons across a split series fail.** A statement published as FY2021-22 and FY2023-24 files is two tables;
  "change from 2021 to 2023" needs both. The rule planner compares within one table, so 9 of 12 synthetic
  "difference" questions are unanswered. It says why, and never guesses.
- "How much X did *Energy companies* earn" is read as a lookup, not a sum, by the rule planner (4 of 12 join questions).
- Stage 2 scans each candidate's distinct text values in DuckDB. A per-process cache absorbs repeats. Past a few
  thousand tables and real traffic, this is the first thing to break (see DECISIONS.md).
- Extraction handles one header block per table region and up to five header rows. Tables printed sideways,
  footnotes inside header cells and PDF reports are out of scope.
- A batch evaluation runs in one transaction, so its audit rows share one `asked_at`. API requests are audited per
  request.
- The compose stack and images were not run on the development machine (Docker was down). Development used native
  PostgreSQL 18 with a community Windows build of pgvector (see DECISIONS.md).
