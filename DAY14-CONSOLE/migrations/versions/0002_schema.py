"""The warehouse the metrics compute from, and the console's own tables.

`warehouse` holds what was delivered, as delivered: an immutable registry of raw files, the observations parsed from
them, and every record that failed validation (quarantined, never dropped). `public` holds what the console derives:
metric definitions, computed points, detected changes with their attribution, annotations and briefings.

Every index names the query it serves; docs/evidence/explain.txt shows each one used.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.execute(
        r"""
        CREATE SCHEMA warehouse;

        CREATE TABLE warehouse.raw_file (
            id               bigserial   PRIMARY KEY,
            source           text        NOT NULL CHECK (source IN ('wikimedia', 'synthetic')),
            kind             text        NOT NULL CHECK (kind IN ('pageviews', 'edits', 'annotations', 'orders')),
            path             text        NOT NULL UNIQUE CHECK (path !~ '(^/|\.\.)'),
            sha256           char(64)    NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            bytes            bigint      NOT NULL CHECK (bytes >= 0),
            fetched_at       timestamptz NOT NULL,
            loaded_at        timestamptz,
            rows_in          integer     CHECK (rows_in >= 0),
            rows_loaded      integer     CHECK (rows_loaded >= 0),
            rows_revised     integer     CHECK (rows_revised >= 0),
            rows_duplicate   integer     CHECK (rows_duplicate >= 0),
            rows_quarantined integer     CHECK (rows_quarantined >= 0),
            CHECK ((loaded_at IS NULL) = (rows_in IS NULL))
        );

        -- One row per dataset, day and full combination of dimension values. A later delivery of the same key
        -- revises the value in place and counts the revision; the raw files keep every version.
        CREATE TABLE warehouse.observation (
            dataset         text        NOT NULL CHECK (dataset ~ '^[a-z][a-z0-9_]{1,40}$'),
            day             date        NOT NULL,
            dims            jsonb       NOT NULL CHECK (jsonb_typeof(dims) = 'object'),
            value           numeric     NOT NULL CHECK (value >= 0),
            raw_file_id     bigint      NOT NULL REFERENCES warehouse.raw_file,
            first_loaded_at timestamptz NOT NULL DEFAULT now(),
            revised_at      timestamptz,
            revisions       integer     NOT NULL DEFAULT 0 CHECK (revisions >= 0),
            -- compute reads one dataset over a day range: the primary key's (dataset, day) prefix serves it.
            PRIMARY KEY (dataset, day, dims),
            CHECK ((revisions = 0) = (revised_at IS NULL))
        );
        -- "which observations did this file produce" (data tests, reprocessing a bad delivery).
        CREATE INDEX observation_raw_file ON warehouse.observation (raw_file_id);

        CREATE TABLE warehouse.quarantine (
            id             bigserial   PRIMARY KEY,
            raw_file_id    bigint      NOT NULL REFERENCES warehouse.raw_file,
            locator        text        NOT NULL,
            reason         text        NOT NULL CHECK (reason ~ '^[a-z_]{3,40}$'),
            detail         text        NOT NULL,
            record         jsonb       NOT NULL,
            quarantined_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (raw_file_id, locator) -- loading a file twice cannot quarantine a record twice
        );

        CREATE TABLE app_user (
            id            integer     GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            name          text        NOT NULL UNIQUE CHECK (name ~ '^[a-z][a-z0-9_-]{1,40}$'),
            display_name  text        NOT NULL CHECK (length(display_name) BETWEEN 1 AND 80),
            role          text        NOT NULL CHECK (role IN ('admin', 'owner', 'viewer')),
            -- Tokens are never stored, only their SHA-256: a leaked table does not leak a credential.
            token_sha256  char(64)    NOT NULL UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
            created_at    timestamptz NOT NULL DEFAULT now()
        );

        CREATE TABLE metric (
            name              text        PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9_]{1,40}$'),
            title             text        NOT NULL CHECK (length(title) BETWEEN 1 AND 80),
            description       text        NOT NULL,
            unit              text        NOT NULL,
            dataset           text        NOT NULL,
            filter            jsonb       NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(filter) = 'object'),
            dimensions        text[]      NOT NULL CHECK (cardinality(dimensions) BETWEEN 1 AND 4),
            grain             text        NOT NULL CHECK (grain IN ('day', 'week')),
            owner_id          integer     NOT NULL REFERENCES app_user,
            target            numeric     CHECK (target > 0),
            target_kind       text        CHECK (target_kind IN ('at_least', 'at_most')),
            higher_is_better  boolean     NOT NULL,
            freshness_hours   integer     NOT NULL CHECK (freshness_hours > 0),
            min_effect        numeric     NOT NULL CHECK (min_effect >= 0 AND min_effect < 1),
            position          integer     NOT NULL,
            retired_at        timestamptz,
            definition_sha256 char(64)    NOT NULL CHECK (definition_sha256 ~ '^[0-9a-f]{64}$'),
            defined_at        timestamptz NOT NULL DEFAULT now(),
            CHECK ((target IS NULL) = (target_kind IS NULL))
        );
        -- "metrics owned by this user" (authorization on annotate).
        CREATE INDEX metric_owner ON metric (owner_id);

        -- A metric's value per period. Partial periods (a segment or a day missing) are kept and marked, never tested.
        CREATE TABLE metric_point (
            metric            text        NOT NULL REFERENCES metric ON DELETE CASCADE,
            period            date        NOT NULL,
            value             numeric     NOT NULL CHECK (value >= 0),
            series_present    integer     NOT NULL CHECK (series_present >= 0),
            series_expected   integer     NOT NULL CHECK (series_expected >= series_present),
            days_present      integer     NOT NULL CHECK (days_present BETWEEN 1 AND 7),
            computed_at       timestamptz NOT NULL,
            -- the card's trend line and the detector read one metric's points in period order.
            PRIMARY KEY (metric, period)
        );

        CREATE TABLE segment_point (
            metric    text    NOT NULL,
            period    date    NOT NULL,
            dimension text    NOT NULL,
            segment   text    NOT NULL,
            value     numeric NOT NULL CHECK (value >= 0),
            -- attribution reads every segment of a metric at a handful of periods (the period and its baseline).
            PRIMARY KEY (metric, period, dimension, segment),
            FOREIGN KEY (metric, period) REFERENCES metric_point ON DELETE CASCADE
        );

        -- Every tested period, significant or not: the detector's full record, so its false-alarm rate is auditable.
        CREATE TABLE change (
            id          bigint           GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            metric      text             NOT NULL,
            period      date             NOT NULL,
            actual      numeric          NOT NULL CHECK (actual >= 0),
            expected    numeric          NOT NULL CHECK (expected > 0),
            z           double precision NOT NULL,
            p_value     double precision NOT NULL CHECK (p_value BETWEEN 0 AND 1),
            p_adjusted  double precision NOT NULL CHECK (p_adjusted BETWEEN p_value AND 1),
            significant boolean          NOT NULL,
            detected_at timestamptz      NOT NULL,
            UNIQUE (metric, period),
            FOREIGN KEY (metric, period) REFERENCES metric_point ON DELETE CASCADE
        );
        -- The change feed: significant changes of one metric, newest first, cursor on (period, id).
        CREATE INDEX change_feed ON change (metric, period DESC, id DESC) WHERE significant;
        -- The briefing and the overview: significant changes across all metrics since a date.
        CREATE INDEX change_recent ON change (period DESC) WHERE significant;

        CREATE TABLE contribution (
            change_id bigint           NOT NULL REFERENCES change ON DELETE CASCADE,
            dimension text             NOT NULL,
            segment   text             NOT NULL,
            actual    numeric          NOT NULL,
            expected  numeric          NOT NULL,
            delta     numeric          NOT NULL,
            share     double precision NOT NULL,
            z         double precision,
            PRIMARY KEY (change_id, dimension, segment)
        );

        CREATE TABLE annotation (
            id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
            metric          text        NOT NULL REFERENCES metric ON DELETE CASCADE,
            starts_on       date        NOT NULL,
            ends_on         date        NOT NULL,
            title           text        NOT NULL CHECK (length(title) BETWEEN 1 AND 120),
            note            text        NOT NULL CHECK (length(note) <= 4000),
            -- Whether the movement is real: a data issue means the number moved but the world did not.
            kind            text        NOT NULL CHECK (kind IN ('data_issue', 'real_change', 'event')),
            source          text        NOT NULL CHECK (source IN ('human', 'wikimedia', 'synthetic')),
            author_id       integer     REFERENCES app_user,
            external_ref    text,
            idempotency_key text        UNIQUE CHECK (length(idempotency_key) BETWEEN 8 AND 120),
            request_sha256  char(64),
            created_at      timestamptz NOT NULL DEFAULT now(),
            deleted_at      timestamptz,
            CHECK (ends_on >= starts_on),
            CHECK ((source = 'human') = (author_id IS NOT NULL)),
            CHECK ((source = 'human') = (external_ref IS NULL)),
            CHECK ((idempotency_key IS NULL) = (request_sha256 IS NULL)),
            UNIQUE (metric, source, external_ref) -- importing the same page twice is a no-op
        );
        -- "annotations of this metric overlapping a period range" (cards, drill-down, narratives, the feed cursor).
        CREATE INDEX annotation_metric ON annotation (metric, starts_on DESC, id DESC) WHERE deleted_at IS NULL;

        CREATE TABLE briefing (
            id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            for_date    date        NOT NULL UNIQUE, -- at most one briefing per day, however often the job runs
            status      text        NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
            subject     text        NOT NULL,
            body_text   text        NOT NULL,
            body_html   text        NOT NULL,
            recipients  text[]      NOT NULL,
            attempts    integer     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            last_error  text,
            created_at  timestamptz NOT NULL DEFAULT now(),
            sent_at     timestamptz,
            CHECK ((status = 'sent') = (sent_at IS NOT NULL))
        );
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE briefing, annotation, contribution, change, segment_point, metric_point, metric, app_user;
        DROP SCHEMA warehouse CASCADE;
        """
    )
