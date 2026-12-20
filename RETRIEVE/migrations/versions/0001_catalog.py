"""Catalog of ingested files and extracted tables, the vector indexes, quarantine, and the query audit log.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        """
        -- Every file ever received, by content. The raw bytes live at raw_path and are never rewritten.
        CREATE TABLE source_file (
            id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            sha256      char(64) NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            filename    text NOT NULL CHECK (length(filename) BETWEEN 1 AND 255),
            media_type  text NOT NULL CHECK (media_type IN ('xlsx', 'csv', 'tsv', 'html')),
            size_bytes  bigint NOT NULL CHECK (size_bytes > 0),
            dataset     text NOT NULL CHECK (dataset ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
            raw_path    text NOT NULL,
            status      text NOT NULL CHECK (status IN ('extracted', 'partially_extracted', 'quarantined')),
            received_at timestamptz NOT NULL DEFAULT now()
        );

        -- One row per table found in a file. A sheet may hold several (block 0, 1, ...).
        CREATE TABLE extracted_table (
            id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            source_file_id bigint NOT NULL REFERENCES source_file (id) ON DELETE CASCADE,
            dataset        text NOT NULL,
            sheet          text NOT NULL,
            block          integer NOT NULL CHECK (block >= 0),
            title          text NOT NULL CHECK (length(title) > 0),
            table_key      text NOT NULL CHECK (length(table_key) > 0),
            vintage        integer CHECK (vintage BETWEEN 1800 AND 2200),
            restated       boolean NOT NULL DEFAULT false,
            is_current     boolean NOT NULL DEFAULT true,
            superseded_by  bigint REFERENCES extracted_table (id) ON DELETE SET NULL,
            layout         text NOT NULL CHECK (layout IN ('wide', 'unpivoted')),
            cell_range     text NOT NULL,
            header_rows    integer NOT NULL CHECK (header_rows BETWEEN 0 AND 5),
            n_rows         integer NOT NULL CHECK (n_rows > 0),
            n_cols         integer NOT NULL CHECK (n_cols >= 2),
            notes          text[] NOT NULL DEFAULT '{}',
            warnings       text[] NOT NULL DEFAULT '{}',
            parquet_path   text NOT NULL,
            raw_parquet_path text NOT NULL,
            summary        text NOT NULL,
            summary_tsv    tsvector GENERATED ALWAYS AS (to_tsvector('english', summary)) STORED,
            embedding      vector(384) NOT NULL,
            created_at     timestamptz NOT NULL DEFAULT now(),
            UNIQUE (source_file_id, sheet, block),
            CHECK (superseded_by IS NULL OR NOT is_current)
        );
        -- Stage-1 retrieval, lexical half: ts_rank over the summary (GIN).
        CREATE INDEX extracted_table_summary_tsv ON extracted_table USING gin (summary_tsv);
        -- Stage-1 retrieval, semantic half: cosine distance over the summary embedding (HNSW, see DECISIONS.md).
        CREATE INDEX extracted_table_embedding ON extracted_table
            USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);
        -- A newer vintage or a restatement replaces the older table; at most one current table per logical key.
        CREATE UNIQUE INDEX extracted_table_one_current ON extracted_table (dataset, table_key) WHERE is_current;
        -- Serves GET /v1/tables (keyset pagination by id) and the supersession lookup by key.
        CREATE INDEX extracted_table_key ON extracted_table (dataset, table_key, id);

        CREATE TABLE table_column (
            table_id       bigint NOT NULL REFERENCES extracted_table (id) ON DELETE CASCADE,
            ordinal        integer NOT NULL CHECK (ordinal >= 0),
            name           text NOT NULL CHECK (length(name) BETWEEN 1 AND 300),
            header_path    text[] NOT NULL CHECK (cardinality(header_path) >= 1),
            dtype          text NOT NULL CHECK (dtype IN ('int', 'float', 'date', 'text', 'bool')),
            unit           text,
            scale          double precision NOT NULL DEFAULT 1 CHECK (scale > 0),
            unit_source    text CHECK (unit_source IN ('header', 'cells', 'title', 'section')),
            semantic       text CHECK (semantic IN ('year', 'label', 'section', 'unit', 'scale', 'level', 'flag')),
            null_count     integer NOT NULL CHECK (null_count >= 0),
            distinct_count integer NOT NULL CHECK (distinct_count >= 0),
            null_codes     jsonb NOT NULL DEFAULT '{}',
            coerced        integer NOT NULL DEFAULT 0 CHECK (coerced >= 0),
            min_value      double precision,
            max_value      double precision,
            sample_values  text[] NOT NULL DEFAULT '{}',
            PRIMARY KEY (table_id, ordinal),
            UNIQUE (table_id, name),
            CHECK (min_value IS NULL OR max_value IS NULL OR min_value <= max_value),
            CHECK (unit_source IS NULL OR dtype IN ('int', 'float'))
        );

        -- What could not be served, with why. Nothing is dropped silently.
        CREATE TABLE quarantine (
            id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            source_file_id bigint NOT NULL REFERENCES source_file (id) ON DELETE CASCADE,
            sheet          text,
            block          integer CHECK (block >= 0),
            reason         text NOT NULL CHECK (length(reason) > 0),
            detail         jsonb NOT NULL DEFAULT '{}',
            created_at     timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX quarantine_file ON quarantine (source_file_id);

        -- The text-only baseline's index: the same tables flattened to prose, a few rows per chunk.
        CREATE TABLE text_chunk (
            id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            table_id    bigint NOT NULL REFERENCES extracted_table (id) ON DELETE CASCADE,
            chunk_index integer NOT NULL CHECK (chunk_index >= 0),
            first_row   integer NOT NULL CHECK (first_row >= 0),
            last_row    integer NOT NULL,
            content     text NOT NULL,
            embedding   vector(384) NOT NULL,
            UNIQUE (table_id, chunk_index),
            CHECK (last_row >= first_row)
        );
        CREATE INDEX text_chunk_embedding ON text_chunk
            USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);

        -- One row per ingestion run, so "what changed and when" has an answer.
        CREATE TABLE ingest_run (
            id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            started_at  timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            dataset     text NOT NULL,
            files_seen  integer NOT NULL DEFAULT 0 CHECK (files_seen >= 0),
            files_new   integer NOT NULL DEFAULT 0 CHECK (files_new >= 0),
            tables      integer NOT NULL DEFAULT 0 CHECK (tables >= 0),
            quarantined integer NOT NULL DEFAULT 0 CHECK (quarantined >= 0),
            status      text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'succeeded', 'failed')),
            error       text,
            CHECK (finished_at IS NULL OR finished_at >= started_at)
        );

        -- Every question asked, what was retrieved, the plan, the exact SQL and parameters, and the answer.
        CREATE TABLE query_audit (
            id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            request_id  text NOT NULL,
            principal   text NOT NULL CHECK (principal IN ('reader', 'admin')),
            asked_at    timestamptz NOT NULL DEFAULT now(),
            question    text NOT NULL CHECK (length(question) BETWEEN 1 AND 1000),
            status      text NOT NULL CHECK (status IN ('answered', 'no_answer', 'error')),
            planner     text CHECK (planner IN ('claude', 'rules')),
            degraded    text[] NOT NULL DEFAULT '{}',
            table_ids   bigint[] NOT NULL DEFAULT '{}',
            plan        jsonb,
            sql         text,
            params      jsonb,
            answer      jsonb,
            row_count   integer CHECK (row_count >= 0),
            latency_ms  integer NOT NULL CHECK (latency_ms >= 0),
            error       text
        );
        -- Serves GET /v1/audit: newest first, keyset-paginated on (asked_at, id).
        CREATE INDEX query_audit_recent ON query_audit (asked_at DESC, id DESC);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE query_audit;
        DROP TABLE ingest_run;
        DROP TABLE text_chunk;
        DROP TABLE quarantine;
        DROP TABLE table_column;
        DROP TABLE extracted_table;
        DROP TABLE source_file;
        """
    )
