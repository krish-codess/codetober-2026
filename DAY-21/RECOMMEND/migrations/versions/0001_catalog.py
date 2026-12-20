"""Catalog, users, interactions, model registry, index builds and deltas, ingest runs.

Integrity lives here, not in application code: every id range, enum, format and count rule is a constraint.
Each index names the query it serves; docs/explain/ holds the EXPLAIN ANALYZE output that proves it is used.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        -- item_id is the dense id shared with the FAISS index and every feature array. Catalog items get ids from
        -- the feature build; items created through the API take ids from item_id_seq, which the loader moves past
        -- the catalog.
        CREATE SEQUENCE item_id_seq AS bigint MINVALUE 0 START 0;
        CREATE TABLE items (
            item_id         bigint PRIMARY KEY DEFAULT nextval('item_id_seq') CHECK (item_id >= 0),
            asin            text NOT NULL UNIQUE CHECK (asin ~ '^[A-Z0-9]{10}$'),
            title           text CHECK (length(title) BETWEEN 1 AND 400),
            store           text CHECK (length(store) BETWEEN 1 AND 200),
            category_path   text[] CHECK (cardinality(category_path) BETWEEN 1 AND 8),
            price_cents     integer CHECK (price_cents > 0 AND price_cents <= 10000000),
            first_available date,
            has_metadata    boolean NOT NULL,
            source          text NOT NULL CHECK (source IN ('catalog', 'api')),
            created_at      timestamptz NOT NULL DEFAULT now(),
            updated_at      timestamptz NOT NULL DEFAULT now(),
            needs_index     boolean NOT NULL DEFAULT true,
            CHECK (updated_at >= created_at),
            CHECK (has_metadata OR (title IS NULL AND store IS NULL AND category_path IS NULL))
        );
        ALTER SEQUENCE item_id_seq OWNED BY items.item_id;
        -- serves the refresh pipeline: SELECT ... FROM items WHERE needs_index ORDER BY item_id
        CREATE INDEX items_pending_index ON items (item_id) WHERE needs_index;

        CREATE SEQUENCE user_id_seq AS bigint MINVALUE 0 START 0;
        CREATE TABLE users (
            user_id     bigint PRIMARY KEY DEFAULT nextval('user_id_seq') CHECK (user_id >= 0),
            external_id text NOT NULL UNIQUE CHECK (length(external_id) BETWEEN 1 AND 64),
            created_at  timestamptz NOT NULL DEFAULT now()
        );
        ALTER SEQUENCE user_id_seq OWNED BY users.user_id;

        -- Implicit feedback: a review is a positive interaction. The key makes a re-sent event a no-op, and its
        -- (user_id, event_ts) prefix serves the hot serving query:
        --   SELECT item_id FROM interactions WHERE user_id = $1 ORDER BY event_ts DESC LIMIT 20
        CREATE TABLE interactions (
            user_id     bigint NOT NULL REFERENCES users,
            event_ts    timestamptz NOT NULL CHECK (event_ts >= '1997-01-01'),
            item_id     bigint NOT NULL REFERENCES items,
            rating      smallint NOT NULL CHECK (rating BETWEEN 1 AND 5),
            source      text NOT NULL CHECK (source IN ('catalog', 'api')),
            ingested_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, event_ts, item_id)
        );
        -- serves the item-statistics job's window scans (WHERE event_ts >= now() - interval '90 days'); rows are
        -- loaded and appended in time order, so a BRIN index is tiny and still prunes almost every block
        CREATE INDEX interactions_event_ts_brin ON interactions USING brin (event_ts);
        -- serves FK checks when an item is deleted and the explorer's "recent buyers of this item" lookup:
        --   SELECT user_id FROM interactions WHERE item_id = $1 ORDER BY event_ts DESC LIMIT 20
        CREATE INDEX interactions_item ON interactions (item_id, event_ts DESC);

        CREATE TABLE model_versions (
            version        text PRIMARY KEY CHECK (version ~ '^[a-z0-9][a-z0-9._-]{2,80}$'),
            kind           text NOT NULL CHECK (kind IN ('retrieval', 'ranker')),
            parent_version text REFERENCES model_versions,
            status         text NOT NULL CHECK (status IN ('candidate', 'active', 'retired')),
            data_sha256    text NOT NULL CHECK (data_sha256 ~ '^[0-9a-f]{64}$'),
            code_version   text NOT NULL,
            params         jsonb NOT NULL,
            metrics        jsonb NOT NULL,
            artifact_uri   text NOT NULL,
            created_at     timestamptz NOT NULL DEFAULT now(),
            CHECK ((kind = 'ranker') = (parent_version IS NOT NULL))
        );
        -- at most one active model per stage
        CREATE UNIQUE INDEX model_versions_one_active ON model_versions (kind) WHERE status = 'active';

        CREATE TABLE index_builds (
            build_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            model_version text NOT NULL REFERENCES model_versions,
            spec          text NOT NULL,
            n_items       integer NOT NULL CHECK (n_items >= 0),
            artifact_uri  text NOT NULL,
            sha256        text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            status        text NOT NULL CHECK (status IN ('ready', 'active', 'retired')),
            snapshot_at   timestamptz NOT NULL,
            created_at    timestamptz NOT NULL DEFAULT now()
        );
        -- exactly one build is served at a time; serving pods read it with WHERE status = 'active'
        CREATE UNIQUE INDEX index_builds_one_active ON index_builds ((true)) WHERE status = 'active';

        -- Incremental refreshes on top of a build. The key serves the pods' poll:
        --   SELECT ... FROM index_deltas WHERE build_id = $1 AND seq > $2 ORDER BY seq
        CREATE TABLE index_deltas (
            build_id     bigint NOT NULL REFERENCES index_builds,
            seq          integer NOT NULL CHECK (seq > 0),
            n_items      integer NOT NULL CHECK (n_items > 0),
            artifact_uri text NOT NULL,
            sha256       text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            created_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (build_id, seq)
        );

        CREATE TABLE ingest_runs (
            run_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            source           text NOT NULL CHECK (source IN ('amazon', 'synthetic')),
            stage            text NOT NULL CHECK (stage IN ('users', 'items', 'interactions')),
            inputs_sha256    text NOT NULL CHECK (inputs_sha256 ~ '^[0-9a-f]{64}$'),
            rows_in          bigint NOT NULL CHECK (rows_in >= 0),
            rows_loaded      bigint NOT NULL CHECK (rows_loaded >= 0),
            rows_skipped     bigint NOT NULL CHECK (rows_skipped >= 0),
            details          jsonb NOT NULL,
            started_at       timestamptz NOT NULL,
            finished_at      timestamptz NOT NULL,
            CHECK (rows_loaded + rows_skipped = rows_in),
            CHECK (finished_at >= started_at),
            UNIQUE (source, stage, inputs_sha256)
        );
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE ingest_runs;
        DROP TABLE index_deltas;
        DROP TABLE index_builds;
        DROP TABLE model_versions;
        DROP TABLE interactions;
        DROP TABLE users;
        DROP TABLE items;
        """
    )
