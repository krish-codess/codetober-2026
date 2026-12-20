# Decisions

What was chosen, what was rejected, and why. Newest understanding wins; superseded choices are marked.

## Data

**D1. The real source is the Craigslist used-vehicle export (Apr 4 – May 5 2021, 426,880 listings, CC BY 4.0), pinned by the MD5 Zenodo publishes.**
Rejected: Kaggle copies (need an account, so a stranger cannot reproduce the build); scraping live listings (terms of service, and no stable snapshot to reproduce results from). Consequence: one month of market. Temporal evaluation inside that month is possible, but long-horizon drift is only demonstrated on synthetic data (see Limitations in the README).

**D2. Reference data is the EPA fuel-economy file, versioned by SHA-256 rather than pinned.**
The EPA updates it in place and publishes no checksum. Every load is content-addressed. The current file's hash is part of each model's `data_version`, so a changed file shows up as a stale model rather than a silent difference. The EPA does not rate heavy-duty pickups (F-250 and up, Ram 2500 and up), so those never match a spec; `spec_matched` is itself a feature.

**D3. Scope is enforced by quarantine and by database constraints together: model years 1990+, asking price $500–$250,000.**
Prices under $500 are placeholders (7.7% of the file is exactly $0; "1", "123", "1234" recur). Pre-1990 cars are collectibles, priced on provenance rather than age and mileage. Rows outside scope are kept in `quarantine` with a reason, never dropped, and the same rules are `CHECK` constraints on `listing`, so no code path can load them.

**D4. Implausible feature values become NULL; implausible identities and targets are rejected.**
An odometer of 0, 1 or a keyboard fill (1,111,111) means "unknown", and the listing still has a price worth learning from. A missing make, model, year, price or posting date makes the row unusable. Unknown categorical values (a condition of "mint-ish") are rejected rather than guessed.

**D5. One car, one row: deduplicate by VIN, else by an exact-odometer fingerprint, and keep the first listing.**
360,863 valid listings are 210,750 cars: dealers repost the same car across regions and weeks. Without this, a car posted in April and again in May sits in both train and test, which inflates test accuracy. A fingerprint on a round odometer (100,000) identifies nothing, so those listings stay separate. Rejected: deduplicating on description text (not loaded) and on (make, model, year, price) (two identical cars at a dealer would collapse).

**D6. Raw files are content-addressed and read-only; ingestion streams from the zip.**
The 1.45 GB CSV is never unpacked to disk, and memory stays flat: clean rows stream into a staging table via COPY, and duplicates are found in SQL. One file is one transaction, so a killed ingest leaves nothing behind (tested with a real `os._exit`).

**D7. Features are built per posting-day partition, and rebuilt when that partition's input digest changes.**
The digest covers the listing ids and raw-file hashes for that day, the current spec file, and `FEATURE_VERSION`. A late file touching two days rebuilds two days. Rejected: computing features inside training (they could not be inspected, profiled or indexed for comparables). Rejected: a learned trim vocabulary (it would make features depend on the training split); the trim list is a fixed constant.

## Modelling

**D8. Target is log(price); errors are reported in dollars and as percentages.**
A $1,000 miss matters differently on a $3,000 car and on a $60,000 car. Log space makes SHAP values multiplicative effects, which a human can sanity-check ("−11% for age").

**D9. Split: temporal 60/20/20 by each car's first posting.**
A model prices cars listed after it was trained, so it is evaluated on cars listed after its training data. Validation tunes everything (linear alpha, interactions, XGBoost depth, early stopping) and calibrates the interval; test is touched once.

**D10. Three learners on identical rows: a median heuristic, a tuned ridge, and XGBoost.**
The ridge is given a fair chance. It has splines on age, mileage and miles-per-year; per-make depreciation and mileage slopes; missing-value indicators; one-hot encoding with rare levels pooled; and a grid over alpha and the slopes (0.1–10, widened after the first real run chose the grid's edge). The heuristic shows what "same model and year" alone achieves. XGBoost uses native categorical splits, so the model is a category and not 3,000 one-hot columns.

**D11. The served model is the chosen configuration refitted on all vehicles, newest weighted most (half-life 14 days). (Supersedes: serving the evaluated model.)**
The first design served exactly the model that was evaluated, which had been trained on the oldest 60% of cars. The drift test exposed it: after a market move, "retraining" served a model that had never seen the new prices. The refit keeps the measured configuration (same features, hyperparameters and tree count) and uses all the data. The recency weights exist because no feature tells the model when a listing was posted. The interval and every reported metric come from the evaluated model, so the refit is slightly better than reported, not worse.

**D12. Posting date is not a feature.**
It would let the model learn the calendar of one export, which does not exist for a new valuation. Market level is handled by recency weighting and by retraining on drift.

**D13. Intervals are split-conformal on log residuals, calibrated per predicted-price band, and *measured* on test.**
Cheap cars miss by more, in proportion, than expensive ones. A single global interval would over-cover expensive cars and under-cover cheap ones. Coverage per band is in `band_error.interval_coverage`.

**D14. Applicability is three checks fitted on the data the model saw: support, range and density.**
- Support: counts of the make, the model, the model year and each category level.
- Range: age, mileage and miles-per-year against the 0.1/99.9 percentiles and the min/max.
- Density: mean distance to the 10 nearest training cars in a standardised space. The model and make enter it as their median log price, and an unseen model sits at its make's level.

Verdicts are in-domain, widened (by a stated factor) or refused (no number). The check is validated by showing that the cars it flags have higher error on test.

**D15. SHAP via `shap.TreeExplainer` on the served XGBoost model, shown as a dollar waterfall, largest effect first.**
SHAP values are exact for trees, and they agree with XGBoost's own `pred_contribs` to the last bit (checked). In dollars the steps depend on order. Largest-first gives the biggest effects the cleanest figures, and the steps still add up to the estimate exactly.

**D16. Promotion gate: beat the tuned linear baseline (paired bootstrap, p ≥ 0.95), and do not regress by more than 5% against what the served model achieves now.**
"Now" is its latest drift-check error on cars it never saw, or the test error it was promoted with. (Supersedes: comparing on the candidate's test cars. After a market move that compared the old model against its old promise.) A model that fails the gate is kept as `rejected`, with its reasons.

**D17. Drift = the served model scored on cars first listed after its data ended.**
It counts as degraded when the median error exceeds 1.25× its test error, or when prices are biased by more than 5% in one direction. The bias rule catches a market move earlier than error alone. PSI on age, mileage and price is recorded alongside to show *what* moved.

## Service

**D18. Valuations are POSTed with a required `Idempotency-Key` and stored.**
A valuation is a record (the model version, the inputs, the answer), and a dropped connection must not create two. The UI derives the key from the car and the browser session, so a retry of the same car replays. The API role may INSERT valuations and UPDATE only `model_version.status` (rollback); everything else is read-only.

**D19. A refusal is a 201 with `estimate: null` and reasons, not a 4xx.**
The request was valid. The answer is "this model should not price that car", and the user needs the reasons.

**D20. Prices are "as of" the end of the model's data.**
The API never pretends to know 2026 prices from 2021 listings. `market_as_of` is in every response and on the page.

**D21. Rollback is `POST /v1/models/{id}/retire` (admin token) or `carprice retire`.**
The served model is the latest `complete` one, so retiring it serves the previous one. Old artifacts are kept, and each is loaded only if its SHA-256 matches the database (an artifact is a pickle).

## Things deliberately not built

- **Authentication beyond two bearer tokens.** There is no notion of users or tenants. A read token values cars; an admin token can roll back.
- **Learned text features from the listing description.** They often contain the price ("$12,500 firm"), which is a leak.
- **Per-region models or a region embedding.** State plus coordinates carry location; 404 Craigslist regions would mostly memorise.
- **A feature store or an orchestration engine (Airflow, Dagster).** The graph is linear: ingest → features (by partition) → train → drift. It runs as idempotent CLI stages, chained by `seed` and by the scheduler's tick, with a PostgreSQL advisory lock so only one tick runs at a time. An orchestrator becomes worth it once there are several sources on different schedules.
- **Horizontal scaling of the API.** See the README's scalability section for where it breaks first.

## Stack

All as specified: Python, scikit-learn, XGBoost, SHAP, FastAPI, React, PostgreSQL, Docker. Additions: Alembic for migrations, psycopg 3 with a connection pool, prometheus-client for metrics, Vite and Vitest for the UI, Playwright for the end-to-end journey.
