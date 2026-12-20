"""Listings, quarantine, reference specs, per-partition features, model versions, evaluation, drift, valuations.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE source (
            id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            name text NOT NULL UNIQUE CHECK (name ~ '^[a-z0-9_]{1,40}$'),
            kind text NOT NULL CHECK (kind IN ('real', 'synthetic')),
            created_at timestamptz NOT NULL DEFAULT now()
        );

        CREATE TABLE raw_file (
            sha256 text PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            source_id integer NOT NULL REFERENCES source,
            filename text NOT NULL,
            bytes bigint NOT NULL CHECK (bytes >= 0),
            rows_total integer NOT NULL CHECK (rows_total >= 0),
            rows_loaded integer NOT NULL CHECK (rows_loaded >= 0),
            rows_quarantined integer NOT NULL CHECK (rows_quarantined >= 0),
            ingested_at timestamptz NOT NULL DEFAULT now(),
            -- every raw line is either loaded or quarantined, never silently dropped
            CHECK (rows_total = rows_loaded + rows_quarantined)
        );

        -- One row per listing as posted. Scope rules live here too, not only in the code that loads it.
        CREATE TABLE listing (
            source_id integer NOT NULL REFERENCES source,
            listing_id text NOT NULL CHECK (listing_id ~ '^[A-Za-z0-9_-]{1,40}$'),
            raw_sha text NOT NULL REFERENCES raw_file,
            line_no integer NOT NULL CHECK (line_no >= 2),
            posted_at timestamptz NOT NULL,
            posted_day date NOT NULL GENERATED ALWAYS AS ((posted_at AT TIME ZONE 'UTC')::date) STORED,
            price integer NOT NULL CHECK (price BETWEEN 500 AND 250000),
            year smallint NOT NULL CHECK (year BETWEEN 1990 AND 2100),
            make text NOT NULL,
            model text NOT NULL CHECK (length(model) BETWEEN 1 AND 120),
            condition text CHECK (condition IN ('salvage', 'fair', 'good', 'excellent', 'like new', 'new')),
            cylinders smallint CHECK (cylinders BETWEEN 2 AND 16),
            fuel text CHECK (fuel IN ('gas', 'diesel', 'hybrid', 'electric', 'other')),
            odometer integer CHECK (odometer BETWEEN 2 AND 999999),
            odometer_suspect boolean NOT NULL,
            title_status text CHECK (title_status IN ('clean', 'rebuilt', 'salvage', 'lien', 'missing', 'parts only')),
            transmission text CHECK (transmission IN ('automatic', 'manual', 'other')),
            vin text CHECK (vin ~ '^[A-HJ-NPR-Z0-9]{17}$'),
            drive text CHECK (drive IN ('fwd', 'rwd', '4wd')),
            size text CHECK (size IN ('sub-compact', 'compact', 'mid-size', 'full-size')),
            body_type text,
            paint_color text,
            state text CHECK (state ~ '^[a-z]{2}$'),
            region text,
            lat double precision CHECK (lat BETWEEN -90 AND 90),
            lon double precision CHECK (lon BETWEEN -180 AND 180),
            vehicle_key text NOT NULL,
            PRIMARY KEY (source_id, listing_id),
            UNIQUE (raw_sha, line_no),
            CHECK (year <= extract(year FROM posted_at AT TIME ZONE 'UTC') + 1),
            CHECK (odometer IS NULL OR NOT odometer_suspect)
        );
        -- serves partition rebuilds (one posting day at a time) and every temporal load ordered by posting time
        CREATE INDEX listing_by_day ON listing (source_id, posted_day);

        CREATE TABLE quarantine (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            raw_sha text NOT NULL REFERENCES raw_file,
            line_no integer NOT NULL CHECK (line_no >= 2),
            listing_id text,
            reason text NOT NULL,
            raw jsonb NOT NULL,
            UNIQUE (raw_sha, line_no)
        );

        -- Vehicle specification reference data (EPA), aggregated over engine/transmission variants.
        CREATE TABLE spec_file (
            sha256 text PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            filename text NOT NULL,
            rows_total integer NOT NULL CHECK (rows_total >= 0),
            rows_loaded integer NOT NULL CHECK (rows_loaded >= 0),
            loaded_at timestamptz NOT NULL DEFAULT now(),
            is_current boolean NOT NULL DEFAULT false
        );
        CREATE UNIQUE INDEX spec_file_one_current ON spec_file (is_current) WHERE is_current;

        CREATE TABLE vehicle_spec (
            spec_sha text NOT NULL REFERENCES spec_file ON DELETE CASCADE,
            make text NOT NULL,
            base_model text NOT NULL,
            year smallint NOT NULL CHECK (year BETWEEN 1984 AND 2100),
            variants integer NOT NULL CHECK (variants > 0),
            cylinders real CHECK (cylinders BETWEEN 0 AND 16),
            displacement_l real CHECK (displacement_l BETWEEN 0 AND 10),
            combined_mpg real CHECK (combined_mpg > 0),
            vehicle_class text,
            powertrain text NOT NULL CHECK (powertrain IN ('combustion', 'hybrid', 'plug-in hybrid', 'electric', 'other')),
            PRIMARY KEY (spec_sha, make, base_model, year)
        );

        -- Derived per listing, rebuilt one posting day at a time when that day's inputs change.
        CREATE TABLE listing_features (
            source_id integer NOT NULL,
            listing_id text NOT NULL,
            posted_day date NOT NULL,
            model_base text NOT NULL,
            trim text,
            age_years real NOT NULL CHECK (age_years >= -1.5),
            miles_per_year real CHECK (miles_per_year >= 0),
            condition_rank smallint CHECK (condition_rank BETWEEN 0 AND 5),
            cylinders real,
            spec_matched boolean NOT NULL,
            spec_displacement_l real,
            spec_combined_mpg real,
            spec_class text,
            powertrain text,
            PRIMARY KEY (source_id, listing_id),
            FOREIGN KEY (source_id, listing_id) REFERENCES listing ON DELETE CASCADE
        );
        -- serves comparable-listing lookups: same make and model, nearby years
        CREATE INDEX listing_features_comparables ON listing_features (source_id, model_base, posted_day);

        CREATE TABLE partition_build (
            source_id integer NOT NULL REFERENCES source,
            posted_day date NOT NULL,
            input_digest text NOT NULL,
            rows integer NOT NULL CHECK (rows >= 0),
            built_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (source_id, posted_day)
        );

        CREATE TABLE model_version (
            id uuid PRIMARY KEY,
            source_id integer NOT NULL REFERENCES source,
            status text NOT NULL CHECK (status IN ('running', 'complete', 'failed', 'retired')),
            trigger text NOT NULL CHECK (trigger IN ('manual', 'schedule', 'drift', 'seed')),
            data_version text NOT NULL,
            code_version text NOT NULL,
            params jsonb NOT NULL,
            split jsonb,
            audit jsonb,
            metrics jsonb,
            domain jsonb,
            timings jsonb,
            artifact_file text,
            artifact_sha256 text CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
            gate jsonb,
            error text,
            started_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            CHECK (status = 'running' OR finished_at IS NOT NULL),
            CHECK (status <> 'complete' OR (artifact_sha256 IS NOT NULL AND metrics IS NOT NULL)),
            CHECK (status <> 'failed' OR error IS NOT NULL)
        );
        -- serves "the model being served for this source", the lookup behind every valuation
        CREATE INDEX model_version_serving ON model_version (source_id, finished_at DESC) WHERE status = 'complete';

        CREATE TABLE band_error (
            model_id uuid NOT NULL REFERENCES model_version ON DELETE CASCADE,
            learner text NOT NULL,
            dimension text NOT NULL CHECK (dimension IN ('overall', 'price_band', 'age_band')),
            band text NOT NULL,
            band_order smallint NOT NULL,
            n integer NOT NULL CHECK (n >= 0),
            mae double precision NOT NULL CHECK (mae >= 0),
            mae_ci_low double precision NOT NULL,
            mae_ci_high double precision NOT NULL,
            mape double precision NOT NULL CHECK (mape >= 0),
            median_ape double precision NOT NULL CHECK (median_ape >= 0),
            interval_coverage double precision CHECK (interval_coverage BETWEEN 0 AND 1),
            PRIMARY KEY (model_id, learner, dimension, band),
            CHECK (mae_ci_low <= mae AND mae <= mae_ci_high)
        );

        CREATE TABLE feature_importance (
            model_id uuid NOT NULL REFERENCES model_version ON DELETE CASCADE,
            fold smallint NOT NULL CHECK (fold >= 0),
            feature text NOT NULL,
            mean_abs_shap double precision NOT NULL CHECK (mean_abs_shap >= 0),
            rank smallint NOT NULL CHECK (rank >= 1),
            PRIMARY KEY (model_id, fold, feature)
        );

        CREATE TABLE drift_check (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            model_id uuid NOT NULL REFERENCES model_version ON DELETE CASCADE,
            checked_at timestamptz NOT NULL DEFAULT now(),
            window_start date NOT NULL,
            window_end date NOT NULL,
            n integer NOT NULL CHECK (n >= 0),
            median_ape double precision,
            reference_median_ape double precision NOT NULL,
            bias double precision,
            psi jsonb NOT NULL,
            degraded boolean NOT NULL,
            action text NOT NULL CHECK (action IN ('none', 'retrain', 'retrained', 'insufficient_data')),
            CHECK (window_start <= window_end)
        );
        -- serves the drift history for a model, newest first, with cursor pagination
        CREATE INDEX drift_check_by_model ON drift_check (model_id, checked_at DESC, id DESC);

        CREATE TABLE valuation (
            id uuid PRIMARY KEY,
            idempotency_key text NOT NULL UNIQUE CHECK (length(idempotency_key) BETWEEN 8 AND 128),
            request_hash text NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
            model_id uuid NOT NULL REFERENCES model_version,
            request jsonb NOT NULL,
            response jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TABLE valuation, drift_check, feature_importance, band_error, model_version, partition_build,"
        " listing_features, vehicle_spec, spec_file, quarantine, listing, raw_file, source"
    )
