# Price my car (and show your working)

A used-car valuation service that explains itself. You get a price and an 80% range. You also see the factors that
moved the number, as SHAP contributions in dollars, plus real listings of the same model. And you get a straight answer
when the car is unlike anything the model learned from: the range widens with a stated reason, or no number is given.

Trained on the real Craigslist export of 360,863 validated listings, which collapse into 210,750 distinct
cars (April–May 2021). It is evaluated on a temporal split against a tuned linear baseline and a median heuristic, and
the error is reported by price band and by age. The system retrains on a schedule, and immediately when drift shows the
market has moved.

| Test split: 42,150 cars listed 2 May 2021 – 5 May 2021, after everything trained on | Median error | Mean error ($) | Within 10% |
|---|---|---|---|
| **XGBoost** (served) | **15.6%** | **$3,088** | **34.3%** |
| Linear (ridge, tuned on validation) | 17.9% | $3,493 | 29.6% |
| Median of same model and year | 22.0% | $4,291 | 24.8% |

XGBoost's median error is 2.3 percentage points lower than the linear baseline's (95% CI 2.1 to 2.5,
paired bootstrap over the same cars). The 80% range contained the real price for 78.5% (76.8% before the applicability check widened the range for unusual cars) of test cars.

![Valuation with drivers and comparables](docs/screenshots/valuation-desktop.png)

## Contents

- [Run it](#run-it)
- [Architecture](#architecture)
- [The functional requirements, and the evidence](#the-functional-requirements-and-the-evidence)
- [Performance and scale](#performance-and-scale)
- [Reliability](#reliability)
- [Security](#security)
- [Operating it: deploy, retrain, roll back, back up](#operating-it)
- [Tests](#tests)
- [Limitations](#limitations)
- Reference: [API](docs/openapi.json) · [data dictionary](docs/data-dictionary.md) · [data profile](docs/data-profile.md) · [decisions](DECISIONS.md)

## Run it

You need Docker with Compose v2. That is all.

```bash
git clone https://github.com/krish-codess/codetober-2026.git && cd codetober-2026/DAY18-LEARN
cp .env.example .env          # then replace every CHANGE_ME (one way: see the comment at the top of the file)
docker compose up --build --wait
```

Open http://localhost:8080 and sign in with `CARPRICE_READ_TOKEN`.

`CARPRICE_SOURCE` in `.env` picks the data:

| | `craigslist` (default) | `synthetic` |
|---|---|---|
| Data | the real export, downloaded once (275 MB, MD5-checked, resumable) | generated with the same columns and defects, plus a known price |
| First start | about 1 h 30 min on 4 cores (download, 2.7 min ingest, 35 s features, 85 min training) | about 4 min |
| Needs network | yes, once | no |

Start-up is idempotent. `docker compose up` again skips files already ingested, partitions already built and a model
already current.

**Without Docker** (Python 3.11, PostgreSQL 17+, Node 22):

```bash
python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
export CARPRICE_DATABASE_URL=postgresql://you@localhost/carprice   # one URL is enough for a laptop
python -m carprice migrate
python -m carprice seed --source synthetic        # or craigslist
python -m carprice serve &                        # http://127.0.0.1:8000/docs
cd web && npm ci && npm run dev                   # http://127.0.0.1:5173, proxies /v1 to the API
```

Each stage also runs on its own: `generate`, `ingest`, `specs`, `features`, `train`, `drift`, `schedule --once`,
`retire`, `openapi`. See `python -m carprice --help`.

## Architecture

```mermaid
flowchart LR
  subgraph batch["batch and scheduler (one CLI, idempotent stages)"]
    direction TB
    raw[(raw files<br/>content-addressed)] --> ingest[ingest<br/>validate, quarantine]
    ingest --> features[features<br/>per posting day]
    features --> train[train<br/>baselines, gate]
    train --> drift[drift<br/>tick: retrain when due]
    drift -.-> train
  end
  subgraph db["PostgreSQL"]
    listing[listing, quarantine] --- feat[listing_features] --- mv[model_version,<br/>band_error, importance] --- val[valuation]
  end
  ingest --> listing
  features --> feat
  train --> mv
  train --> art[(model artifacts<br/>SHA-256 in db)]
  api[FastAPI<br/>value, explain, comparables] --> db
  api -- read-only --> art
  web[React UI] -- /v1 --> nginx[nginx] --> api
```

| Layer | What | Where |
|---|---|---|
| Data | validation contract and quarantine; content-addressed raw files; EPA reference specs; per-day feature partitions; applicability domain | `carprice/ingest.py`, `features.py`, `domain.py` |
| Services | training with baselines, evaluation harness, promotion gate; SHAP explanations; prediction API (value, range, drivers, verdict) | `train.py`, `evaluate.py`, `model.py`, `valuation.py`, `api.py` |
| Interface | valuation page with a contribution waterfall; comparable listings; the model's report card | `web/src/` |
| Analytics | error by price band and age band; feature-importance stability across time folds; drift | `evaluate.py`, `monitor.py` |
| Operations | compose stack, versioned artifacts, scheduler with drift-triggered retraining, verify and rollback scripts | `docker-compose.yml`, `scripts/` |

## The functional requirements, and the evidence

**1. Split temporally, never training on future listings.**
Each car enters once, at its first listing, and cars are split 60/20/20 by that time. Train runs 4 April – 28 April 2021,
validation follows, and test is 2 May 2021 – 5 May 2021. The leakage audit, stored with every model (`model_version.audit`),
checks that the splits do not overlap in time and that no car appears in two splits. 150,113 reposts of a car
already listed were collapsed; without that, the same car would sit in train and in test. Posting date is deliberately
not a feature (D12). Tests: `test_training_smoke_split_is_temporal_and_vehicles_never_cross_splits`,
`test_the_leakage_audit_catches_a_car_in_two_splits_and_time_travel`.

**2. Beat a well-tuned linear baseline, or explain why not.**
The ridge has splines on age, mileage and miles-per-year; per-make depreciation and mileage slopes; missing-value
indicators; and a validation grid over strength and interactions. Every configuration's validation score is stored
(`metrics.experiments`), and the chosen one is alpha 0.3 with per-make slopes. XGBoost beats it on test: 15.6% vs 17.9%
median error, p(better) = 1.00 on a paired bootstrap. The promotion gate refuses any model that does not. That
gate has fired: on the first synthetic generator, whose price was almost log-linear, the ridge was as good as the trees
and the model was rejected. That was a finding about the data, not a bug (D16, README Limitations).

**3. Explain every prediction with contributions a human can check.**
`shap.TreeExplainer` runs on the exact model that made the estimate; it agrees with XGBoost's own `pred_contribs` to
the bit. The contributions are additive in log price, and shown as a waterfall in dollars, largest first. The base value
plus the steps equals the estimate, and `explanation_check` in the valuation response asserts it. Directions are
sanity-checked by a test: an older, higher-mileage or worse-condition version of the same car is valued lower.

**4. Detect vehicles outside the training distribution, and widen or refuse.**
Three checks: support (make, model, model year, category levels), range (age, mileage, miles per year) and density
(distance to the nearest training cars). On the test split:

| Verdict | Share of test cars | Median error | Range coverage |
|---|---|---|---|
| In domain | 90.5% | 15.0% | 78.3% |
| Widened | 9.2% | 23.2% | 63.2% before widening, 81.2% after |
| Refused | 0.3% | 41.4% (had it answered) | no number given |

The cars it flags are the ones the model gets wrong more often. Widening restores the range's coverage on them; refused
cars get no number.

**5. Report error by price band, not one global number.**
`GET /v1/models/{id}/errors`, the report card in the UI, and `band_error` in the database, with bootstrap 95% intervals.
Test split, median error (mean error in dollars):

| Asking price | Cars | Median error | Mean error (95% CI) | 80% range coverage |
|---|---|---|---|---|
| under $5k | 10,049 | 27.7% | $2,148 ($2,065–2,260) | 68.9% |
| $5k–10k | 11,589 | 14.7% | $1,465 ($1,435–1,490) | 84.5% |
| $10k–20k | 11,036 | 12.8% | $2,414 ($2,373–2,454) | 82.3% |
| $20k–35k | 6,451 | 12.3% | $4,280 ($4,202–4,363) | 81.0% |
| $35k–60k | 2,481 | 16.3% | $9,265 ($8,871–9,610) | 71.1% |
| $60k and up | 544 | 27.6% | $26,353 ($24,378–28,382) | 52.9% |

| Age | Cars | Median error | Mean error (95% CI) | 80% range coverage |
|---|---|---|---|---|
| under 3 years | 2,675 | 13.8% | $8,135 ($7,729–8,541) | 75.0% |
| 3–6 years | 6,596 | 12.1% | $4,976 ($4,799–5,142) | 80.0% |
| 6–10 years | 10,413 | 13.2% | $2,963 ($2,891–3,058) | 81.4% |
| 10–15 years | 10,582 | 15.7% | $1,962 ($1,912–2,023) | 80.5% |
| 15 years and up | 11,884 | 22.6% | $2,014 ($1,939–2,085) | 74.0% |

**6. Retrain on a schedule, and detect when market drift degrades accuracy.**
The `scheduler` service ticks daily. Each tick ingests new files dropped in the inbox, rebuilds only the touched
partitions, and scores the served model on cars listed after its data. It retrains when error rises above 1.25× its
test error or prices are biased by more than 5%, and in any case once a model is older than `CARPRICE_RETRAIN_DAYS`.
Demonstrated on synthetic data with a planted market move (trucks +12%, everything else +4%):
`test_market_drift_is_detected_and_triggers_a_retrain_that_is_then_served`, and the CI stack job does the same through
compose. The test asserts that the served model is flagged as degraded on more than 1,000 later cars, that it now prices them more than 4% too low, that price PSI moved, and that the retrained model is promoted with trigger `drift` and is no longer degraded.

Feature importance across 5 rolling time folds keeps its ranking: the lowest rank correlation between any two folds
is 0.97 (`GET /v1/models/{id}/importance`).

## Performance and scale

Measured on this laptop (4 cores, 16 GB RAM, of which about 1.5 GB was free; PostgreSQL 18 with 64 MB shared buffers).
Training and the API numbers were taken while another heavy job held the CPU at 60–100%, so treat them as an upper
bound for this hardware.
The data volume is the real export: 426,880 rows, 1.45 GB of CSV.

| Stage | Budget | Measured |
|---|---|---|
| Ingest (stream from zip, validate, COPY, quarantine) | 5 min | 2 min 40 s, 2,700–2,800 rows/s |
| Features, all 32 partitions | 2 min | 35 s, 11,900 rows/s; an unchanged rerun rebuilds 0 partitions |
| Training (13 fits on the validation grid, test, 5 folds, refit) | 60 min | 85 min (ridge grid 2.4 min, XGBoost grid 8.1 min, fold stability 62 min, refit for serving 11.7 min) |
| Valuation through the API, warm (features, applicability, XGBoost, SHAP, insert) | p95 < 500 ms | p95 454 ms, one client; 1,479 ms with 8 concurrent clients |
| Comparables, largest model (Ford F-150, 14k listings) | p95 < 300 ms | p95 218 ms, one client; 1,475 ms with 8 concurrent clients |

Full numbers: [docs/evidence/api-latency.md](docs/evidence/api-latency.md), [timings per training stage](docs/evidence/real-training.json).
Query plans for every index, with the query each serves: [docs/evidence/explain/](docs/evidence/explain/). One plan
changed the code. Right after a bulk load, the planner's statistics said one row and it chose a nested loop: 245 s for
the training read. Ingest and the feature build now `ANALYZE` after loading, and the read takes 0.19 s.

**Two budgets are missed, and why.** Training took 85 min against 60. Validation chose depth-10 trees, and exact
TreeSHAP costs about trees × leaves × depth² per row, so explaining 2,000 cars in each of 5 folds took 62 min. Measuring
fold importance on 500 cars per fold would cut that by about 4× (the rank correlation between folds was already 0.97);
it has not been rerun yet. The same cost puts exact SHAP for one valuation at about 0.25–0.5 s, so with 8 concurrent
clients both endpoints wait about 1.5 s for CPU. The fix is more API processes, or a depth cap of 8 (validation error
0.411 vs 0.408 in log RMSE) for roughly 4× cheaper explanations.

**What breaks first at 10× (4 million listings).** Training memory: it loads every vehicle into pandas and fits
in-process, at about 1.5 GB at today's size. At 10× it needs about 15 GB and would be killed here. The change is to
build the training frame from a sampled or time-windowed query (the recency weights already make listings older than
a few half-lives nearly worthless), and to train XGBoost from an external-memory `DMatrix` or Parquet chunks. Next is
ingest throughput (single-threaded Python parsing at 2.8k rows/s, so about 25 min for 4M rows): parallel parsing per
file chunk into the same staging table would fix it. The API scales by adding processes; each holds one model (about
30 MB) and a pool of 8 connections. Comparables stay fast because they read one model's rows through an index.

## Reliability

| Dependency | When it fails | What the user sees |
|---|---|---|
| Listings download | retried with resume and capped backoff (2, 4, 8, 16 s), then the batch logs why and exits cleanly | `/readyz` 503 "No listings have been loaded"; the UI shows the error with a retry |
| EPA specs download | retried, then training continues without reference specs | slightly worse estimates; `spec_matched: false` on valuations |
| PostgreSQL (batch) | connect retried 5× with backoff (0.5→8 s, capped 15.5 s total), then exits with the reason | the scheduler retries the tick with backoff (1 min doubling, capped at the tick interval) |
| PostgreSQL (API) | pool times out in 3 s | 503 `database_unavailable` with `Retry-After: 5`; `/readyz` 503; the UI keeps stale data on screen, marked stale |
| Model artifact missing or altered | refused (SHA-256 checked before unpickling) | 503 `model_unavailable`; `/readyz` names it |
| A worker killed mid-ingest, mid-feature-build or mid-training | tested with a real `os._exit(137)` | nothing partial is visible; reruns load exactly once; the served model never changes |

## Security

- **Validation at the boundary:** Pydantic schemas with `extra="forbid"`, and an allow-list pattern on model text. Every error has the shape `{"error": {code, message, request_id, details}}`; no stack traces.
- **Queries:** every SQL statement is parameterised. Ruff's `S608` rule is enforced in CI.
- **Secrets and roles:** secrets come only from the environment. Compose refuses to start without them, and outside `CARPRICE_ENV=dev` the development token is refused.
- **Least-privilege database roles (tested):**
  - owner runs the migrations;
  - batch loads and trains but cannot alter or drop anything;
  - the API reads, inserts valuations, and may update one column (`model_version.status`, for rollback).
- **Containers:** they run as non-root with all capabilities dropped and `no-new-privileges`. The API filesystem is read-only, with the model volume mounted read-only.
- **Edge:** nginx sets `X-Content-Type-Options`, `Referrer-Policy` and a CSP, and does not expose `/metrics`.
- **Artifacts:** each is a pickle and is loaded only if its SHA-256 matches the database.

## Operating it

- **Observability:** JSON logs carry a correlation id on every line, taken from `X-Request-ID` or generated, and echoed in responses. Batch runs carry `<command>-<id>`. Prometheus metrics at `:8000/metrics` cover requests, latency by route, valuations by verdict, valuation duration and dependency failures. `/readyz` checks the database schema version and loads the served model; `/healthz` is liveness only.
- **Deploy:** set `CARPRICE_IMAGE_TAG` to the commit, then run `docker compose up --build --wait`, then `bash scripts/verify.sh http://host:8080 "$READ" "$ADMIN"`. That runs 21 checks over HTTP, including a refusal, idempotency, auth, and the edge not exposing `/metrics`.
- **Retrain now:** `docker compose run --rm batch train --source "$CARPRICE_SOURCE"`. The new model is served only if it passes the gate; otherwise it is kept as `rejected` with its reasons.
- **Roll back a model:** `curl -X POST -H "Authorization: Bearer $ADMIN" http://host:8080/v1/models/<id>/retire`, or `docker compose run --rm batch retire <id>`. The previous complete model is served on the next request. Rehearsed by `scripts/rollback-drill.sh`, which trains, rolls back and re-verifies (run in CI and locally: passed locally on 22 October 2026 against a fresh synthetic database, with `vite preview` as the edge because Docker was not working; the CI job is defined but has not run yet).
- **Roll back the code:** redeploy the previous `CARPRICE_IMAGE_TAG`. Migrations each have a tested downgrade (`docker compose run --rm migrate migrate -1`).
- **Back up:** `docker compose exec db pg_dump -U carprice_owner -Fc carprice > carprice.dump` and copy the `carprice-data` volume (raw files and artifacts; `docker run --rm -v learn_carprice-data:/d -v $PWD:/b alpine tar czf /b/data.tgz -C /d .`).
- **Restore:** `pg_restore -U carprice_owner -d carprice --clean carprice.dump`, untar the volume, then restart `api`.
- **Raw files are enough to rebuild everything else:** `migrate`, `ingest`, `specs`, `features` and `train` reproduce the derived tables, and the model's `data_version` says whether you got the same inputs.

## Tests

`pytest` runs 128 tests. With `CARPRICE_TEST_ADMIN_URL` set, every integration test runs against a real
PostgreSQL in a fresh database, connected as the least-privilege roles. Everything is seeded.

- **Unit:** the validation contract (every quarantine reason, format variants, plus property-based random rows), model-text parsing, conformal coverage, the paired bootstrap, the leakage audit, stability, applicability verdicts, and waterfall arithmetic.
- **Data:** each raw line loaded or quarantined with exactly the planted reason; uniqueness; referential integrity; one feature row per listing; distribution invariants; idempotent re-ingest; immutable raw files; a late file rebuilding only the partitions it touched.
- **Model:**
  - a training smoke test and an inference contract test;
  - a regression gate: median error under 13% on the seeded data, better than linear and the heuristic, interval coverage 74–86%;
  - per-band error that partitions the test set, fold stability, applicability that flags harder cars, prices that move in the right direction, a tampered artifact being refused, and a training/serving skew check.
- **Drift and retraining:** a planted market move is detected, retrained on and promoted; concurrent schedulers are serialised.
- **Failure injection:** a worker killed by `os._exit(137)` mid-ingest, mid-feature-build and before training persists. Recovery is exact, with no loss or duplication.
- **Database:** CHECK constraints reject out-of-scope data; least privilege per role; migrations down to base and back.
- **API:** every endpoint with no token, a wrong token or the wrong scheme. Success, field-level validation, malformed JSON, forged cursors, idempotent replay and conflict, refusal and widening, a database outage (503 with Retry-After), a missing artifact, and rollback.

`cd web && npm test` runs the component tests:
- loading, empty, error, partial and stale states;
- focus moving to the result;
- refusal and widening, server errors with retry, and comparables pagination;
- one request for the same car twice.

`npx playwright test` drives the primary journey through a real stack on a desktop and a phone viewport, and checks for
horizontal overflow at phone width.

## Limitations

- **One month of one market.** The real data is April–May 2021 Craigslist asking prices. The model knows nothing later. Every valuation says "prices as of May 2021", because applying them to today's market would be wrong. Drift handling is demonstrated on synthetic data, because a single month holds no real market move to detect.
- **Asking prices, not sale prices.** Listings are what sellers hoped for. Dealer listings (often priced at x,995) and private sales are mixed together and cannot be told apart.
- **Heavy-duty trucks have no reference specs.** The EPA does not rate F-250+/Ram 2500+, so 15% of listings get no engine or MPG data.
- **Model text is parsed, not resolved.** "ram1500", "4+4" and typos fall back to the first word. Trim comes from a fixed list of about 100 words, so a correct but unlisted trim is ignored.
- **The interval's coverage is measured on the evaluated model**, and the served model is the same configuration refitted on all the data, so its true coverage is probably a little higher than reported.
- **Applicability catches what is rare or far; it cannot catch what is wrong.** A plausible-looking car with a false mileage gets a confident estimate.
- **Comparables are asking prices of nearby listings, not adjusted.** They support the estimate; they are not a second estimate.
- **No user accounts.** Two bearer tokens; anyone with the read token can value cars and read reports.
- **State is never missing in the training data, but it is optional on the form.** Left missing, the model took an untrained branch (+85% on a 2015 Camry). A car without a state is now valued in each known state and given the median one, and the explanation says which. Giving the state is still better.
- **SHAP explains the model, not the market.** "Model: toyota camry +9%" means the model's learned level for that model, measured against its average car, not a causal claim.
