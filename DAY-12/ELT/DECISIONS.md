# Decisions

What was chosen, what was rejected, and why. Numbered so code comments can point here.

## D1. The real source is an archived third-party price list, not the restaurants' own sites

**Chosen.** Wayback Machine captures of `fastfoodmenuprices.com/<chain>-prices/` for 23 national
chains, 2013 to 2026, first capture of each quarter.

**Why.** Restaurant sites are redesigned every couple of years and each needs its own parser;
ten years of one chain's own menu pages would be ten parsers. This site published the same kind
of table for many chains for thirteen years, so one parser (with three layouts, see
`docs/DATA_PROFILE.md`) covers 23 restaurants. It is the same burrito, priced over ten years.

**Cost, stated plainly.** It is someone else's transcription of menu prices, it is national
(no city), it lags the real menus, and before 2023 it has no descriptions. The README's
limitations section repeats this.

**Rejected.** Delivery platform listings (terms of service forbid scraping, and nothing is
archived at useful depth). NYPL's "What's on the menu?" (historical menus, but not the same
restaurant over time).

## D2. A generator covers what the real source cannot, and both feed the same loader

The real data has no cities and almost no descriptions, so it cannot exercise the city
comparison or description-based shrinkflation detection. `mim generate` writes synthetic city
restaurants in exactly the landing format the collector writes, with the defects found in the
real captures planted on purpose and every planted event written to a truth log.

The truth log is the point: rename matching and shrinkflation detection are scored
(`docs/measurements/matching.md`) instead of being asserted to work.

**What it is not.** Evidence about real cities. The generator's price drift is seeded from
national inflation, so its agreement with city CPI demonstrates the index machinery only. The
report says so on the page.

## D3. Raw is append-only, content-addressed, and enforced in the database

A landed file is identified by the sha256 of its bytes. Loading it is one transaction that also
writes its `raw.landing_file` row, with a CHECK that every line is accounted for (loaded,
quarantined, or an explicit CPI blank). UPDATE and DELETE on raw tables are refused by a
trigger, for every role including the owner.

**Why.** Idempotency, retry safety and reproducibility all follow from one rule, and the rule
lives where application bugs cannot break it. **Rejected:** upserting raw rows by natural key,
which cannot tell a redelivery from a correction and destroys the earlier vintage.

## D4. dbt snapshots, replayed month by month through a cursor table

`dbt snapshot` records "the source changed since I last looked", stamped with the time it
looked. Ten years of archived captures loaded today would become one version per item, dated
today.

**Chosen.** The snapshot's source is a view of "the menus as of the month in
`ops.snapshot_cursor`". `mim snapshot` advances the cursor one month at a time and runs
`dbt snapshot` after each move. With `strategy='check'` and `updated_at='captured_at'`, each
version gets the capture's timestamp as its effective time and the next change's capture as its
expiry.

**Why a table and not a dbt var.** Changing `--vars` forces dbt to re-parse the project on every
invocation; a row in a table does not. Measured: about 3 to 5 s per replayed month, almost all
of it dbt start-up (`docs/measurements/performance.md`).

**Rejected.** Building the Type 2 table with window functions in a plain model: simpler and
faster, but the brief is dbt snapshots, and a snapshot is also what keeps working when the
pipeline runs monthly on live data. Overriding `snapshot_get_time()` to fake the clock: works,
but depends on dbt internals.

## D5. Retirement is a tracked value, not a hard delete

An item missing from a capture is emitted as a row with `is_listed = false` that repeats its
last known attributes. Retiring is then an ordinary change the check strategy records, with the
capture's timestamp. **Rejected:** `hard_deletes='invalidate'`, which stamps the expiry with the
wall clock of the run, wrong by years in a replay.

Only items of the restaurant's *previous* capture can have just gone missing, so only those are
emitted; a key absent from the source is left untouched by the snapshot and stays unlisted.
This took the replay from a growing sort of the whole history to index lookups.

## D6. Item identity: normalise first, then match renames with trigrams

Two layers. (1) The key of an item is its normalised name plus size, so capitals, spacing,
punctuation and trademark signs never create a new item. (2) A real rename is a key that
disappears while another appears in the same restaurant and capture; pairs are scored on name
similarity, description similarity and price closeness (`pg_trgm`), and accepted when each is
the other's best candidate and the score clears a threshold. Renames chain (A to B to C keeps
A's id) through a recursive CTE.

The threshold (0.55) comes from the sweep in `docs/measurements/matching.md`, not from taste.
Rejected candidates stay in `int_item_key_links` with their scores.

**Rejected.** Embeddings (a model dependency for strings like "Steak Burrito"), and optimal
assignment (Hungarian): mutual-best matching is a few lines of SQL and the measured precision is
already near 1. The misses are documented in the model and in the limitations.

## D7. Late data: raw accepts it any time; history is rebuilt, not patched

A Type 2 history cannot have a version inserted in the middle without rewriting every later
row's meaning. So: a capture that arrives after its month was applied is loaded into raw as
usual, flagged (`int_captures.is_late`, a dbt warning, a failing health check, a column on the
report's quality page), and absorbed by `mim snapshot --rebuild`, which replays the whole
history from raw. Raw being immutable is what makes that safe.

Incremental models state their own strategy: `int_capture_items` recomputes every restaurant
that has a newly loaded line (a late capture changes its neighbours' verdicts);
`int_item_month_prices` re-derives a trailing window and is fully refreshed after a rebuild.

## D8. Marts are published by a schema swap, and only by a build that passed

dbt builds a mart and then tests it, so a failing test leaves a bad table in place. Marts are
therefore built in `marts_build`, and `mim publish` renames it to `marts` in one transaction,
keeping the old one as `marts_previous` for `mim publish --rollback`. Publish refuses unless the
most recent build succeeded completely and has not been published yet.

The report reads `marts` as `mim_reporter`, which can read nothing else.

## D9. A capture with under half the previous capture's items is a failed page

Taken at face value, a truncated capture retires most of a menu and the next capture adds it
all back. The rule sets such a capture aside (`capture_status = 'partial'`). A menu that really
did halve is accepted one capture later, because the comparison is always with the immediately
preceding capture. The threshold is a dbt var.

## D10. Index: chained matched-model Jevons, two-stage, with a per-unit twin

Geometric mean of price relatives of items present in both of two adjacent months, within a
restaurant and then across restaurants, chained. This is the elementary-aggregate formula
statistical agencies use where there are no expenditure weights, and it is what "consistent
basket" means when menus keep changing: an item enters a month's comparison only if it was
priced in both months, and identity across renames keeps renamed items in.

The per-unit index is the same computation on price divided by stated portion; the gap between
the two is shrinkflation in index points. Rebasing is documented in `docs/INDEX_METHOD.md`.

**Rejected.** A fixed basket of items that survive the whole decade: simple to explain, but
survivors are not representative and the basket shrinks every year.

## D11. Portions are parsed with one regular expression, in SQL

First `<number> <unit>` in size, then name, then description, converted to ounces, pieces,
inches or kcal. It lives in `int_item_versions` so the lineage shows where portions come from,
and it has a dbt unit test with the awkward cases. Known ceiling: first quantity only (marked
`ponytail:` in the model). Calorie counts are accepted as a portion proxy for the chain data,
labelled as weaker evidence everywhere they surface.

## D12. No HTTP API, no authentication

The brief's API section is generic. This system's interface is the mart schema: read by a
static site, with no users, tenants or mutating requests. The contract is therefore the dbt
model contract (column names, types, keys, enforced at build), the generated reference is
`dbt docs` plus `docs/DATA_DICTIONARY.md`, and access control is three database roles.
"Pagination" and "retry-safe mutations" are answered by tables with stable keys and by
idempotent stages. Building a REST service in front of a static report would be a second
system to secure and operate for no reader.

## D13. Evidence 40 (open source), pinned

`evidence-dev/template` now points at a hosted CLI. The open-source packages still build a
static site from SQL and markdown, which is what the deployment target asks for, so they are
pinned exactly (`@evidence-dev/evidence` 40.1.8) together with the TypeScript version they
require. There are no hand-written components; the "component tests" in the brief are replaced
by an end-to-end test of the built site at desktop and phone widths, which is where the
interactive behaviour actually lives.

## D14. One driver, existing dependencies

`psycopg2` (already required by dbt-postgres) for loading and migrations; `requests` and
urllib3's `Retry` (already installed) for backoff with a cap; Alembic and SQLAlchemy (already
required by Dagster) for migrations; `click` (already required by dbt) for the CLI; stdlib
`html.parser` for the tables. Nothing was added for a job an installed package already does.

## D15. Deployment: CI builds everything; publishing to Pages is manual or scheduled

CI runs the full pipeline against a throwaway PostgreSQL on every push and uploads the site as
an artifact. The `refresh` job runs the Dagster job for the previous month against a managed
PostgreSQL and deploys to GitHub Pages, on a monthly schedule or by hand. It is inert until the
four `MIM_*_URL` secrets exist, and it is manual by default because this repository's Pages
site is shared with another project (deploying replaces it).

## D16. A minimum basket, and what the real chain data turned out to say

Running the full archive (15 chains, 2013 to 2026) through the index failed the build twice.

- September 2026 had one chain captured and one item matched to August: a Sonic combo at $5.99
  then $12.29, which moved the national index by 105%. A cell-month with fewer than
  `min_basket_items` (5) matched items now publishes no value; the chain resumes at the next
  month that has a basket. Five is a floor against single-item accidents, not a claim of
  statistical adequacy; `item_count` and `restaurant_count` are published on every row.
- The aggregator does not reprice continuously. Its pages sit unchanged for years and then
  catch up in one capture (Taco Bell +66% in 2023-09 after seven flat years). That is what the
  source says and the index reports it as observed; it is not smoothed. The sanity test on
  `monthly_pct_change` (within 25%) therefore applies to cells of five or more restaurants,
  where one chain's catch-up cannot dominate.

The consequence is stated in the README: the national chain series understates and delays
inflation relative to CPI, and it measures the aggregator's update habits as much as prices.

## Deliberately not built

- A REST API and auth (D12).
- Expenditure weights. There is no public data on what people order at each restaurant.
- Imputation for items that vanish for one capture. They simply drop out of that month's basket.
- Parsing of each chain's own website (D1).
- Postgres table partitioning of raw. At a few million rows the primary key is enough; the 10x
  note in the README says where that stops being true.
- An optimal-assignment matcher (D6) and a multi-quantity portion parser (D11).
