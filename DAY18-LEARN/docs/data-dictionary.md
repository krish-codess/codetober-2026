# Data dictionary

Every table in the `carprice` database, from `migrations/versions/0001`–`0005`. "Null" says whether a column may be
NULL, and why. Money is US dollars (whole dollars unless stated); distances are miles; times are `timestamptz` in UTC.

## Inputs

### `source`
One market the system loads and serves.

| Column | Type | Null | Meaning |
|---|---|---|---|
| id | integer | no | Identity. |
| name | text | no | `craigslist` or `synthetic` (unique, `^[a-z0-9_]{1,40}$`). The API serves the source named by `CARPRICE_SOURCE`. |
| kind | text | no | `real` or `synthetic`. |
| created_at | timestamptz | no | First ingest. |

### `raw_file`
Every raw listings file ever ingested. The bytes are kept read-only at `$CARPRICE_DATA_DIR/raw/<sha256>.<ext>`.

| Column | Type | Null | Meaning |
|---|---|---|---|
| sha256 | text | no | Content hash; primary key. Ingesting the same bytes again is a no-op. |
| source_id | integer → source | no | |
| filename | text | no | Name it arrived with (informational). |
| bytes | bigint | no | Size of the file as received (the zip, for the real export). |
| rows_total / rows_loaded / rows_quarantined | integer | no | Data lines in the file. `CHECK rows_total = rows_loaded + rows_quarantined`: nothing is dropped silently. |
| ingested_at | timestamptz | no | |

### `listing`
One validated listing as posted. The scope rules are constraints here, not only in code.

| Column | Type | Null | Meaning |
|---|---|---|---|
| source_id, listing_id | integer, text | no | Primary key. `listing_id` is the source's id (`^[A-Za-z0-9_-]{1,40}$`). |
| raw_sha, line_no | text → raw_file, integer | no | Exactly where this row came from (unique together). |
| posted_at | timestamptz | no | When the listing was posted; drives the temporal split. |
| posted_day | date | no | Generated: `posted_at` in UTC as a date. The feature partition key. |
| price | integer | no | Asking price, $500–$250,000 (CHECK). The target. An asking price, not a sale price. |
| year | smallint | no | Model year, 1990 to posting year + 1 (CHECK). |
| make | text | no | Normalised make (`chevy` → `chevrolet`), one of `ingest.MAKES`. |
| model | text | no | Seller's model text, lower-cased and whitespace-collapsed, ≤120 chars. Parsed into `model_base` and `trim` by the feature build. |
| condition | text | yes | `salvage`, `fair`, `good`, `excellent`, `like new`, `new`. Null = not given (41% of the real file). |
| cylinders | smallint | yes | 2–16. Null = not given or "other". |
| fuel | text | yes | `gas`, `diesel`, `hybrid`, `electric`, `other`. |
| odometer | integer | yes | Miles, 2–999,999. Null = not given or a placeholder (see next). |
| odometer_suspect | boolean | no | True when the seller typed 0, 1 or ≥1,000,000; the reading was discarded (CHECK: a suspect row has no odometer). |
| title_status | text | yes | `clean`, `rebuilt`, `salvage`, `lien`, `missing`, `parts only`. |
| transmission | text | yes | `automatic`, `manual`, `other`. |
| vin | text | yes | 17 characters, no I/O/Q (CHECK). Null when absent or malformed (38% absent in the real file). |
| drive | text | yes | `fwd`, `rwd`, `4wd`. |
| size | text | yes | `sub-compact`, `compact`, `mid-size`, `full-size` (72% not given). |
| body_type | text | yes | `sedan`, `suv`, `pickup`, `truck`, `coupe`, `hatchback`, `wagon`, `van`, `convertible`, `mini-van`, `offroad`, `bus`, `other`. |
| paint_color | text | yes | |
| state | text | yes | Two-letter state, lower case. |
| region | text | yes | Craigslist region name. Not a model feature (decision D-not-built). |
| lat, lon | double precision | yes | Degrees; nulled when outside the US box (the file has 0,0 and swapped values). |
| vehicle_key | text | no | One physical car: `vin:<VIN>`, else `fp:<hash of make/model/year/exact odometer>`, else `listing:<id>`. Reposts share it; training keeps the first listing per key. |

Index `listing_by_day (source_id, posted_day)`: partition rebuilds and temporal loads.

### `quarantine`
Every raw line that was not loaded, with the reason. Unique on `(raw_sha, line_no)`.

| Column | Type | Null | Meaning |
|---|---|---|---|
| raw_sha, line_no | text → raw_file, integer | no | The line. |
| listing_id | text | yes | The id, when the row had one. |
| reason | text | no | One of `price_placeholder`, `price_out_of_scope`, `invalid_price`, `missing_price`, `missing_year`, `year_out_of_scope`, `invalid_year`, `missing_make`, `invalid_manufacturer`, `missing_model`, `missing_posting_date`, `invalid_posting_date`, `invalid_odometer`, `invalid_cylinders`, `invalid_<categorical>`, `malformed_row`, `missing_id`, `invalid_id`, `duplicate_row`, `conflicting_duplicate`, `listing_already_loaded`. |
| raw | jsonb | no | The row as read, minus the description, URL and image columns (the raw file keeps those). |

### `spec_file`, `vehicle_spec`
Reference data: the EPA fuel-economy file, aggregated over engine and transmission variants.

| Column | Type | Null | Meaning |
|---|---|---|---|
| spec_file.sha256 | text | no | Content hash of the file loaded. |
| spec_file.is_current | boolean | no | The file features are built with (at most one; unique partial index). |
| vehicle_spec.make, base_model, year | text, text, smallint | no | Key (with `spec_sha`). `base_model` is the EPA base name normalised the same way as listing text (`F-150 Pickup 2WD` → `f150`). |
| variants | integer | no | EPA rows aggregated. |
| cylinders, displacement_l | real | yes | Medians across variants; displacement in litres. |
| combined_mpg | real | yes | Median EPA combined MPG (MPGe for electric). |
| vehicle_class | text | yes | Most common EPA class, drive suffix removed (`Standard Pickup Trucks`). |
| powertrain | text | no | `combustion`, `hybrid`, `plug-in hybrid`, `electric`, `other`. |

## Derived

### `listing_features`
One row per listing, built one posting day at a time (decision D7). The PK and FK are on `(source_id, listing_id)`, with `ON DELETE CASCADE`.

| Column | Type | Null | Meaning |
|---|---|---|---|
| posted_day | date | no | Partition. |
| model_base | text | no | The model as parsed: the longest EPA base name that starts the text, plus a load rating (`silverado 1500`); else the first word. |
| trim | text | yes | First trim word from a fixed list (`xle`, `lariat`, `limited`, …). Null = none recognised. |
| age_years | real | no | Posting date (fractional year) − model year + 0.25 (a model year goes on sale the autumn before). ≥ −1. |
| miles_per_year | real | yes | odometer / max(age, 0.5). Null when the odometer is unknown. |
| condition_rank | smallint | yes | 0 salvage … 5 new. |
| cylinders | real | yes | The listing's own, else the EPA median for the make/model/year. |
| spec_matched | boolean | no | Whether a reference spec was found (±2 model years). |
| spec_displacement_l, spec_combined_mpg, spec_class, powertrain | | yes | From `vehicle_spec`; null when unmatched. |

Index `listing_features_comparables (source_id, model_base)`: the comparables lookup (EXPLAIN in `docs/evidence/explain/`).

### `partition_build`
| Column | Type | Null | Meaning |
|---|---|---|---|
| source_id, posted_day | | no | Primary key. |
| input_digest | text | no | SHA-256 of (that day's listing ids and raw-file hashes, the current spec file, `FEATURE_VERSION`). Equal digest ⇒ the partition is not rebuilt. |
| rows | integer | no | Listings in the partition when built. |

## Models

### `model_version`
One training run. The served model for a source is the latest `complete` one by `finished_at`.

| Column | Type | Null | Meaning |
|---|---|---|---|
| id | uuid | no | Also the artifact's file name. |
| status | text | no | `running`, `complete` (served or servable), `rejected` (failed the gate; kept), `failed` (error or abandoned), `retired` (rolled back). |
| trigger | text | no | `manual`, `seed`, `schedule`, `drift`. |
| data_version | text | no | Hash of every raw file of the source, the current spec file and `FEATURE_VERSION`. When it differs from now, the model is stale. |
| code_version | text | no | Git commit (or `CARPRICE_CODE_VERSION`). |
| params | jsonb | no | Grids, fixed hyperparameters, seed, features, recency half-life. |
| split | jsonb | yes | n / from / to per split, and how many listings collapsed into vehicles. |
| audit | jsonb | yes | Leakage audit: split spans, vehicles shared between splits (must be 0), proxy checks, problems. |
| metrics | jsonb | yes | Test errors per learner, paired-bootstrap comparisons, interval coverage, chosen hyperparameters, every experiment's validation score, fold stability, backtest. |
| domain | jsonb | yes | Applicability on test: error and coverage per verdict, reason counts, thresholds. |
| gate | jsonb | yes | Promotion decision and reasons. |
| artifact_file, artifact_sha256 | text | yes | The joblib file under `$CARPRICE_DATA_DIR/artifacts/`, loaded only if its hash matches. Required for `complete` and `rejected`. |
| timings | jsonb | yes | Seconds per stage. |
| error | text | yes | Required for `failed` and `rejected`. |

### `band_error`
Test error per learner, for `overall`, `price_band` (by actual price) and `age_band`. Within each learner and dimension, the bands partition the test set.

| Column | Meaning |
|---|---|
| n | Cars in the band. |
| mae, mae_ci_low, mae_ci_high | Mean absolute error, dollars, with a bootstrap 95% interval (CHECK low ≤ mae ≤ high). |
| mape, median_ape | Mean and median absolute percentage error (fractions: 0.12 = 12%). |
| interval_coverage | Share of test cars whose price fell inside the (applicability-widened) 80% range; XGBoost only. |

### `feature_importance`
Mean |SHAP| (log-price units) per feature in each rolling-origin fold, with its rank within the fold.

### `drift_check`
| Column | Meaning |
|---|---|
| model_id | The model checked (the one served at the time). |
| window_start, window_end | Posting dates of the cars first listed after the model's data ended. |
| n | Those cars. Below 200 the check records `insufficient_data` and does not judge. |
| median_ape, reference_median_ape | Error on the window vs the model's own test error. |
| bias | Median log(predicted/actual): negative = the market moved above the model. |
| psi | Population stability index of model year, odometer and price, window vs before. |
| degraded | `median_ape > 1.25 × reference` or `|bias| > 0.05`. |
| action | `none`, `retrain`, `retrained`, `insufficient_data`. |

### `valuation`
Every valuation the API made, exactly as returned. `idempotency_key` is unique; `request_hash` detects a key reused for a different car.
