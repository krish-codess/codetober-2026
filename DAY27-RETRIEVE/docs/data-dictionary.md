# Data dictionary

Two stores. PostgreSQL holds the catalog (what was received, what was extracted, what each column means, the vector
indexes, the quarantine and the audit log). Parquet files on disk hold the cells; DuckDB reads them for every
computation. The schema is `migrations/versions/0001_catalog.py`; grants are `0002_least_privilege_roles.py`.

## PostgreSQL

### `source_file`: every file ever received, by content

| Column | Type | Null | Meaning |
|---|---|---|---|
| id | bigint identity | no | primary key |
| sha256 | char(64) | no | content hash, **unique**: the same bytes are one file however often they arrive (idempotent upload) |
| filename | text, 1–255 chars | no | name as received (for WikiTableQuestions, the benchmark's own path, e.g. `csv/203-csv/733.csv`) |
| media_type | text | no | `xlsx`, `csv`, `tsv` or `html` |
| size_bytes | bigint > 0 | no | bytes; uploads are limited to 50 MB |
| dataset | text, `^[a-z0-9][a-z0-9_-]{0,39}$` | no | `synthetic`, `census`, `omb`, `wtq`, `uploads`, … |
| raw_path | text | no | the immutable copy, `raw/<sha[:2]>/<sha>.<ext>`; never rewritten |
| status | text | no | `extracted`, `partially_extracted` (some blocks quarantined) or `quarantined` (nothing usable) |
| received_at | timestamptz | no | arrival time |

### `extracted_table`: one row per table found in a file (a sheet may hold several blocks)

| Column | Type | Null | Meaning |
|---|---|---|---|
| id | bigint identity | no | primary key; also the keyset for `GET /v1/tables` |
| source_file_id | bigint → source_file | no | cascade on delete |
| dataset | text | no | copied from the file, so retrieval filters without a join |
| sheet, block | text, int ≥ 0 | no | where in the file; **unique** with source_file_id |
| title | text | no | the title rows above the header, or the file stem |
| table_key | text | no | logical identity across vintages: the title without dates, plus the first year covered |
| vintage | int 1800–2200 | yes | the newest year in the title or the year column; null when the table has no calendar years |
| restated | bool | no | the title says restated/revised |
| is_current | bool | no | the version served; **at most one current row per (dataset, table_key)** (partial unique index) |
| superseded_by | bigint → extracted_table | yes | the newer table that replaced this one; must be null while current (CHECK) |
| layout | text | no | `wide` (as published) or `unpivoted` (year/period headers turned into `year`, `period`, `value` columns) |
| cell_range | text | no | the source range, e.g. `A4:K40` |
| header_rows | int 0–5 | no | header rows merged into column names |
| n_rows | int > 0, n_cols int ≥ 2 | no | shape after extraction |
| notes, warnings | text[] | no | footnotes found under the table; what extraction had to guess |
| parquet_path, raw_parquet_path | text | no | the typed cells and the cells as published (see below) |
| summary | text | no | what stage-1 retrieval matches against: title, file and sheet, column names with units, the most frequent text values, the year range, footnotes |
| summary_tsv | tsvector, generated | no | `to_tsvector('english', summary)`; GIN index for the lexical half of stage 1 |
| embedding | vector(384) | no | bge-small-en-v1.5 embedding of the summary; HNSW (cosine) for the semantic half |
| created_at | timestamptz | no | |

### `table_column`: what each column of an extracted table means

| Column | Type | Null | Meaning |
|---|---|---|---|
| table_id, ordinal | bigint → extracted_table, int ≥ 0 | no | primary key; name is **unique** per table |
| name | text 1–300 | no | the header path joined with ` / `, e.g. `Annual Change, July 1, 2023 to July 1, 2024 / Vital Events / Births` |
| header_path | text[] ≥ 1 | no | the same header, one element per header row (multi-row and merged headers kept apart) |
| dtype | text | no | `int`, `float`, `date`, `text`, `bool` |
| unit | text | yes | `USD`, `percent`, `persons`, … found in the header, the cells, the title or a section row |
| scale | float > 0 | no | multiplier stated by the source: 1000 for "(in thousands)"; values are stored as published, never rescaled |
| unit_source | text | yes | where the unit came from: `header`, `cells`, `title`, `section`; only for numeric columns (CHECK) |
| semantic | text | yes | `year`, `label`, `section`, `unit`, `scale`, `level`, `flag` (`is_total`, `is_period_total`) |
| null_count, distinct_count | int ≥ 0 | no | profile at extraction |
| null_codes | jsonb | no | the cell texts read as missing and how often: `{"n/a": 3, "—": 2, "(X)": 1}` |
| coerced | int ≥ 0 | no | cells that needed cleaning to fit the type (`$1,234`, `(1,234)` negatives) |
| min_value, max_value | float | yes | numeric range; min ≤ max (CHECK). Stage 2 links question numbers through it |
| sample_values | text[] | no | the most frequent values, shown to planners instead of rows |

### `quarantine`: what could not be served, with why

| Column | Type | Null | Meaning |
|---|---|---|---|
| id | bigint identity | no | keyset for `GET /v1/quarantine` |
| source_file_id | bigint → source_file | no | |
| sheet, block | text, int | yes | null when the whole file was unreadable |
| reason | text | no | e.g. `unreadable file`, `no table found on the sheet`, `no header row could be identified`, `no data rows under the header` |
| detail | jsonb | no | the evidence: the rows looked at, the error |
| created_at | timestamptz | no | |

### `text_chunk`: the text-only baseline's index

Rows flattened to prose (`Column: value; Column: value`), 8 rows per chunk, with the table title on top. Used only
by the baseline in the evaluation; the answer path never reads it.

| Column | Type | Null | Meaning |
|---|---|---|---|
| table_id, chunk_index | → extracted_table, int ≥ 0 | no | **unique** together |
| first_row, last_row | int, last ≥ first | no | the `_row` span covered; chunks tile the table without gaps (data test) |
| content | text | no | the prose |
| embedding | vector(384) | no | HNSW (cosine) |

### `ingest_run`: one row per directory ingestion

started_at, finished_at (≥ started_at), dataset, files_seen, files_new, tables, quarantined (all ≥ 0), status
(`running`, `succeeded`, `failed`), error. A run killed by the machine stays `running`; nothing reads that state.

### `query_audit`: every question asked

| Column | Type | Null | Meaning |
|---|---|---|---|
| id | bigint identity | no | |
| request_id | text | no | the `X-Request-ID`; the same id is on every log line of the request |
| principal | text | no | `reader` or `admin` (which token asked) |
| asked_at | timestamptz | no | transaction start of the request; keyset `(asked_at DESC, id DESC)` for `GET /v1/audit` |
| question | text 1–1000 | no | |
| status | text | no | `answered`, `no_answer`, `error` |
| planner | text | yes | `claude` or `rules` |
| degraded | text[] | no | every dependency that failed on the way, in words |
| table_ids | bigint[] | no | the tables used (or the candidates, when nothing was computed) |
| plan | jsonb | yes | the validated query plan |
| sql, params | text, jsonb | yes | the exact parameterized statement DuckDB executed, and its parameters |
| answer | jsonb | yes | the value with its unit and scale |
| row_count | int ≥ 0 | yes | rows that contributed |
| latency_ms | int ≥ 0 | no | |
| error | text | yes | |

## Parquet (under `TANT_DATA_DIR/parquet/<sha[:16]>/`)

Two files per extracted table, zstd, row groups of 64,000 rows (every table here is one row group; the setting is for
large uploads, where DuckDB's predicate pushdown can then skip row groups).

| File | Columns |
|---|---|
| `<sheet>-<block>.parquet` | `_row` (int, 0-based, stable), `_src_row` (the row in the source sheet), `_src_cols` (source columns), then one typed column per `table_column` row |
| `<sheet>-<block>.raw.parquet` | the same keys, then every column as the original cell text. Evidence is shown from this file, so users see what was published, not what was parsed |

Unpivoted statements have `Line item`, `section`, `level`, `is_total`, `year`, `period` (`Q1`…`Q4`, `Full year`),
`value`, `is_period_total`. `is_total` marks rows such as "Total operating expenses" and `is_period_total` marks the
"Full year" column, so that sums exclude them (a naive sum would double count; see `Computation.excluded`).
