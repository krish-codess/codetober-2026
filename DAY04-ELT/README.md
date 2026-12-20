# Menu Inflation Machine

Codetober day 04, ELT and analytics engineering.

What restaurants charged for the same item over thirteen years, and when the portion quietly
shrank. Archived menu pages are loaded raw into PostgreSQL, dbt snapshots turn them into a
Type 2 history per item, a matching layer keeps an item's identity through renames, and a
price index over a consistent basket is compared with the official CPI for food away from home.

**Status, plainly.** The pipeline, the dbt project, the report site and its browser tests run
on this machine and the numbers below come from those runs. Three things are **not verified**:
the Docker images and compose stack (Docker's engine does not start on the development
machine), the CI workflow (nothing has been pushed), and ten of the twelve integration tests
(the run was interrupted and has not been repeated). See [Limitations](#limitations).

![Home page: national chains against the official CPI](docs/screenshots/home-desktop.png)

## Architecture

```mermaid
flowchart LR
    WB[Wayback Machine<br/>archived chain menus] --> C[mim collect]
    FRED[FRED<br/>BLS CPI series] --> C
    GEN[mim generate<br/>synthetic cities + truth log] --> L
    C --> L[landing files<br/>immutable, sha256]
    L --> LD[mim load<br/>pydantic contract]
    LD --> RAW[(raw.*<br/>append-only)]
    LD --> Q[(raw.quarantine)]
    RAW --> STG[staging]
    STG --> INT[intermediate<br/>captures, as-of view]
    INT --> SNAP[snap_menu_items<br/>dbt snapshot, replayed per month]
    SNAP --> ID[identity + versions<br/>rename matching]
    ID --> MB[marts_build<br/>contracts + tests]
    MB -- all tests pass --> M[(marts<br/>schema swap)]
    M --> EV[Evidence static site]
    MB --> DOCS[dbt docs, lineage]
    DG[Dagster<br/>assets, schedule, sensor] -.orchestrates.-> LD
    DG -.-> SNAP
    DG -.-> MB
```

One PostgreSQL database, four roles: the owner runs migrations; `mim_loader` can only append to
`raw`; `mim_transformer` reads `raw` and owns what dbt builds; `mim_reporter` reads `marts` and
nothing else. Stack: dbt Core 1.12, PostgreSQL 18 locally (17 in compose and CI), Python 3.11, Dagster, Evidence
40 (open source), Docker. No substitutions; choices and rejected alternatives are in
[DECISIONS.md](DECISIONS.md).

## Run it

Without Docker (this is the path that was run):

```bash
cd ELT
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[ui,dev]"
cp .env.example .env                              # set the four MIM_*_URL values
mim db migrate && mim db set-passwords            # schemas, constraints, roles
mim generate --per-city 10                        # synthetic cities, next to the real captures in data/
mim load                                          # validate, quarantine, append to raw
mim run                                           # snapshot replay, dbt build + tests, publish
mim health                                        # six checks against the live database
(cd report && npm ci) && mim report sources && mim report build:strict
(cd report && npx playwright install chromium && npm run test:e2e)
```

`mim collect wayback` and `mim collect cpi` refresh the real data; they are not needed for a
first run because the collected landing files are committed in `data/landing/`.
`dagster dev -m mim.orchestration` opens the asset graph, schedule and sensor.

With Docker (written, **not run**, see status above):

```bash
cp .env.example .env    # replace every CHANGE_ME
docker compose up --build
# report on http://localhost:8080, lineage on http://localhost:8080/lineage/, Dagster on :3000
```

## The six requirements, with evidence

| requirement | where | evidence |
|---|---|---|
| Type 2 snapshots with effective and expiry timestamps | `dbt/snapshots/snap_menu_items.sql`, replayed by `mim snapshot` one month at a time so each version is stamped with its capture time, not the run's clock | 64,483 snapshot rows over 158 replayed months; `dim_item_history` has `effective_from` / `effective_to` and a singular test that an item's versions are contiguous |
| Identity stable across renames and description rewrites | `int_item_key_links`, `int_item_identity` (normalised key, then trigram matching within a restaurant) | 1,457 renames kept on one `item_id`. Against planted truth: precision 0.998, recall 0.963 at the chosen threshold ([matching.md](docs/measurements/matching.md)) |
| Portion and description changes separate from price changes | `fct_item_changes.change_type`, `fct_shrinkflation_events` | 851 portion cuts detected in generated menus, precision 1.0, recall 0.986 where the menu prints a portion; 495 of the 857 published events have an unchanged menu price |
| Defensible index over a consistent basket, rebasing documented | `fct_price_index`, `fct_inflation_vs_cpi`, [INDEX_METHOD.md](docs/INDEX_METHOD.md) | chained matched-model Jevons, unit-tested by hand-computed cases in `dbt/models/unit_tests.yml` |
| Run fails when uniqueness or referential tests fail | dbt contracts and tests on every model; `mim publish` refuses a build that did not pass | Happened for real: the first full build failed a test, exited 1 and nothing was published (D16). The integration tests that plant a duplicate key and a dangling reference exist but have not completed a run |
| Generated documentation with lineage | `mim dbt docs generate --static` | Generated locally (one 3.1 MB HTML file with the lineage graph). CI publishes it under `/lineage/`; that step is unverified |

Tests that ran: 117 dbt tests (10 unit tests included) on the full dataset, 45 Python unit
tests, 12 browser tests (6 journeys at desktop and phone width), ruff and mypy clean.

## Volume, runtime budget and measurements

Dataset: 464,285 menu lines (59,553 real, 404,732 generated) in 20,874 captures of 195
restaurants, 2013 to 2026; 63,026 item versions; 719,006 item-month prices.

| stage | budget | measured | source |
|---|---|---|---|
| load | 2,000 lines/s | 3,324 lines/s | `ops.stage_run` |
| snapshot replay | 10 s per month | 6.0 s mean, 12.6 s max; about 20 min for all 158 months | `ops.stage_run` |
| dbt build with tests | 2 min | 67 s mean, 82 s max | `ops.stage_run` |
| publish (schema swap) | 1 s | 0.16 s | `ops.stage_run` |
| report build | 5 min | about 4 min | wall clock, one run |

Laptop numbers, 16 GB machine with under 1 GB free during the runs. Full table, table sizes and
an `EXPLAIN (ANALYZE, BUFFERS)` for each index with and without it:
[performance.md](docs/measurements/performance.md). One index does not speed up the query it
sits next to and is kept as a uniqueness constraint; the file says so.

**What breaks first at 10x** (documented, not built):

1. A late capture forces `mim snapshot --rebuild`, which is linear in months and dominated by
   dbt start-up: 20 minutes now, and each month's merge grows with the number of restaurants.
   First fix: replay only from the late month (keep a copy of the snapshot per year).
2. `int_item_month_prices` is items x months (0.7M rows now, 7M at 10x) and the index model
   self-joins it. Still fine in PostgreSQL, but the full refresh after a rebuild stops being
   a one-minute step.
3. The report ships `item_history` to the browser as Parquet (63k rows, 4.8 MB for all
   sources). At 10x the item page should query per restaurant instead.

`raw` itself is not the limit: it is append-only and loaded by COPY.

## Reliability, security, observability

- **Retries.** Collectors retry with exponential backoff from 2 s, capped at 60 s, four
  attempts; five consecutive failures stop the source (`SourceDown`) and the run continues
  with the files already landed. Collection is resumable.
- **Idempotency.** A landing file is identified by its sha256 and loads in one transaction;
  loading it twice is a no-op. A month is recorded as snapshotted only after it succeeded.
- **Late data.** Raw accepts it at any time; `mim health` and the build report captures older
  than the snapshot cursor, and the remedy is an explicit rebuild (D7).
- **Input validation** at the boundary by a pydantic contract; rejects go to `raw.quarantine`.
- **Parameterised queries** everywhere a value is bound; the only formatted SQL is fixed
  identifiers in `mim/measure.py`.
- **Secrets** only in environment variables; `.env` is ignored and `.env.example` has
  placeholders.
- **Least privilege:** one role per job, enforced by grants and an append-only trigger on raw.
- **Logs** are JSON lines with a `run_id` shared by every stage of a run; stage timings and
  row counts go to `ops.stage_run`; `mim health` exercises the database, roles, freshness,
  published marts and late captures.

## What the data says

- **Generated cities** (6 cities, 180 restaurants): menu indexes of 139 to 151 in mid 2026
  (January 2016 = 100) against official CPI of 150 to 163 in the five cities whose series is
  still published. Their price drift was seeded from
  national inflation, so this shows the index works, not what those cities charged.
- **Real chains** (15 chains): the index reaches 112.7 against a CPI of 153.1. The source is
  the reason: the aggregator's pages sit unchanged for years and catch up in jumps
  ([DATA_PROFILE.md](docs/DATA_PROFILE.md)). This series is not a measure of fast-food
  inflation.
- **Shrinkflation:** 857 events, average portion cut 15.4%, average rise in price per unit
  20.8%. Almost all are in generated data; the real pages print too few portions (7 real
  portion decreases).
- **Churn** by restaurant type is on the report's churn page.

![Item timeline](docs/screenshots/items-desktop.png)

More screenshots, desktop and phone, in [docs/screenshots](docs/screenshots).

## Deploy, rollback, backup

[OPERATIONS.md](docs/OPERATIONS.md). In short: CI runs the pipeline against a throwaway
PostgreSQL and builds the site; a scheduled or manual job runs the month against a managed
PostgreSQL and deploys the static site. `mim publish --rollback` swaps the previous marts
back. Backup is a dump of `raw` plus the landing files; dump and restore were rehearsed
([transcript](docs/measurements/restore_rehearsal.txt)). The deploy job has never run.

## Reference

- [DECISIONS.md](DECISIONS.md): sixteen decisions and what was deliberately not built.
- [DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md): every table and column, generated from the
  dbt project by `mim docs dictionary`.
- [INDEX_METHOD.md](docs/INDEX_METHOD.md): basket, formula, rebasing, CPI comparison.
- `mim --help`: the command reference, generated from the code. There is no HTTP API (D12).

## Limitations

- **Unverified:** Docker images and compose, the CI workflow and Pages deploy, and ten of
  twelve integration tests (migration rollback and the Dagster one-month run did pass).
- **The real series is weak.** One third-party aggregator, stale prices, roughly quarterly
  captures, 15 of 23 chains collected (one of them with a single capture), and two site
  redesigns across which many items were not matched and count as retired and re-added.
- **City data is synthetic.** No public archive has independent restaurants per city with
  printed portions.
- **No expenditure weights.** Every restaurant counts equally within a city and cuisine.
- **Portions** are parsed by one regular expression; multi-part portions ("2 tacos and a 16 oz
  drink") are read by their first quantity.
- **A rebuild is all or nothing** (see the 10x note).
- The index model's sanity bound on monthly change applies only to cells of five or more
  restaurants (D16).
