# Operations

Deploy, run, roll back, back up. Commands assume the repository's `ELT/` directory and a `.env`
copied from `.env.example`.

## What is deployed

| piece | where | how it gets there |
|---|---|---|
| warehouse | a managed PostgreSQL 15+ (Neon, Supabase, RDS, Cloud SQL) | `mim db migrate` |
| transformations | dbt Core, run by Dagster inside the CI job `refresh` | monthly schedule or manual run |
| report + dbt docs | static files on GitHub Pages | built by the same job from the published marts |

There is no long-running service to keep alive. The warehouse is the only state.

## First deployment

1. **Create the database** on the provider. Note the owner's connection string.
2. **Set four repository secrets** (Settings, Secrets and variables, Actions). The user names
   of the last three are fixed; choose their passwords.

   | secret | value |
   |---|---|
   | `MIM_ADMIN_URL` | `postgresql://<owner>:<password>@<host>/<db>?sslmode=require` |
   | `MIM_LOADER_URL` | `postgresql://mim_loader:<password>@<host>/<db>?sslmode=require` |
   | `MIM_TRANSFORMER_URL` | `postgresql://mim_transformer:<password>@<host>/<db>?sslmode=require` |
   | `MIM_REPORTER_URL` | `postgresql://mim_reporter:<password>@<host>/<db>?sslmode=require` |

3. **Enable Pages** with source "GitHub Actions" (Settings, Pages).
4. **Backfill history once**, from a machine with the same four variables in `.env`:

   ```bash
   mim db migrate && mim db set-passwords   # schema, roles, role passwords from the URLs
   mim collect cpi                          # FRED
   mim collect wayback                      # optional: newer captures than the committed ones
   mim load                                 # everything under MIM_DATA_DIR/landing
   mim run                                  # snapshot replay, dbt build + tests, publish
   mim health
   ```

5. **Run the workflow** `elt` by hand with "deploy" ticked. It materialises last month's
   partition in Dagster (a no-op right after a backfill), builds the report as `mim_reporter`,
   deploys it and fetches the public URL to confirm it answers.

From then on the schedule (06:00 UTC on the 16th) does step 5 every month.

> This repository's Pages site is shared with another project in the monorepo. Deploying
> replaces it; that is why deploy is opt-in on manual runs.

## What a run does, and how it fails

| stage | command | on failure |
|---|---|---|
| collect | `mim collect wayback`, `mim collect cpi` | each request retried 4 times with exponential backoff (2 s doubling, 60 s cap, `Retry-After` honoured). A capture that still fails is skipped and counted. Five consecutive failures stop the run with "the archive is unavailable". Everything fetched is kept; re-run later. |
| load | `mim load [--month YYYY-MM]` | one transaction per file. An unreadable file is reported and left unregistered; the other files load; the stage exits non-zero. |
| snapshot | `mim snapshot` | a month is recorded only after its `dbt snapshot` succeeded. Re-running resumes at the first unrecorded month. |
| build | `mim build` | source freshness first (fails after 45 days without a load), then models and tests in dependency order. Any failed test fails the stage and skips everything downstream. `marts` is untouched. |
| publish | `mim publish` | refuses unless the last build fully passed and is unpublished. The swap is one transaction. |

`mim run` is snapshot, build, publish. Every stage writes a row to `ops.stage_run` (status,
rows, seconds) and JSON log lines carrying the same `run_id`.

`mim health` exits non-zero if the schema is behind the code, the loader cannot write, the
landing directory is not writable, raw is older than 45 days, the reporter cannot read
published marts, or late captures are waiting for a rebuild.

## Rollback

**Published data** (a bad build got published):

```bash
mim publish --rollback    # marts_previous becomes marts again, in one transaction
mim report sources && mim report build   # or re-run the workflow: rebuild the site from it
```

One level of history is kept. The marts rolled away from stay in `marts_build` for inspection
until the next build. Rehearsed in `tests/integration/test_pipeline.py::test_publish_can_be_rolled_back_once`.

**The site** (a bad report build): re-run the last good `elt` workflow run with deploy ticked;
Pages serves whatever artifact was deployed last.

**The schema**: every migration has a downgrade.

```bash
mim db downgrade 0002     # back one step
mim db downgrade base     # removes everything this project created in the database
```

Downgrading past `0002` drops what dbt built (it is all derived) but downgrading past `0001`
drops raw. Take a backup first. `test_migrations_roll_back_to_nothing_and_forward_again` runs
base, then head, on every CI run.

**The Type 2 history** (late data, or a changed matching rule):

```bash
mim snapshot --rebuild && mim build --full-refresh && mim publish
```

replays the whole history from raw. Raw is append-only, so this is always possible.

## Backup and restore

Only two things are not reproducible from elsewhere: `raw.*` (what was loaded) and the landed
files. Everything else is derived.

```bash
# backup: the raw schema, compressed, as the database owner
pg_dump "$MIM_ADMIN_URL" --schema=raw --format=custom --file=mim-raw.dump
tar czf landing.tgz -C "$MIM_DATA_DIR" landing

# restore into an empty database
mim db migrate && mim db set-passwords
pg_restore --dbname="$MIM_ADMIN_URL" --data-only --disable-triggers mim-raw.dump
mim snapshot --rebuild && mim build --full-refresh && mim publish
```

`--disable-triggers` lets a data-only restore load the four raw tables without minding
foreign-key order; it needs the owner role. `ops.*` is not backed up: it is bookkeeping that the
rebuild recreates (the run history in `ops.stage_run` starts again). The dump, the migration of an empty database and the
restore were rehearsed against the development database and the restored tables compared with
the source by row count and checksum; the transcript is in
`docs/measurements/restore_rehearsal.txt`. The rebuild that follows is the ordinary
`mim snapshot --rebuild` path, which the same data went through (about 20 minutes). Managed providers' point-in-time recovery covers the
same ground and is the better first resort.

If the database is lost and there is no dump, `mim load` rebuilds raw from the landed files
(the real captures are committed under `data/landing/`), at the cost of the original
`loaded_at` times.

## Routine checks

```sql
-- what ran, and how long it took
select stage, partition_key, status, rows, seconds, finished_at
from ops.stage_run order by id desc limit 20;

-- why lines were rejected
select reason, count(*) from raw.quarantine group by 1 order by 2 desc;

-- captures the history has not absorbed
select * from intermediate.int_captures where is_late and capture_status <> 'partial';
```
