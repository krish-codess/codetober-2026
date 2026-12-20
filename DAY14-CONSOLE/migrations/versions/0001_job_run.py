"""Pipeline run log. Every stage records a row; /readyz reads the newest to report how fresh the console is.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE job_run (
            id             bigserial PRIMARY KEY,
            job            text        NOT NULL CHECK (job ~ '^[a-z][a-z0-9_-]{1,40}$'),
            correlation_id text        NOT NULL,
            started_at     timestamptz NOT NULL DEFAULT now(),
            finished_at    timestamptz,
            status         text        NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'ok', 'failed')),
            detail         jsonb       NOT NULL DEFAULT '{}'::jsonb,
            CHECK ((status = 'running') = (finished_at IS NULL))
        );
        -- /readyz: newest finished run of a job.
        CREATE INDEX job_run_job_finished ON job_run (job, finished_at DESC);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE job_run")
